from enum import StrEnum


class Role(StrEnum):
    ADMIN = 'admin'
    ANALYST = 'analyst'
    VIEWER = 'viewer'


class RunStatus(StrEnum):
    QUEUED = 'queued'
    RUNNING = 'running'
    COMPLETED = 'completed'
    FAILED = 'failed'


class Decision(StrEnum):
    APPROVED = 'approved'
    REJECTED = 'rejected'


class RelationStatus(StrEnum):
    ACTIVE = 'active'          # 参与校正的有效关系
    SUSPENDED = 'suspended'    # 无解暂挂，等待复测
    CONFIRMED = 'confirmed'    # 复测带回实测后确认恢复


class ClaimStatus(StrEnum):
    CLAIMED = 'claimed'        # 已领单，估值照原单固定
    RELEASED = 'released'      # 领单后被复测实测覆盖而解除固定


class GroupState(StrEnum):
    ACTIVE = 'active'          # 正常领单
    PAUSED = 'paused'          # 合组重算期间暂停新发单
