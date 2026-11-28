"""成对强弱力差约束下的最小平方校正（纯标准库）。

关系要求 ``F_strong - F_weak >= min_diff_n``。已领单试片的估值照原单固定，复测得到
实测的试片固定在实测值，历史及留出试片固定在台账实测；只有未锁定的待检估值可调整。

可行性是差分约束问题：``F_weak - F_strong <= -min_diff_n`` 对应图上 strong→weak、权
``-min_diff_n`` 的边，锁定件经锚点节点固定为常量；存在负权环即不可行，且负权环只可
能落在某个关系连通分量（组）内。可行后用 Hildreth 行迭代对偶法求最小范数校正

    min  sum(delta_i ** 2)  s.t. M * delta >= rhs

该方法对相关、重复约束稳健，不依赖奇异矩阵求逆。无解时暂挂全部不可行组（彼此独立），
按复测总成本排序，成本最低者为首要复测建议，暂挂后其余力差保证可满足。
"""

from dataclasses import dataclass
from math import fsum

FEAS_TOLERANCE = 1e-9
SOLVER_TOLERANCE = 1e-10
MAX_SWEEPS = 20_000


@dataclass(frozen=True)
class Relation:
    relation_id: int
    strong_id: str
    weak_id: str
    min_diff_n: float
    retest_cost: float
    source: str = 'intake'


@dataclass(frozen=True)
class SolveOutcome:
    feasible: bool
    deltas: dict[str, float]
    squared_change: float
    violations: list[dict]


def group_components(relations: list[Relation]) -> list[tuple[str, ...]]:
    """返回活动关系在试片编号上的连通分量，分量内编号排序，整体按分量键排序。"""
    adjacency: dict[str, set[str]] = {}
    for relation in relations:
        adjacency.setdefault(relation.strong_id, set()).add(relation.weak_id)
        adjacency.setdefault(relation.weak_id, set()).add(relation.strong_id)
    seen: set[str] = set()
    components: list[tuple[str, ...]] = []
    for start in sorted(adjacency):
        if start in seen:
            continue
        stack = [start]
        members: set[str] = set()
        while stack:
            node = stack.pop()
            if node in members:
                continue
            members.add(node)
            stack.extend(adjacency[node])
        seen |= members
        components.append(tuple(sorted(members)))
    return sorted(components, key=lambda members: group_key(members))


def group_key(members: tuple[str, ...] | list[str]) -> str:
    return ';'.join(sorted(members))


def _dot(left: list[float], right: list[float]) -> float:
    return fsum(a * b for a, b in zip(left, right))


def _negative_cycle(nodes: list[str], edges: list[tuple[str, str, float]]) -> bool:
    """Bellman-Ford：差分约束图存在负权环即不可行。nodes 含锚点 '__anchor__'。"""
    distance = {node: 0.0 for node in nodes}  # 全零初始化等价于增设超级源点
    for _ in range(len(nodes) - 1):
        changed = False
        for source, target, weight in edges:
            candidate = distance[source] + weight
            if candidate + FEAS_TOLERANCE < distance[target]:
                distance[target] = candidate
                changed = True
        if not changed:
            return False
    for source, target, weight in edges:
        if distance[source] + weight + FEAS_TOLERANCE < distance[target]:
            return True
    return False


def _group_graph(members: tuple[str, ...], relations: list[Relation], fixed: dict[str, float]):
    membership = set(members)
    anchor = '__anchor__'
    nodes = [anchor, *members]
    edges: list[tuple[str, str, float]] = []
    for relation in relations:
        if relation.strong_id in membership and relation.weak_id in membership:
            # F_weak - F_strong <= -min_diff
            edges.append((relation.strong_id, relation.weak_id, -relation.min_diff_n))
    for piece in members:
        if piece in fixed:
            value = fixed[piece]
            edges.append((anchor, piece, value))       # F_piece <= 0 + value
            edges.append((piece, anchor, -value))      # 0 <= F_piece - value
    return nodes, edges


def group_feasibility(relations: list[Relation], fixed: dict[str, float]):
    """逐连通分量判定可行性，返回（成员, 组内关系, 复测成本, 是否可行），按分量键排序。"""
    result = []
    for members in group_components(relations):
        membership = set(members)
        group_relations = [relation for relation in relations
                           if relation.strong_id in membership and relation.weak_id in membership]
        cost = fsum(relation.retest_cost for relation in group_relations)
        nodes, edges = _group_graph(members, group_relations, fixed)
        feasible = not _negative_cycle(nodes, edges)
        result.append((members, group_relations, cost, feasible))
    return result


def _build_system(relations: list[Relation], base: dict[str, float],
                  fixed: dict[str, float], free_ids: list[str]):
    """力差约束作用在最终值 F=base+δ（自由件）或 fixed（锁定件）上：

        delta_strong - delta_weak >= min_diff - value_strong + value_weak
    两端都锁定的关系在自由变量空间无系数，仅由差分约束图负责可行性。
    """
    columns = {piece: index for index, piece in enumerate(free_ids)}

    def current(piece: str) -> float:
        return fixed[piece] if piece in fixed else base[piece]

    rows: list[dict] = []
    for relation in relations:
        coefficients = {columns[piece]: sign for piece, sign in (
            (relation.strong_id, 1.0), (relation.weak_id, -1.0)) if piece in columns}
        bound = relation.min_diff_n - current(relation.strong_id) + current(relation.weak_id)
        rows.append({'relation': relation, 'coefficients': coefficients, 'rhs': bound})
    return rows


def _minimum_projection(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """可行多面体上的原点投影（Dykstra 交替投影，纯标准库）。

    可行性已由差分约束图（Bellman-Ford 负权环）保证。逐约束做半空间投影并配辅助增量，
    对相关、重复、零相关约束稳健，无需矩阵求逆或主动集簿记，收敛到唯一最小范数解。
    """
    n = len(matrix[0])
    if not matrix:
        return [0.0] * n
    norms = [_dot(row, row) for row in matrix]
    point = [0.0] * n
    increments = [[0.0] * n for _ in matrix]
    for _ in range(MAX_SWEEPS):
        largest_step = 0.0
        for index, row in enumerate(matrix):
            if norms[index] <= 1e-24:
                continue
            # Dykstra：先加回上一次该集合的辅助增量，再投影到半空间 row·x >= rhs。
            candidate = [point[k] + increments[index][k] for k in range(n)]
            gap = rhs[index] - _dot(row, candidate)
            if gap <= FEAS_TOLERANCE:
                projected = candidate
            else:
                factor = gap / norms[index]
                projected = [candidate[k] + factor * row[k] for k in range(n)]
            increments[index] = [candidate[k] - projected[k] for k in range(n)]
            largest_step = max(largest_step, max(abs(projected[k] - point[k]) for k in range(n)))
            point = projected
        # Dykstra 极限点即最小范数可行投影；步长收敛后停止，最终再做可行性兜底。
        if largest_step <= SOLVER_TOLERANCE:
            break
    worst = max(rhs[i] - _dot(matrix[i], point) for i in range(len(matrix)))
    if worst > FEAS_TOLERANCE * 100:
        raise ValueError('力差校正投影未达到可行精度，请缩减关系数量或放宽最小力差后重试。')
    return point


def solve(relations: list[Relation], base: dict[str, float],
          fixed: dict[str, float], involved: set[str]) -> SolveOutcome:
    """在给定活动关系、基线估值与锁定估值下求最小平方校正。"""
    free_ids = sorted(piece for piece in involved if piece not in fixed)
    missing = [piece for piece in free_ids if base.get(piece) is None]
    if missing:
        raise ValueError('试片 ' + '、'.join(sorted(missing)) + ' 缺少可用估值，无法纳入力差校正。')
    # 可行性按连通分量用负权环判定（含两端锁定的常量关系）。
    violations: list[dict] = []
    infeasible_relations: set[int] = set()
    for members, group_relations, _cost, feasible in group_feasibility(relations, fixed):
        if feasible:
            continue
        membership = set(members)
        for relation in group_relations:
            infeasible_relations.add(relation.relation_id)
            current_s = fixed.get(relation.strong_id, base.get(relation.strong_id))
            current_w = fixed.get(relation.weak_id, base.get(relation.weak_id))
            shortfall = relation.min_diff_n - (current_s - current_w)
            if shortfall > FEAS_TOLERANCE:
                violations.append({'relation_id': relation.relation_id,
                                   'strong_id': relation.strong_id, 'weak_id': relation.weak_id,
                                   'shortfall_n': round(shortfall, 6)})
    if infeasible_relations:
        return SolveOutcome(False, {piece: 0.0 for piece in free_ids}, 0.0, violations)
    system = _build_system(relations, base, fixed, free_ids)
    free_rows = [row for row in system if row['coefficients']]
    matrix = [[0.0] * len(free_ids) for _ in free_rows]
    rhs = [0.0] * len(free_rows)
    for row_index, row in enumerate(free_rows):
        for column, coefficient in row['coefficients'].items():
            matrix[row_index][column] = coefficient
        rhs[row_index] = row['rhs']
    projection = _minimum_projection(matrix, rhs) if free_rows else [0.0] * len(free_ids)
    deltas = {piece: (projection[column] if abs(projection[column]) > SOLVER_TOLERANCE else 0.0)
              for column, piece in enumerate(free_ids)}
    squared_change = fsum(value * value for value in deltas.values())
    return SolveOutcome(True, deltas, squared_change, [])


def suspend_for_feasibility(relations: list[Relation], base: dict[str, float],
                            fixed: dict[str, float],
                            involved: set[str]) -> tuple[list[Relation], list[list[Relation]], list[float]]:
    """暂挂全部不可行关系组，直到剩余关系可行。

    各连通分量独立，不可行组彼此不影响；被暂挂组按复测总成本升序返回，首位即复测
    总成本最低的建议组。返回（剩余活动关系, 被暂挂各组, 各组成本）。
    """
    report = group_feasibility(relations, fixed)
    bad = [item for item in report if not item[3]]
    if not bad:
        return list(relations), [], []
    bad.sort(key=lambda item: (item[2], group_key(item[0])))
    suspended_relations: set[int] = set()
    suspended_groups: list[list[Relation]] = []
    suspended_costs: list[float] = []
    for _members, group_relations, cost, _feasible in bad:
        suspended_groups.append(group_relations)
        suspended_costs.append(cost)
        suspended_relations.update(relation.relation_id for relation in group_relations)
    remaining = [relation for relation in relations if relation.relation_id not in suspended_relations]
    confirmation = solve(remaining, base, fixed, involved)
    if not confirmation.feasible:
        raise ValueError('暂挂不可行组后仍存在力差冲突，请检查关系与锁定估值。')
    return remaining, suspended_groups, suspended_costs


def corrected_values(base: dict[str, float], fixed: dict[str, float],
                     deltas: dict[str, float]) -> dict[str, float]:
    """合并锁定值与校正增量，得到每件试片的最新估值。

    覆盖基线估值、锁定值与二者并集：仅出现在锁定值中的历史/留出件直接取锁定实测。
    """
    result = {}
    for piece in set(base) | set(fixed):
        if piece in fixed:
            result[piece] = fixed[piece]
        elif base.get(piece) is None:
            result[piece] = None
        else:
            result[piece] = base[piece] + deltas.get(piece, 0.0)
    return result
