from alembic_runner.django.api import viewset_mixins
from nautobot.apps.api import NautobotModelViewSet, ReadOnlyModelViewSet
from nautobot.core.api.authentication import TokenPermissions

from .. import actions, filters
from ..models import Backend, Flow, Run
from . import serializers

FlowActions, RunActions = viewset_mixins(TokenPermissions, actions, serializers.RunSerializer)


class BackendViewSet(NautobotModelViewSet):
    queryset = Backend.objects.select_related("secrets_group")
    serializer_class = serializers.BackendSerializer
    filterset_class = filters.BackendFilterSet


class FlowViewSet(FlowActions, NautobotModelViewSet):
    queryset = Flow.objects.select_related("git_repository", "source", "target")
    serializer_class = serializers.FlowSerializer
    filterset_class = filters.FlowFilterSet


class RunViewSet(RunActions, ReadOnlyModelViewSet):
    queryset = Run.objects.select_related("flow", "requested_by", "decided_by")
    serializer_class = serializers.RunSerializer
    filterset_class = filters.RunFilterSet
