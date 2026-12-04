"""run bookkeeping the host apps share: moves, locks, approval checks, the job
wrapper, the jobs' bodies and what the hosts' settings resolve to. a host's run
model is an `AbstractRun` (see `models`), with the `last_updated` its host's
change-logged base brings."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .. import BUILTIN_KINDS, Backend, Flow, Runner, StateStore, plugin_names
from ..pipeline import Outcome, RunFailed, apply_run, approved_plan, plan_run
from ..plan import Plan
from ..status import (
    STARTABLE,
    TERMINAL,
    WORKED_ON,
    JobState,
    RunStatus,
    TransitionError,
    check_transition,
    drops_input,
    failure_status,
    reconcile,
)

logger = logging.getLogger(__name__)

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


def check_resumable(run, user, job: JobState | str) -> None:
    """refuse a resume `user` may not make, of a run no apply starts from, or of
    one whose last job (`job`) is still queued or running."""
    if not user.has_perm(_approve_perm(run), run):
        raise PermissionDenied("You may not resume this run.")
    if run.status not in STARTABLE:
        raise ActionError("Only an approved run or a failed apply can be started.")
    if JobState(job) in (JobState.QUEUED, JobState.RUNNING):
        raise ActionError(f"This run's job is still {JobState(job).value}.")


@contextmanager
def queueing(end_job: Callable[[Any, str], None]):
    """a transaction that queues runs' jobs. the host records a job inside it, so
    a run and the job that moves it on commit together, and hands the job to its
    queue once it commits. yields a function to call with each run whose job was
    queued: a hand-off that raises fails those runs with the error, as a failed
    job would, and raises the error as an ActionError. after each failure has
    committed, it ends the job that run recorded with `end_job(run, error)`, so no
    resume or reconcile waits on a job that will never run. an error there is
    logged and leaves the run's failure as it is.

    the hand-off is seen only when this is the outermost transaction. inside
    another one it happens when that one commits, and its caller gets the error."""
    queued: list = []
    committed: list = []
    try:
        with transaction.atomic():
            # registered before any job, so it runs before the hosts' own hand-offs.
            transaction.on_commit(lambda: committed.append(True))
            yield queued.append
    except Exception as e:
        if not (committed and queued):
            raise
        message = f"Its job could not be queued: {type(e).__name__}: {e}"
        for run in queued:
            fail(run, message)
            try:
                with transaction.atomic():
                    end_job(locked(run), message)
            except Exception:
                logger.exception("could not end the job of run %s", run.pk)
        raise ActionError(message) from e


def reconcile_run(run, job_state: Callable[[Any], JobState | str]) -> bool:
    """move a run whose job ended or is gone, while it waited on that job, to the
    status a failed job leaves it in. `job_state` reads the run's last job from
    its host, under the run's lock. returns whether the run moved."""
    if run.status not in WORKED_ON:
        return False
    with transaction.atomic():
        current = locked(run)
        decision = reconcile(current.status, current.error, job_state(current))
        if decision is None:
            return False
        new, message = decision
        fields: dict[str, Any] = {"error": message}
        if new is RunStatus.FAILED:
            fields["finished_at"] = timezone.now()
        move(current, new, **fields)
    run.refresh_from_db()
    return True


def drop_inputs(model, retention_days: int | None) -> list:
    """empty the input snapshot of each run `drops_input` lets go. `input_entry`
    and `input_sha256` stay, so the run still names what its plan was made from.
    returns the runs' primary keys."""
    if not retention_days:
        return []
    now = timezone.now()
    over = sorted(s.value for s in TERMINAL)
    runs = model.objects.filter(status__in=over).exclude(input={}).only("status", "last_updated")
    pks = [run.pk for run in runs if drops_input(run.status, run.last_updated, now, retention_days)]
    if pks:
        model.objects.filter(pk__in=pks, status__in=over).update(input={})
    return pks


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


def execute_plan(
    run,
    make_runner: Callable[[], Runner],
    make_flow: Callable[[Any], Flow],
    files: Callable[[], dict[str, bytes]],
    source: str,
    logger,
) -> None:
    """a plan job's body. once the run is planning it calls the host's
    `make_runner()`, stores the alembic version on the run, and plans (or reports
    drift) from `files()`, the flow's files as `source` holds them, with
    `make_flow(run.flow)`."""
    transition(run, RunStatus.PLANNING)
    r = make_runner()
    version = r.check_version()
    type(run).objects.filter(pk=run.pk).update(alembic_version=version)
    outcome = plan_run(
        r,
        make_flow(run.flow),
        str(run.pk),
        files(),
        run.flow.inventory,
        run.flow.map_spec,
        source,
        run.kind == "drift",
        logger,
    )
    settle(run, outcome, planned_at=timezone.now())


def execute_apply(
    run, make_runner: Callable[[], Runner], make_flow: Callable[[Any], Flow], logger
) -> None:
    """an apply job's body: start the apply, then apply the approved plan with the
    host's `make_runner()` and `make_flow(run.flow)`."""
    plan = start_apply(run)
    r = make_runner()
    r.check_version()
    outcome = apply_run(
        r,
        make_flow(run.flow),
        str(run.pk),
        plan,
        run.approved_sha256,
        run.output,
        logger,
    )
    settle(run, outcome)


def sweep(model, reconcile: Callable[[Any], bool], drop_inputs: Callable[[], list], logger) -> None:
    """the reconcile job's body: pass each run of `model` that waits on a job to the
    host's `reconcile(run)`, logging the ones it ends, then drop the inputs past
    their retention with its `drop_inputs()`."""
    for run in model.objects.filter(status__in=sorted(s.value for s in WORKED_ON)):
        if reconcile(run):
            logger.warning(f"run {run.pk}: {run.error}")
    dropped = drop_inputs()
    if dropped:
        logger.info(f"dropped the input of {len(dropped)} runs past their retention")


# settings


def runner(setting: Callable[[str], Any]) -> Runner:
    """the runner the host's settings describe, each read with `setting(name)`."""
    return Runner(
        workspace_root=setting("work_root"),
        state=StateStore.from_settings(setting("state")),
        alembic_path=setting("alembic_path"),
        timeout=setting("run_timeout_seconds"),
        rust_log=setting("rust_log"),
        plugins_dir=setting("plugins_dir"),
    )


def kind_choices(setting: Callable[[str], Any]) -> list[tuple[str, str]]:
    """(kind, label) for every kind a backend can have: the built-in ones, then
    the alembic plugins in the `plugins_dir` setting."""
    plugins = [(name, name) for name in plugin_names(setting("plugins_dir"))]
    return [*BUILTIN_KINDS.items(), *(p for p in plugins if p[0] not in BUILTIN_KINDS)]


def runner_flow(flow, runner_backend: Callable[[Any], Backend]) -> Flow:
    """the alembic view of a stored flow, its backends resolved with the host's
    `runner_backend(backend)`."""
    return Flow(
        id=str(flow.pk),
        target=runner_backend(flow.target),
        source=runner_backend(flow.source) if flow.source_id else None,
        allow_delete=flow.allow_delete,
        no_adopt=flow.no_adopt,
        state_key=flow.state_key or None,
    )
