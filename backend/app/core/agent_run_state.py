from enum import Enum, IntEnum


class RunProtocol(IntEnum):
    LEGACY = 1
    HARNESS = 2


class AgentRunStatus(str, Enum):
    """Agent 执行任务的生命周期状态。"""

    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    INTERRUPTED = "interrupted"  # 旧协议保留，绝不用于 Harness 恢复。


# 业务层允许的状态转换规则。
# 数据库层还需要通过条件更新保证并发安全。
ALLOWED_TRANSITIONS = {
    AgentRunStatus.PENDING: frozenset(
        {
            AgentRunStatus.RUNNING,
            AgentRunStatus.CANCELLED,
            AgentRunStatus.INTERRUPTED,
        }
    ),
    AgentRunStatus.RUNNING: frozenset(
        {
            AgentRunStatus.WAITING,
            AgentRunStatus.PAUSED,
            AgentRunStatus.TIMED_OUT,
            AgentRunStatus.COMPLETED,
            AgentRunStatus.FAILED,
            AgentRunStatus.CANCELLED,
            AgentRunStatus.INTERRUPTED,
        }
    ),
    AgentRunStatus.WAITING: frozenset(
        {AgentRunStatus.RUNNING, AgentRunStatus.CANCELLED}
    ),
    AgentRunStatus.PAUSED: frozenset(
        {AgentRunStatus.RUNNING, AgentRunStatus.CANCELLED}
    ),
    AgentRunStatus.COMPLETED: frozenset(),
    AgentRunStatus.TIMED_OUT: frozenset(),
    AgentRunStatus.FAILED: frozenset(),
    AgentRunStatus.CANCELLED: frozenset(),
    AgentRunStatus.INTERRUPTED: frozenset(),
}


def can_transition(
    current: AgentRunStatus,
    target: AgentRunStatus,
) -> bool:
    """判断 Agent Run 是否允许从当前状态转换为目标状态。"""

    return target in ALLOWED_TRANSITIONS[current]


def is_terminal(status: AgentRunStatus) -> bool:
    """判断执行任务是否已进入不可再变更的终态。"""

    return status in {
        AgentRunStatus.COMPLETED,
        AgentRunStatus.FAILED,
        AgentRunStatus.CANCELLED,
        AgentRunStatus.TIMED_OUT,
        AgentRunStatus.INTERRUPTED,
    }
