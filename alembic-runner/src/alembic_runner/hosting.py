"""run bookkeeping the host apps share: moves, locks, approval checks and the job
wrapper. it needs django, so only the host apps import it; the rest of the core
stays stdlib-only.

a host's run model carries the fields both apps define: `flow`, `kind`,
`status`, `requested_by`, `decided_by`, `decided_at`, `planned_at`,
`apply_started_at`, `finished_at`, `plan`, `plan_sha256`, `approved_sha256`,
`error`, `output`."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import timedelta
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .pipeline import Outcome, RunFailed, approved_plan
from .plan import Plan
from .status import (
    STARTABLE,
    RunStatus,
    TransitionError,
    abandon_refusal,
    check_transition,
    failure_status,
)

# a new plan of a flow takes these runs' place.
SUPERSEDABLE = (RunStatus.AWAITING_APPROVAL.value, RunStatus.APPLY_FAILED.value)
# an edit to a flow takes the place of every run not applying yet: each was
# planned, or approved, for the flow as it was.
EDIT_SUPERSEDES = (
    RunStatus.PENDING.value,
    RunStatus.PLANNING.value,
    RunStatus.APPROVED.value,
    *SUPERSEDABLE,
)


class ActionError(ValidationError):
    """a run cannot do what was asked of it in its current state."""


class TargetBusy(Exception):
    """another run is applying to the target, so this one cannot start yet."""


def _save(run) -> None:
    # nautobot validates on save through `validated_save`; netbox has only `save`.
    getattr(run, "validated_save", run.save)()


def move(run, new: RunStatus | str, **fields: Any):
    """move a locked run to `new`, setting `fields`, or raise ActionError."""
    try:
        check_transition(run.status, new)
    except TransitionError as e:
        raise ActionError(str(e)) from e
    run.status = RunStatus(new).value
    for name, value in fields.items():
        setattr(run, name, value)
    _save(run)
    return run


def locked(run):
    return type(run).objects.select_for_update().get(pk=run.pk)


def expired(run, ttl_hours: int | None) -> bool:
    return bool(
        ttl_hours
        and run.planned_at
        and timezone.now() > run.planned_at + timedelta(hours=ttl_hours)
    )


def supersede_runs(model, flow, statuses, retire: Callable = lambda run: None) -> None:
    """move the flow's runs in `statuses` to superseded, each passed to `retire`
    first. call inside a transaction."""
    for run in model.objects.select_for_update().filter(flow=flow, status__in=statuses):
        retire(run)
        move(run, RunStatus.SUPERSEDED, finished_at=timezone.now())


def create_run(model, flow, user, kind: str, supersede: bool, retire: Callable = lambda run: None):
    """create a pending run of `flow`. a plan (`supersede`) takes the place of the
    flow's waiting runs. call inside a transaction."""
    if supersede:
        supersede_runs(model, flow, SUPERSEDABLE, retire)
    try:
        with transaction.atomic():
            return model.objects.create(flow=flow, kind=kind, requested_by=user)
    except IntegrityError:
        raise ActionError("This flow already has a run in progress.") from None


def _approve_perm(run) -> str:
    return f"{run._meta.app_label}.approve_run"


def refusal(run, user, distinct: bool, ttl_hours: int | None = None) -> str | None:
    """why `user` may not approve or reject `run`, or None if they may."""
    if not user.has_perm(_approve_perm(run), run):
        return "You may not approve or reject this run."
    if distinct and run.requested_by_id == user.pk:
        return "Someone other than the requester approves this run."
    if expired(run, ttl_hours):
        return "This plan is too old to approve. Plan again."
    return None


def check_approver(run, user, distinct: bool) -> None:
    reason = refusal(run, user, distinct)
    if reason:
        raise PermissionDenied(reason)


def approve(run, user, ttl_hours: int | None) -> bool:
    """move a locked, waiting run to approved, or to expired when its plan is too
    old. returns whether it was approved; the caller queues the apply."""
    if expired(run, ttl_hours):
        move(run, RunStatus.EXPIRED, finished_at=timezone.now())
        return False
    move(
        run,
        RunStatus.APPROVED,
        decided_by=user,
        decided_at=timezone.now(),
        approved_sha256=run.plan_sha256,
    )
    return True


def reject(run, user):
    now = timezone.now()
    return move(run, RunStatus.REJECTED, decided_by=user, decided_at=now, finished_at=now)


def check_resumable(run, user) -> None:
    if not user.has_perm(_approve_perm(run), run):
        raise PermissionDenied("You may not resume this run.")
    if run.status not in STARTABLE:
        raise ActionError("Only an approved run or a failed apply can be started.")


def abandon(run, user, expected: str | None = None):
    """move a run whose job is gone to where that job's failure would have: a
    plan to failed, an apply to apply_failed, which resume starts again. only a
    superuser may, since an apply still running would race the resumed one.
    with `expected`, the status the caller saw, a run no longer in it is left as
    it is; without it, the run is abandoned in whatever status it has."""
    if not (user.is_active and user.is_superuser):
        raise PermissionDenied("Only a superuser may abandon a run.")
    with transaction.atomic():
        run = locked(run)
        reason = abandon_refusal(run.status, expected)
        if reason:
            raise ActionError(reason)
        new = failure_status(run.status)
        fields: dict[str, Any] = {"error": f"Abandoned by {user}, who took its job to be gone."}
        if new is RunStatus.FAILED:
            fields["finished_at"] = timezone.now()
        return move(run, new, **fields)


# jobs


def transition(run, new: RunStatus | str, **fields: Any) -> None:
    with transaction.atomic():
        move(locked(run), new, **fields)
    run.refresh_from_db()


def settle(run, outcome: Outcome, **fields: Any) -> None:
    """store what a pipeline step decided on the run."""
    if outcome.finished:
        fields["finished_at"] = timezone.now()
    transition(run, outcome.status, **outcome.fields, **fields)


def fail(run, message: str, output: str = "") -> None:
    """record a failure on the run, in the status its phase fails into."""
    fields: dict[str, Any] = {"error": message}
    if output:
        fields["output"] = output
    with transaction.atomic():
        run = locked(run)
        new = failure_status(run.status)
        if new is RunStatus.FAILED:
            fields["finished_at"] = timezone.now()
        if new is not None:
            move(run, new, **fields)


def defer(run, message: str) -> None:
    """leave a run that could not start in its status. an approved run gets the
    reason; a failed apply keeps the error it failed with."""
    with transaction.atomic():
        run = locked(run)
        if run.status == RunStatus.APPROVED.value:
            run.error = message
            _save(run)


def run_guarded(run, execute: Callable, logger, known: Iterable[type[Exception]] = ()) -> None:
    """run a job's body. a failure it expects becomes the run's status; anything
    else does too, and is raised again so the host marks its job as errored."""
    try:
        execute(run)
    except TargetBusy as e:
        # the run stays approved, or resumable; resume starts it again.
        logger.warning(str(e))
        defer(run, str(e))
    except RunFailed as e:
        logger.error(str(e))
        fail(run, str(e), e.output)
    except ActionError as e:
        # the run is not in a state this job can act on; leave it as it is.
        logger.error(" ".join(e.messages))
    except tuple(known) as e:
        logger.error(str(e))
        fail(run, str(e))
    except Exception as e:
        fail(run, f"{type(e).__name__}: {e}")
        raise


def start_apply(run) -> Plan:
    """take the run into applying: one apply per target at a time, from an
    approved run or a failed apply, and only with the plan that was approved.
    alembic resumes a failed apply from its journal, after its stale check.
    raises TargetBusy while another run applies to the target."""
    model = type(run)
    target = run.flow.target
    with transaction.atomic():
        current = locked(run)
        if current.status not in STARTABLE:
            raise ActionError(f"a {current.status} run is not applied")
        # runs starting on one target queue on its row, so two runs of
        # different flows cannot both find it free.
        locked(target)
        busy = (
            model.objects.filter(flow__target=target, status=RunStatus.APPLYING.value)
            .exclude(pk=run.pk)
            .select_for_update()
        )
        if busy.exists():
            raise TargetBusy(f"Another run is applying to {target}; try again later.")
        # checked before the move, so a plan that fails it never becomes resumable.
        plan = approved_plan(current.plan, current.approved_sha256)
        move(
            current,
            RunStatus.APPLYING,
            apply_started_at=current.apply_started_at or timezone.now(),
            error="",
        )
    run.refresh_from_db()
    return plan
