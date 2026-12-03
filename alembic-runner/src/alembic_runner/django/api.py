"""the rest api glue both hosts share: starting a run of a flow, and a run's
detail, decisions and plan file. it needs django rest framework, which both
hosts bring."""

from __future__ import annotations

from types import ModuleType

from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

# the kinds of run the api starts; a request that names none starts a plan.
KINDS = ("plan", "drift")


def _act(fn, *args):
    """`fn(*args)` and None, or None and the 409 that says why the run's state
    does not allow it. a refusal raises the api's 403."""
    try:
        return fn(*args), None
    except DjangoPermissionDenied as e:
        raise PermissionDenied(str(e)) from e
    except ValidationError as e:
        return None, Response({"detail": " ".join(e.messages)}, status=status.HTTP_409_CONFLICT)


def viewset_mixins(
    token_permissions: type, actions: ModuleType, run_serializer: type
) -> tuple[type, type]:
    """the flow and the run viewset mixins, for a host whose api checks tokens
    with `token_permissions`, whose `actions` module starts and decides runs and
    whose `run_serializer` shows a run. each goes before the host's viewset base,
    whose queryset names the host's `Flow` or `Run`."""

    class ActionPermissions(token_permissions):
        """a run action needs to see its object and a token that may write. whether
        the user may start, approve or resume is the action's own check: the host's
        default would demand `add` on the flow or run for any POST."""

        perms_map = {**token_permissions.perms_map, "POST": ["%(app_label)s.view_%(model_name)s"]}

    def visible(view, request, pk):
        # the viewset restricts its queryset by the method (POST reads as "add");
        # an action only needs its object to be visible.
        model = view.queryset.model
        return get_object_or_404(model.objects.restrict(request.user, "view"), pk=pk)

    class FlowActions:
        @action(detail=True, methods=["post"], permission_classes=[ActionPermissions])
        def plan(self, request, pk):
            """start a plan (or, with `{"kind": "drift"}`, a drift report) for this flow."""
            if not request.user.has_perm(f"{self.queryset.model._meta.app_label}.add_run"):
                raise PermissionDenied("You may not start runs.")
            flow = visible(self, request, pk)
            kind = request.data.get("kind", KINDS[0])
            if kind not in KINDS:
                return Response({"detail": "Unknown run kind."}, status=status.HTTP_400_BAD_REQUEST)
            run, refused = _act(actions.request_run, flow, request.user, kind)
            if refused:
                return refused
            data = run_serializer(run, context={"request": request}).data
            return Response(data, status=status.HTTP_202_ACCEPTED)

    class RunActions:
        def retrieve(self, request, *args, **kwargs):
            run = self.get_object()
            actions.reconcile(run)
            return Response(self.get_serializer(run).data)

        def _decide(self, request, pk, fn, code=status.HTTP_200_OK):
            result, refused = _act(fn, visible(self, request, pk), request.user)
            if refused:
                return refused
            data = run_serializer(result, context={"request": request}).data
            return Response(data, status=code)

        @action(detail=True, methods=["post"], permission_classes=[ActionPermissions])
        def approve(self, request, pk):
            return self._decide(request, pk, actions.approve, status.HTTP_202_ACCEPTED)

        @action(detail=True, methods=["post"], permission_classes=[ActionPermissions])
        def reject(self, request, pk):
            return self._decide(request, pk, actions.reject)

        @action(detail=True, methods=["post"], permission_classes=[ActionPermissions])
        def resume(self, request, pk):
            return self._decide(request, pk, actions.resume, status.HTTP_202_ACCEPTED)

        @action(detail=True, methods=["get"], url_path="plan")
        def plan_file(self, request, pk):
            """the plan exactly as alembic wrote it."""
            run = get_object_or_404(self.get_queryset(), pk=pk)
            return HttpResponse(run.plan, content_type="application/json")

    return FlowActions, RunActions
