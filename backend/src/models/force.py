from sqlalchemy import JSON, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base


class ForceRelation(Base):
    """同批拉片的成对强弱关系：strong 的破坏力须比 weak 高至少 min_diff_n。"""

    __tablename__ = 'force_relations'
    __table_args__ = (UniqueConstraint('run_id', 'strong_id', 'weak_id', name='uq_force_relation_pair'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), index=True)
    strong_id: Mapped[str] = mapped_column(String(64), index=True)
    weak_id: Mapped[str] = mapped_column(String(64), index=True)
    min_diff_n: Mapped[float] = mapped_column()
    retest_cost: Mapped[float] = mapped_column()
    status: Mapped[str] = mapped_column(String(16), index=True)
    source: Mapped[str] = mapped_column(String(16), default='intake')
    group_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[str] = mapped_column(String(32))


class ForceClaim(Base):
    """待检试片领单记录。重试不新增单据，同一运行同一试片仅一条。"""

    __tablename__ = 'force_claims'
    __table_args__ = (UniqueConstraint('run_id', 'piece_id', name='uq_force_claim_piece'),)

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), index=True)
    piece_id: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    locked_estimate_n: Mapped[float] = mapped_column()
    actual_force_n: Mapped[float | None] = mapped_column(nullable=True)
    actor_id: Mapped[int] = mapped_column(ForeignKey('accounts.id'))
    created_at: Mapped[str] = mapped_column(String(32))
    updated_at: Mapped[str] = mapped_column(String(32))


class ForceCorrection(Base):
    """每个运行一份的力差校正快照，随录入、领单、复测同步重算并整体替换。"""

    __tablename__ = 'force_corrections'

    run_id: Mapped[int] = mapped_column(ForeignKey('analysis_runs.id'), primary_key=True)
    version: Mapped[int] = mapped_column(default=1)
    feasible: Mapped[bool] = mapped_column()
    state: Mapped[dict] = mapped_column(JSON)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[str] = mapped_column(String(32))
