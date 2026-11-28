"""成对力差关系的录入、最小平方校正、领单与复测工作流。

并发口径：更正（复测）与领单都在运行行级加排他锁串行化，先提交者先生效；每次写操作
都基于最新关系、领单和实测重新校正。领单幂等：重试返回既有单据而不新增。复测把实测
固定为该件最终值，并可带回确认关系；确认关系桥接两个分量时合并为一组，重算期间暂停
该组新发单，重算可行后自动恢复。无解时暂挂相应关系组并在待检清单标出去掉后可恢复可行
的最低复测成本组，其余组照常领单。
"""

from math import fsum

from fastapi import HTTPException
from sqlalchemy import select

from src.constants.workflow import ClaimStatus, Decision, GroupState, RelationStatus, RunStatus
from src.domain import force
from src.models.dataset import Dataset
from src.models.force import ForceClaim, ForceCorrection, ForceRelation
from src.models.review import Review
from src.models.run import Run
from src.services.audit import record
from src.utils.time import utc_stamp


def _lock_run(session, run_id) -> Run:
    run = session.scalar(select(Run).where(Run.id == run_id).with_for_update())
    if run is None:
        raise LookupError('找不到运行')
    if run.status != RunStatus.COMPLETED:
        raise HTTPException(409, '运行计算完成后才能录入力差关系')
    review = session.get(Review, run_id)
    if review is None or review.decision != Decision.APPROVED:
        raise HTTPException(409, '沿用签核模型：运行复核通过后才能维护力差关系与领单')
    return run


def _pending_estimates(run: Run) -> dict[str, float | None]:
    """从签核运行结果的待检清单取筛选模型估值（基线估值）。"""
    table = next((item for item in run.result['tables'] if item['key'] == 'retest_queue'), None)
    if table is None:
        return {}
    return {row['id']: row['estimated_force_n'] for row in table['rows']}


def _all_known_actuals(run: Run, session) -> dict[str, float]:
    """台账中历史与留出试片的实测峰值，作为不可调整的常量。"""
    dataset = session.get(Dataset, run.dataset_id)
    return {row['id']: row['break_force_n'] for row in dataset.rows
            if row['split'] in ('train', 'holdout')}


def _load_relations(session, run_id) -> list[ForceRelation]:
    return list(session.scalars(
        select(ForceRelation).where(ForceRelation.run_id == run_id).order_by(ForceRelation.id)))


def _load_claims(session, run_id) -> list[ForceClaim]:
    return list(session.scalars(
        select(ForceClaim).where(ForceClaim.run_id == run_id).order_by(ForceClaim.id)))


def _domain_relations(rows: list[ForceRelation]) -> list[force.Relation]:
    return [force.Relation(relation_id=row.id, strong_id=row.strong_id, weak_id=row.weak_id,
                           min_diff_n=row.min_diff_n, retest_cost=row.retest_cost, source=row.source)
            for row in rows]


def _fixed_values(claims: list[ForceClaim], actuals: dict[str, float]) -> tuple[dict[str, float], dict[str, str]]:
    """锁定值：复测实测优先，其次有效领单的原单估值。返回（锁定值, 锁定原因）。"""
    fixed: dict[str, float] = {}
    reasons: dict[str, str] = {}
    for piece, value in actuals.items():
        fixed[piece] = value
        reasons[piece] = '台账实测'
    for claim in claims:
        if claim.actual_force_n is not None:
            fixed[claim.piece_id] = claim.actual_force_n
            reasons[claim.piece_id] = '复测实测'
        elif claim.status == ClaimStatus.CLAIMED:
            fixed[claim.piece_id] = claim.locked_estimate_n
            reasons[claim.piece_id] = '已领单照原单固定'
    return fixed, reasons


def _recompute(session, run: Run) -> ForceCorrection:
    """基于最新关系/领单/实测重新校正并整体替换快照（调用方已持有运行行锁）。

    复测可能改变锁定值而化解旧冲突，因此每轮都先把暂挂关系重新纳入评估，再由差分
    约束可行性把当前确实无解的组重新暂挂，保证状态始终对应最新实测。
    """
    relation_rows = _load_relations(session, run.id)
    claims = _load_claims(session, run.id)
    base = _pending_estimates(run)
    actuals = _all_known_actuals(run, session)
    fixed, reasons = _fixed_values(claims, actuals)

    # 重新评估全部关系：先恢复暂挂标记，可行性判定后再标记当前仍无解者。
    for row in relation_rows:
        if row.status == RelationStatus.SUSPENDED:
            row.status = (RelationStatus.CONFIRMED if row.source == 'retest'
                          else RelationStatus.ACTIVE)
    relations = _domain_relations(relation_rows)
    involved = {piece for relation in relations for piece in (relation.strong_id, relation.weak_id)}
    # 参与关系但既无基线估值又非锁定/实测的试片无法校正。
    unresolved = sorted(piece for piece in involved
                        if piece not in fixed and base.get(piece) is None)
    if unresolved:
        raise HTTPException(422, '试片 ' + '、'.join(unresolved) + ' 缺少签核模型估值，无法纳入力差校正')

    note = None
    if relations:
        kept, suspended_groups, suspended_costs = force.suspend_for_feasibility(
            relations, base, fixed, involved)
        suspended_ids = {rel.relation_id for group in suspended_groups for rel in group}
        if suspended_groups:
            note = '存在无法满足的力差组，已暂挂并按复测总成本排序；暂挂后其余力差均可满足。'
        for row in relation_rows:
            if row.id in suspended_ids:
                row.status = RelationStatus.SUSPENDED
        outcome = force.solve(kept, base, fixed, involved)
        if not outcome.feasible:
            raise HTTPException(422, '暂挂冲突组后仍无法满足力差，请检查关系与锁定估值')
    else:
        kept, suspended_groups, suspended_costs, outcome = [], [], [], force.SolveOutcome(
            True, {}, 0.0, [])

    # 以最终活动关系重算连通分量与组状态，并回填每条关系所属组键。
    active_rows = [row for row in relation_rows if row.status != RelationStatus.SUSPENDED]
    kept_relations = _domain_relations(active_rows)
    components = force.group_components(kept_relations)
    groups_state = []
    relation_group_key: dict[int, str] = {}
    for members in components:
        membership = set(members)
        group_rels = [rel for rel in kept_relations
                      if rel.strong_id in membership and rel.weak_id in membership]
        key = force.group_key(members)
        for rel in group_rels:
            relation_group_key[rel.relation_id] = key
        groups_state.append({
            'group_key': key, 'members': list(members), 'state': GroupState.ACTIVE,
            'retest_cost': fsum(rel.retest_cost for rel in group_rels),
            'relation_ids': [rel.relation_id for rel in group_rels], 'suspended': False,
        })
    for row in relation_rows:
        row.group_key = relation_group_key.get(row.id)

    suspended_state = []
    for group_rels, cost in zip(suspended_groups, suspended_costs):
        members = sorted({piece for rel in group_rels for piece in (rel.strong_id, rel.weak_id)})
        key = force.group_key(members)
        for rel in group_rels:
            relation_group_key[rel.relation_id] = key
        suspended_state.append({
            'group_key': key, 'members': members, 'state': GroupState.PAUSED,
            'retest_cost': cost, 'relation_ids': [rel.relation_id for rel in group_rels],
            'suspended': True,
        })
    for row in relation_rows:
        if row.status == RelationStatus.SUSPENDED:
            row.group_key = relation_group_key.get(row.id)
    suspended_state.sort(key=lambda item: (item['retest_cost'], item['group_key']))

    corrected = force.corrected_values(base, fixed, outcome.deltas)
    claim_by_piece = {claim.piece_id: claim for claim in claims}
    pieces = []
    for piece in sorted(set(base) | set(fixed) | involved):
        claim = claim_by_piece.get(piece)
        pieces.append({
            'piece_id': piece,
            'base_estimate_n': base.get(piece),
            'corrected_estimate_n': corrected.get(piece, base.get(piece)),
            'delta_n': outcome.deltas.get(piece, 0.0),
            'locked': piece in fixed,
            'lock_reason': reasons.get(piece),
            'claim_status': claim.status if claim else None,
        })

    previous = session.get(ForceCorrection, run.id)
    version = (previous.version + 1) if previous else 1
    state = {'groups': groups_state, 'pieces': pieces,
             'suspended_groups': suspended_state,
             'retest_recommendation': suspended_state[0] if suspended_state else None,
             'squared_change': outcome.squared_change}
    stamp = utc_stamp()
    if previous is None:
        previous = ForceCorrection(run_id=run.id, version=version, feasible=True,
                                   state=state, note=note, updated_at=stamp)
        session.add(previous)
    else:
        previous.version = version
        previous.feasible = True
        previous.state = state
        previous.note = note
        previous.updated_at = stamp
    session.flush()
    return previous


def list_relations(session, run_id, actor):
    _lock_run_readonly(session, run_id)
    rows = _load_relations(session, run_id)
    return [_relation_info(row) for row in rows]


def _lock_run_readonly(session, run_id):
    run = session.get(Run, run_id)
    if run is None:
        raise LookupError('找不到运行')
    review = session.get(Review, run_id)
    if run.status != RunStatus.COMPLETED or review is None or review.decision != Decision.APPROVED:
        raise HTTPException(409, '运行复核通过后才能查看力差关系')
    return run


def _relation_info(row: ForceRelation) -> dict:
    return {'id': row.id, 'strong_id': row.strong_id, 'weak_id': row.weak_id,
            'min_diff_n': row.min_diff_n, 'retest_cost': row.retest_cost,
            'status': row.status, 'source': row.source, 'group_key': row.group_key}


def add_relations(session, run_id, payload, actor):
    run = _lock_run(session, run_id)
    existing = {(row.strong_id, row.weak_id): row for row in _load_relations(session, run_id)}
    valid_ids = set(_pending_estimates(run)) | set(_all_known_actuals(run, session))
    stamp = utc_stamp()
    for item in payload.relations:
        if item.strong_id == item.weak_id:
            raise HTTPException(422, f'强弱试片不能相同：{item.strong_id}')
        for piece in (item.strong_id, item.weak_id):
            if piece not in valid_ids:
                raise HTTPException(422, f'试片 {piece} 不在本运行台账内')
        key = (item.strong_id, item.weak_id)
        if key in existing:
            row = existing[key]
            row.min_diff_n = item.min_diff_n
            row.retest_cost = item.retest_cost
            row.status = RelationStatus.ACTIVE
            row.source = 'intake'
        else:
            row = ForceRelation(run_id=run_id, strong_id=item.strong_id, weak_id=item.weak_id,
                                min_diff_n=item.min_diff_n, retest_cost=item.retest_cost,
                                status=RelationStatus.ACTIVE, source='intake',
                                group_key=None, created_at=stamp)
            session.add(row)
    session.flush()
    correction = _recompute(session, run)
    record(session, 'force.relation.intake', run_id, actor.id)
    session.commit()
    return correction_info(session, run_id, actor)


def list_claims(session, run_id, actor):
    _lock_run_readonly(session, run_id)
    return [_claim_info(claim) for claim in _load_claims(session, run_id)]


def _claim_info(claim: ForceClaim) -> dict:
    return {'id': claim.id, 'piece_id': claim.piece_id, 'status': claim.status,
            'locked_estimate_n': claim.locked_estimate_n, 'actual_force_n': claim.actual_force_n,
            'created_at': claim.created_at, 'updated_at': claim.updated_at}


def claim_piece(session, run_id, payload, actor):
    run = _lock_run(session, run_id)
    piece = payload.piece_id
    base = _pending_estimates(run)
    if piece not in base:
        raise HTTPException(422, f'试片 {piece} 不在本运行待检清单内')
    estimate = base[piece]
    if estimate is None:
        raise HTTPException(409, f'试片 {piece} 暂无可用测点估值，先确认测点方案')
    existing = session.scalar(select(ForceClaim).where(
        ForceClaim.run_id == run_id, ForceClaim.piece_id == piece))
    stamp = utc_stamp()
    if existing is not None:
        # 重试领单不新增单据，原样返回当前校正快照；已被实测覆盖的同样不新建。
        return correction_info(session, run_id, actor)
    claim = ForceClaim(run_id=run_id, piece_id=piece, status=ClaimStatus.CLAIMED,
                       locked_estimate_n=estimate, actual_force_n=None, actor_id=actor.id,
                       created_at=stamp, updated_at=stamp)
    session.add(claim)
    session.flush()
    _recompute(session, run)
    record(session, 'force.claim.created', run_id, actor.id)
    session.commit()
    return correction_info(session, run_id, actor)


def submit_retest(session, run_id, payload, actor):
    run = _lock_run(session, run_id)
    piece = payload.piece_id
    claim = session.scalar(select(ForceClaim).where(
        ForceClaim.run_id == run_id, ForceClaim.piece_id == piece))
    if claim is None:
        raise HTTPException(409, f'试片 {piece} 尚未领单，不能回填复测实测')
    stamp = utc_stamp()
    is_new_actual = claim.actual_force_n is None
    claim.actual_force_n = payload.actual_force_n
    claim.status = ClaimStatus.RELEASED
    claim.updated_at = stamp

    valid_ids = set(_pending_estimates(run)) | set(_all_known_actuals(run, session))
    for item in payload.relations:
        if item.strong_id == item.weak_id:
            raise HTTPException(422, f'强弱试片不能相同：{item.strong_id}')
        for target in (item.strong_id, item.weak_id):
            if target not in valid_ids:
                raise HTTPException(422, f'试片 {target} 不在本运行台账内')
        existing = session.scalar(select(ForceRelation).where(
            ForceRelation.run_id == run_id, ForceRelation.strong_id == item.strong_id,
            ForceRelation.weak_id == item.weak_id))
        if existing is None:
            session.add(ForceRelation(
                run_id=run_id, strong_id=item.strong_id, weak_id=item.weak_id,
                min_diff_n=item.min_diff_n, retest_cost=item.retest_cost,
                status=RelationStatus.CONFIRMED, source='retest', group_key=None,
                created_at=stamp))
        else:
            existing.min_diff_n = item.min_diff_n
            existing.retest_cost = item.retest_cost
            existing.status = RelationStatus.CONFIRMED
            existing.source = 'retest'
    session.flush()

    # 运行行锁已串行化更正与领单：本事务内完成合组与重算，提交即“算齐最新更正”，
    # 期间其他更正/领单在锁上等待，因此不持久化中间暂停态。
    previous_group_of = _piece_group_map(session.get(ForceCorrection, run_id))
    correction = _recompute(session, run)
    merged_keys = _detect_merges(previous_group_of, payload, correction)
    if merged_keys:
        correction.note = ((correction.note + '；') if correction.note else '') + \
            '复测确认关系已合并关系组 ' + '、'.join(sorted(merged_keys)) + '，重算后恢复该组发单。'
    record(session, 'force.retest.corrected' if is_new_actual else 'force.retest.updated',
           run_id, actor.id)
    session.commit()
    return correction_info(session, run_id, actor)


def _piece_group_map(correction) -> dict[str, str]:
    if correction is None:
        return {}
    mapping = {}
    for group in correction.state.get('groups', []) + correction.state.get('suspended_groups', []):
        for member in group['members']:
            mapping[member] = group['group_key']
    return mapping


def _detect_merges(previous_group_of: dict[str, str], payload, correction) -> set[str]:
    """确认关系把此前分属不同组的两件连到一起时，返回合并后新组的 group_key。"""
    merged = set()
    current_group_of = _piece_group_map(correction)
    for item in payload.relations:
        before_s = previous_group_of.get(item.strong_id)
        before_w = previous_group_of.get(item.weak_id)
        after = current_group_of.get(item.strong_id)
        if before_s and before_w and before_s != before_w and after:
            merged.add(after)
    return merged


def correction_info(session, run_id, actor) -> dict:
    run = _lock_run_readonly(session, run_id)
    correction = session.get(ForceCorrection, run_id)
    if correction is None:
        # 尚未有任何关系/领单时给出空骨架，便于前端首屏渲染。
        return {'run_id': run_id, 'version': 0, 'feasible': True, 'squared_change': 0.0,
                'groups': [], 'pieces': [], 'suspended_groups': [],
                'retest_recommendation': None, 'note': None, 'updated_at': utc_stamp()}
    state = correction.state
    return {'run_id': run_id, 'version': correction.version, 'feasible': correction.feasible,
            'squared_change': state['squared_change'], 'groups': state['groups'],
            'pieces': state['pieces'], 'suspended_groups': state['suspended_groups'],
            'retest_recommendation': state['retest_recommendation'],
            'note': correction.note, 'updated_at': correction.updated_at}


def retest_queue_view(session, run_id, actor) -> list[dict]:
    """在签核待检清单上叠加力差校正后的估值、锁定与暂停/复测提示。"""
    run = _lock_run_readonly(session, run_id)
    base_table = next((item for item in run.result['tables'] if item['key'] == 'retest_queue'), None)
    correction = session.get(ForceCorrection, run_id)
    piece_state = {item['piece_id']: item for item in correction.state['pieces']} if correction else {}
    paused_members = set()
    recommendation = None
    if correction:
        for group in correction.state.get('groups', []):
            if group['state'] == GroupState.PAUSED:
                paused_members.update(group['members'])
        recommendation = correction.state.get('retest_recommendation')
    rows = []
    for row in (base_table['rows'] if base_table else []):
        piece = row['id']
        state = piece_state.get(piece, {})
        flags = []
        if state.get('locked'):
            flags.append(state.get('lock_reason') or '估值已固定')
        if piece in paused_members:
            flags.append('合组重算暂停发单')
        if recommendation and piece in recommendation['members']:
            flags.append(f"建议优先复测组（成本 {recommendation['retest_cost']}）")
        rows.append({**row,
                     'base_estimate_n': row['estimated_force_n'],
                     'corrected_estimate_n': state.get('corrected_estimate_n', row['estimated_force_n']),
                     'delta_n': state.get('delta_n', 0.0),
                     'locked': state.get('locked', False),
                     'force_flags': '；'.join(flags)})
    return rows

