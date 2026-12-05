from alembic_runner.django.api import viewset_mixins
from netbox.api.authentication import TokenPermissions
from netbox.api.viewsets import NetBoxModelViewSet, NetBoxReadOnlyModelViewSet

from .. import actions, filtersets
from ..models import Backend, Flow, Run
from . import serializers

FlowActions, RunActions = viewset_mixins(TokenPermissions, actions, serializers.RunSerializer)


class BackendViewSet(NetBoxModelViewSet):
    queryset = Backend.objects.all()
    serializer_class = serializers.BackendSerializer
    filterset_class = filtersets.BackendFilterSet


class FlowViewSet(FlowActions, NetBoxModelViewSet):
    queryset = Flow.objects.select_related("data_source", "source", "target")
    serializer_class = serializers.FlowSerializer
    filterset_class = filtersets.FlowFilterSet


class RunViewSet(RunActions, NetBoxReadOnlyModelViewSet):
    queryset = Run.objects.select_related("flow", "requested_by", "decided_by")
    serializer_class = serializers.RunSerializer
    filterset_class = filtersets.RunFilterSet
