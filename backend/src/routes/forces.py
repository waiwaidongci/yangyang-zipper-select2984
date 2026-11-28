from fastapi import APIRouter
from fastapi.responses import Response

from src.controllers.dependencies import Actor, Db, Writer
from src.schemas.forces import (
    ClaimIn, ClaimInfo, CorrectionInfo, RelationBatch, RelationInfo, RetestIn,
)
from src.services import forces
from src.utils.csv_files import write_rows

router = APIRouter(prefix='/runs/{run_id}/force')

FORCE_QUEUE_COLUMNS = (
    'position', 'id', 'batch_id', 'base_estimate_n', 'corrected_estimate_n', 'delta_n',
    'retest_force_n', 'locked', 'action', 'force_flags',
)


@router.get('/correction', response_model=CorrectionInfo)
def correction(run_id: int, session: Db, actor: Actor):
    return forces.correction_info(session, run_id, actor)


@router.get('/relations', response_model=list[RelationInfo])
def relations(run_id: int, session: Db, actor: Actor):
    return forces.list_relations(session, run_id, actor)


@router.post('/relations', response_model=CorrectionInfo)
def intake(run_id: int, payload: RelationBatch, session: Db, actor: Writer):
    return forces.add_relations(session, run_id, payload, actor)


@router.get('/claims', response_model=list[ClaimInfo])
def claims(run_id: int, session: Db, actor: Actor):
    return forces.list_claims(session, run_id, actor)


@router.post('/claims', response_model=CorrectionInfo)
def claim(run_id: int, payload: ClaimIn, session: Db, actor: Writer):
    return forces.claim_piece(session, run_id, payload, actor)


@router.post('/retest', response_model=CorrectionInfo)
def retest(run_id: int, payload: RetestIn, session: Db, actor: Writer):
    return forces.submit_retest(session, run_id, payload, actor)


@router.get('/queue')
def queue(run_id: int, session: Db, actor: Actor):
    return {'rows': forces.retest_queue_view(session, run_id, actor)}


@router.get('/queue/export')
def queue_export(run_id: int, session: Db, actor: Actor):
    rows = forces.retest_queue_view(session, run_id, actor)
    return Response(
        write_rows(list(FORCE_QUEUE_COLUMNS), rows), media_type='text/csv',
        headers={'Content-Disposition': f'attachment; filename="run-{run_id}-force-queue.csv"'})
