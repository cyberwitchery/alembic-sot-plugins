"""what a user can do to a run. views and the rest api both go through here."""

from alembic_runner import JobState
from alembic_runner.django import hosting
from alembic_runner.django.hosting import ActionError, move
from core.choices import JobStatusChoices
from django.db import transaction
from django.utils import timezone

from .models import Run, RunKindChoices
from .settings import setting

QUEUE = "netbox_alembic.alembic"

__all__ = [
    "ActionError",
    "approve",
    "drop_inputs",
    "end_job",
    "job_state",
    "move",
    "reconcile",
    "refusal",
    "reject",
    "request_run",
    "resume",
]

JOB_STATES = {
    JobStatusChoices.STATUS_PENDING: JobState.QUEUED,
    JobStatusChoices.STATUS_SCHEDULED: JobState.QUEUED,
    JobStatusChoices.STATUS_RUNNING: JobState.RUNNING,
    JobStatusChoices.STATUS_COMPLETED: JobState.FINISHED,
    JobStatusChoices.STATUS_ERRORED: JobState.FAILED,
    JobStatusChoices.STATUS_FAILED: JobState.FAILED,
}


def job_state(run):
    """the state of the last job queued for `run`."""
    job = run.jobs.order_by("-pk").first()
    if job is None:
        return JobState.MISSING
    # a status netbox adds later is taken as running: the run is left alone.
    return JOB_STATES.get(job.status, JobState.RUNNING)


def end_job(run, error):
    """mark the last job queued for `run` errored, with `error`, if it never started.
    a plain update, not `Job.terminate()`: that sends `job_end`, whose event rules
    can raise, and notifies the user, who gets the error from the action anyway."""
    job = run.jobs.order_by("-pk").first()
    if job is not None and JOB_STATES.get(job.status) is JobState.QUEUED:
        run.jobs.filter(pk=job.pk).update(
            status=JobStatusChoices.STATUS_ERRORED, error=error, completed=timezone.now()
        )


def reconcile(run):
    """end `run` if it waits on a job that ended or is gone."""
    return hosting.reconcile_run(run, job_state)


def drop_inputs():
    """drop the input snapshot of runs over for longer than `input_retention_days`."""
    return hosting.drop_inputs(Run, setting("input_retention_days"))


def _queue(queued, job, run, user):
    # netbox records the job now and hands it to rq once the transaction commits.
    job.enqueue(instance=run, user=user, queue_name=QUEUE)
    queued(run)


def refusal(run, user):
    """why `user` may not approve `run`, or None."""
    return hosting.refusal(
        run, user, setting("require_distinct_approver"), setting("plan_ttl_hours")
    )


def request_run(flow, user, kind=RunKindChoices.PLAN):
    """start a plan or drift run. a new plan supersedes the flow's open ones."""
    from .jobs import PlanRunJob

    with hosting.queueing(end_job) as queued:
        run = hosting.create_run(Run, flow, user, kind, supersede=kind == RunKindChoices.PLAN)
        _queue(queued, PlanRunJob, run, user)
    return run


def approve(run, user):
    from .jobs import ApplyRunJob

    with hosting.queueing(end_job) as queued:
        run = hosting.locked(run)
        hosting.check_approver(run, user, setting("require_distinct_approver"))
        approved = hosting.approve(run, user, setting("plan_ttl_hours"))
        if approved:
            _queue(queued, ApplyRunJob, run, user)
    if not approved:
        raise ActionError("This plan is too old to approve. Plan again.")
    return run


def reject(run, user):
    with transaction.atomic():
        run = hosting.locked(run)
        hosting.check_approver(run, user, setting("require_distinct_approver"))
        return hosting.reject(run, user)


def resume(run, user):
    """re-run the approved plan of a failed apply; alembic's journal skips what landed."""
    from .jobs import ApplyRunJob

    with hosting.queueing(end_job) as queued:
        run = hosting.locked(run)
        hosting.check_resumable(run, user, job_state(run))
        _queue(queued, ApplyRunJob, run, user)
    return run
