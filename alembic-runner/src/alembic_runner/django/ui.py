"""the ui view glue both hosts share: a page's action buttons, the checks before
a page starts a run, and a run's plan download."""

from __future__ import annotations

from types import ModuleType

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse
from django.shortcuts import redirect
from django.utils.translation import gettext_lazy as _

from .api import KINDS


def perform(request, obj, fn, *args, success: str):
    """`fn(*args)` for a button on `obj`'s page. on success, `success` as a
    message and on to what `fn` returned; on a refusal or a state that does not
    allow it, why as an error and back to `obj`."""
    try:
        result = fn(*args)
    except PermissionDenied as e:
        messages.error(request, str(e))
        return redirect(obj.get_absolute_url())
    except ValidationError as e:
        messages.error(request, " ".join(e.messages))
        return redirect(obj.get_absolute_url())
    messages.success(request, success)
    return redirect(result.get_absolute_url())


def start_run(actions: ModuleType, flow, user, data):
    """start the run of `flow` a page's form `data` asks for (a plan unless it
    names a kind) with the host's `actions`. refuses a `user` who may not start
    runs and a kind the page does not start."""
    if not user.has_perm(f"{flow._meta.app_label}.add_run"):
        raise PermissionDenied(_("You may not start runs."))
    kind = data.get("kind", KINDS[0])
    if kind not in KINDS:
        raise ValidationError(_("Unknown run kind."))
    return actions.request_run(flow, user, kind)


def plan_download(run) -> HttpResponse:
    """`run`'s plan exactly as alembic wrote it, as a `plan.json` attachment."""
    response = HttpResponse(run.plan, content_type="application/json")
    response["Content-Disposition"] = f'attachment; filename="run-{run.pk}-plan.json"'
    return response
