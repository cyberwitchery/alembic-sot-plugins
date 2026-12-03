"""what a user can do to a run. views, the rest api and the approval workflow
hooks all go through here."""

from alembic_runner import JobState, RunStatus
from alembic_runner.django import hosting
from alembic_runner.django.hosting import ActionError, move
from django.db import transaction
from django.utils import timezone

from .models import Run, RunKindChoices
from .settings import setting

__all__ = [
    "ActionError",
    "approve",
    "end_job",
    "job_state",
    "move",
    "reconcile",
    "refusal",
    "reject",
    "request_run",
    "resume",
    "workflow_approved",
    "workflow_denied",
    "workflow_for",
]


def enqueue(job_class_name, run, user):
    """queue one of the app's jobs for `run`, on the job's own queue, and record
    it on the run. call inside `hosting.queueing()`: nautobot saves the job
    result now and hands the job to celery once the transaction commits."""
    from nautobot.extras.models import Job, JobResult

    try:
        job_model = Job.objects.get(
            module_name="nautobot_alembic.jobs", job_class_name=job_class_name
        )
    except Job.DoesNotExist:
        raise ActionError(
            f"The app's {job_class_name} job is not installed. Run nautobot-server post_upgrade."
        ) from None
    run.job_result = JobResult.enqueue_job(job_model, user, job_kwargs={"run_id": str(run.pk)})
    Run.objects.filter(pk=run.pk).update(job_result=run.job_result)


def _queue(queued, job_class_name, run, user):
    enqueue(job_class_name, run, user)
    queued(run)


def job_state(run):
    """the state of the last job queued for `run`, recorded on it."""
    from nautobot.extras.choices import JobResultStatusChoices as S

    result = run.job_result
    if result is None:
        return JobState.MISSING
    if result.status in (S.STATUS_PENDING, S.STATUS_RECEIVED, S.STATUS_RETRY):
        return JobState.QUEUED
    if result.status == S.STATUS_SUCCESS:
        return JobState.FINISHED
    if result.status in (S.STATUS_FAILURE, S.STATUS_REVOKED, S.STATUS_REJECTED):
        return JobState.FAILED
    # started, or a state celery adds later: the run is left alone.
    return JobState.RUNNING


def end_job(run, error):
    """mark the last job queued for `run` failed, with `error`, if it never started."""
    from nautobot.extras.choices import JobResultStatusChoices as S

    result = run.job_result
    if result is not None and job_state(run) is JobState.QUEUED:
        result.set_status(S.STATUS_FAILURE)
        result.traceback = error
        result.save()


def reconcile(run):
    """end `run` if it waits on a job that ended or is gone."""
    return hosting.reconcile_run(run, job_state)


def drop_inputs():
    """drop the input snapshot of runs over for longer than `input_retention_days`."""
    return hosting.drop_inputs(Run, setting("input_retention_days"))


def refusal(run, user):
    """why `user` may not approve `run` with the app's own action, or None."""
    return hosting.refusal(
        run, user, setting("require_distinct_approver"), setting("plan_ttl_hours")
    )


def request_run(flow, user, kind=RunKindChoices.PLAN):
    """start a plan or drift run. a new plan supersedes the flow's open ones and
    cancels their pending approval workflows."""
    with hosting.queueing(end_job) as queued:
        run = hosting.create_run(
            Run,
            flow,
            user,
            kind,
            supersede=kind == RunKindChoices.PLAN,
            retire=Run.cancel_workflows,
        )
        _queue(queued, "PlanRun", run, user)
    return run


def workflow_for(run):
    """the run's pending approval workflow, if one applies to it."""
    from nautobot.extras.choices import ApprovalWorkflowStateChoices

    return run.associated_approval_workflows.filter(
        current_state=ApprovalWorkflowStateChoices.PENDING
    ).first()


def _approve(queued, run, user):
    """approve a locked run and queue its apply."""
    approved = hosting.approve(run, user, setting("plan_ttl_hours"))
    if approved:
        _queue(queued, "ApplyRun", run, user)
    return approved


def approve(run, user):
    """the app's own approval, for a run no approval workflow applies to."""
    with hosting.queueing(end_job) as queued:
        run = hosting.locked(run)
        if workflow_for(run) is not None:
            raise ActionError("This run is approved through its approval workflow.")
        hosting.check_approver(run, user, setting("require_distinct_approver"))
        approved = _approve(queued, run, user)
    if not approved:
        raise ActionError("This plan is too old to approve. Plan again.")
    return run


def reject(run, user):
    with transaction.atomic():
        run = hosting.locked(run)
        if workflow_for(run) is not None:
            raise ActionError("This run is rejected through its approval workflow.")
        hosting.check_approver(run, user, setting("require_distinct_approver"))
        return hosting.reject(run, user)


def resume(run, user):
    """re-run the approved plan of a failed apply; alembic's journal skips what landed."""
    with hosting.queueing(end_job) as queued:
        run = hosting.locked(run)
        hosting.check_resumable(run, user, job_state(run))
        _queue(queued, "ApplyRun", run, user)
    return run


def _approvers(approval_workflow):
    from nautobot.extras.choices import ApprovalWorkflowStateChoices
    from nautobot.extras.models import ApprovalWorkflowStageResponse

    return list(
        ApprovalWorkflowStageResponse.objects.filter(
            approval_workflow_stage__approval_workflow=approval_workflow,
            state=ApprovalWorkflowStateChoices.APPROVED,
        )
        .select_related("user")
        .order_by("last_updated")
    )


def workflow_approved(run, approval_workflow):
    """a workflow's last stage approved the run. the requester alone approving it
    does not count when a distinct approver is required."""
    responses = _approvers(approval_workflow)
    with hosting.queueing(end_job) as queued:
        run = hosting.locked(run)
        if run.status != RunStatus.AWAITING_APPROVAL.value:
            return
        others = [r.user for r in responses if r.user_id != run.requested_by_id]
        if setting("require_distinct_approver") and not others:
            move(
                run,
                RunStatus.REJECTED,
                error="Only the requester approved this run; someone else has to.",
                finished_at=timezone.now(),
            )
            return
        _approve(queued, run, (others or [r.user for r in responses] or [None])[-1])


def workflow_denied(run, approval_workflow):
    responses = _approvers(approval_workflow)
    with transaction.atomic():
        run = hosting.locked(run)
        if run.status != RunStatus.AWAITING_APPROVAL.value:
            return
        hosting.reject(run, responses[-1].user if responses else None)
