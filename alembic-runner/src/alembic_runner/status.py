"""run states and the transitions between them."""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum


class RunStatus(str, Enum):
    PENDING = "pending"
    PLANNING = "planning"
    NO_CHANGES = "no_changes"
    DRIFTED = "drifted"
    FAILED = "failed"
    AWAITING_APPROVAL = "awaiting_approval"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"
    EXPIRED = "expired"
    APPROVED = "approved"
    APPLYING = "applying"
    APPLIED = "applied"
    STALE = "stale"
    APPLY_FAILED = "apply_failed"
    OUTCOME_UNKNOWN = "outcome_unknown"


TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.PENDING: frozenset({RunStatus.PLANNING, RunStatus.FAILED, RunStatus.SUPERSEDED}),
    # an edit to the flow supersedes a run before it applies; see django.hosting.EDIT_SUPERSEDES.
    RunStatus.PLANNING: frozenset(
        {
            RunStatus.NO_CHANGES,
            RunStatus.DRIFTED,
            RunStatus.AWAITING_APPROVAL,
            RunStatus.FAILED,
            RunStatus.SUPERSEDED,
        }
    ),
    RunStatus.AWAITING_APPROVAL: frozenset(
        {RunStatus.APPROVED, RunStatus.REJECTED, RunStatus.SUPERSEDED, RunStatus.EXPIRED}
    ),
    RunStatus.APPROVED: frozenset({RunStatus.APPLYING, RunStatus.FAILED, RunStatus.SUPERSEDED}),
    RunStatus.APPLYING: frozenset(
        {
            RunStatus.APPLIED,
            RunStatus.STALE,
            RunStatus.APPLY_FAILED,
            RunStatus.OUTCOME_UNKNOWN,
        }
    ),
    # a failed apply leaves a journal behind: re-running the same plan resumes it.
    # a newer plan for the flow takes that option away.
    RunStatus.APPLY_FAILED: frozenset({RunStatus.APPLYING, RunStatus.SUPERSEDED}),
}

# a run in one of these is over: no move leaves it. a failed apply is not, it can
# still resume. one whose outcome is unknown is: a create got no answer, and the same
# plan again could create objects twice.
TERMINAL = frozenset(s for s in RunStatus if s not in TRANSITIONS)

# at most one run per flow is in one of these; hosts enforce it in the database.
ACTIVE = frozenset(
    {
        RunStatus.PENDING,
        RunStatus.PLANNING,
        RunStatus.AWAITING_APPROVAL,
        RunStatus.APPROVED,
        RunStatus.APPLYING,
    }
)

# an apply job starts from these: an approval, or a failed apply it resumes.
STARTABLE = frozenset({RunStatus.APPROVED, RunStatus.APPLY_FAILED})

# a job works on a run in one of these: it waits for its job to move it on.
WORKED_ON = frozenset(
    {RunStatus.PENDING, RunStatus.PLANNING, RunStatus.APPROVED, RunStatus.APPLYING}
)


class JobState(str, Enum):
    """the latest job of a run, as its host records it."""

    QUEUED = "queued"
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"
    MISSING = "missing"


_JOB_ENDED = {
    JobState.FINISHED: "Its job ended while the run was still {}.",
    JobState.FAILED: "Its job failed while the run was still {}.",
    JobState.MISSING: "Its job is gone; the run was still {}.",
}


def failure_status(current: RunStatus | str) -> RunStatus | None:
    """where a run goes when its job fails: a failed plan is over, a failed apply
    can be resumed, and a run no job was working on stays as it is."""
    current = RunStatus(current)
    if current in (RunStatus.PENDING, RunStatus.PLANNING, RunStatus.APPROVED):
        return RunStatus.FAILED
    if current is RunStatus.APPLYING:
        return RunStatus.APPLY_FAILED
    return None


def reconcile(
    current: RunStatus | str, error: str, job: JobState | str
) -> tuple[RunStatus, str] | None:
    """where a run goes when the job working on it ended or is gone, and the error
    it gets, or None while that job can still move it. an approved run whose
    apply waited for a busy target holds without a job, and stays."""
    current, job = RunStatus(current), JobState(job)
    if current not in WORKED_ON or job not in _JOB_ENDED:
        return None
    if current is RunStatus.APPROVED and error:
        return None
    return failure_status(current), _JOB_ENDED[job].format(current.value)


def drops_input(
    current: RunStatus | str, changed: datetime | None, now: datetime, retention_days: int | None
) -> bool:
    """whether a run's input snapshot can go: the run is over, and its last change
    is more than `retention_days` old. `0` or None keeps every input, and a run
    with no recorded change keeps its own."""
    if not retention_days or changed is None:
        return False
    return RunStatus(current) in TERMINAL and now - changed > timedelta(days=retention_days)


class TransitionError(ValueError):
    pass


def check_transition(current: RunStatus | str, new: RunStatus | str) -> RunStatus:
    """return `new` as a status, or raise when the move from `current` is not allowed."""
    current, new = RunStatus(current), RunStatus(new)
    if new not in TRANSITIONS.get(current, frozenset()):
        raise TransitionError(f"a run cannot move from {current.value} to {new.value}")
    return new
