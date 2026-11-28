from pydantic import BaseModel, ConfigDict, Field

from src.constants.workflow import ClaimStatus, GroupState, RelationStatus


class RelationIn(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    strong_id: str = Field(min_length=1, max_length=64)
    weak_id: str = Field(min_length=1, max_length=64)
    min_diff_n: float = Field(gt=0, le=5000)
    retest_cost: float = Field(gt=0, le=1_000_000)


class RelationBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    relations: list[RelationIn] = Field(min_length=1, max_length=500)


class RelationInfo(BaseModel):
    id: int
    strong_id: str
    weak_id: str
    min_diff_n: float
    retest_cost: float
    status: RelationStatus
    source: str
    group_key: str | None


class ClaimIn(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    piece_id: str = Field(min_length=1, max_length=64)


class ClaimInfo(BaseModel):
    id: int
    piece_id: str
    status: ClaimStatus
    locked_estimate_n: float
    actual_force_n: float | None
    created_at: str
    updated_at: str


class RetestIn(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    piece_id: str = Field(min_length=1, max_length=64)
    actual_force_n: float = Field(gt=0, le=5000)
    # 复测同时带回的新增/确认关系；缺省仅回填实测
    relations: list[RelationIn] = Field(default_factory=list, max_length=500)


class CorrectionGroup(BaseModel):
    group_key: str
    members: list[str]
    state: GroupState
    retest_cost: float
    relation_ids: list[int]
    suspended: bool


class CorrectionPiece(BaseModel):
    piece_id: str
    base_estimate_n: float | None
    corrected_estimate_n: float | None
    delta_n: float
    locked: bool
    lock_reason: str | None
    claim_status: ClaimStatus | None


class CorrectionInfo(BaseModel):
    run_id: int
    version: int
    feasible: bool
    squared_change: float
    groups: list[CorrectionGroup]
    pieces: list[CorrectionPiece]
    suspended_groups: list[CorrectionGroup]
    retest_recommendation: CorrectionGroup | None
    note: str | None
    updated_at: str
