"""what both hosts' run pages show beside the run's own fields."""

from __future__ import annotations

from ..review import (
    BUSY,
    PLAN_AGAIN,
    consequences,
    deferred,
    drift_rows,
    group_ops,
    input_names,
    schema_changes,
)
from ..status import RunStatus

# a run that ended in one of these shows what alembic printed.
SHOWS_OUTPUT = (
    RunStatus.FAILED.value,
    RunStatus.STALE.value,
    RunStatus.APPLY_FAILED.value,
    RunStatus.OUTCOME_UNKNOWN.value,
)


def run_context(run, user, refusal: str | None, decided_elsewhere: bool = False) -> dict:
    """the review context of `run`'s page for `user`: whether it is busy, its
    output, its ops and drift rows, what applying does to the schema and beyond
    that, and what `user` may do with it. `refusal` is why `user` may not decide the
    run (the host's `actions.refusal`); a run the host decides elsewhere (nautobot's
    approval workflow) is not decided on its page."""
    label = run._meta.app_label
    decidable = run.status == RunStatus.AWAITING_APPROVAL.value and not decided_elsewhere
    held = deferred(run.status, run.error)
    names = input_names((run.input or {}).get(run.input_entry or run.flow.inventory))
    # not from `summary`: it holds `{}` for an older run without a preview as well.
    schema = schema_changes(run.plan, run.drift_report)
    # nothing follows from a run that found nothing to do. a drift run ends in the same
    # status when only the schema differs, and converging that can have consequences.
    applies = run.status != RunStatus.NO_CHANGES.value or bool(schema)
    return {
        "busy": run.status in BUSY and not held,
        "show_output": run.status in SHOWS_OUTPUT,
        "op_groups": group_ops(run.plan, names),
        "drift_rows": drift_rows(run.drift_report, names),
        "schema_changes": schema,
        "consequences": consequences(run.plan, run.drift_report, names) if applies else [],
        "can_decide": decidable and refusal is None,
        "decide_reason": refusal if decidable else None,
        "can_plan_again": run.status in PLAN_AGAIN and user.has_perm(f"{label}.add_run"),
        "can_resume": (run.status == RunStatus.APPLY_FAILED.value or held)
        and user.has_perm(f"{label}.approve_run", run),
    }
