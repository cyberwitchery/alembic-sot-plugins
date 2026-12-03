from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from ..status import RunStatus

# what both hosts show for a run's kind and status. each host's choice sets add
# its own colours.
KIND_CHOICES = (("plan", _("Plan")), ("drift", _("Drift report")))
STATUS_CHOICES = tuple((s.value, s.value.replace("_", " ").capitalize()) for s in RunStatus)


class AbstractRun(models.Model):
    """one plan of a flow, and at most one apply of it: the fields both hosts'
    run models share. `flow` names the `Flow` model of the concrete model's app,
    and the host's change-logged base brings `last_updated`."""

    flow = models.ForeignKey(
        to="Flow", on_delete=models.PROTECT, related_name="runs", verbose_name=_("flow")
    )
    kind = models.CharField(
        verbose_name=_("kind"), max_length=10, choices=KIND_CHOICES, default="plan"
    )
    status = models.CharField(
        verbose_name=_("status"),
        max_length=30,
        choices=STATUS_CHOICES,
        default=RunStatus.PENDING.value,
    )
    # the first user field: nautobot's approval workflow names it as the requester.
    requested_by = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("requested by"),
    )
    decided_by = models.ForeignKey(
        to=settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name=_("decided by"),
    )
    decided_at = models.DateTimeField(verbose_name=_("decided at"), null=True, blank=True)
    planned_at = models.DateTimeField(verbose_name=_("planned at"), null=True, blank=True)
    apply_started_at = models.DateTimeField(
        verbose_name=_("apply started at"), null=True, blank=True
    )
    finished_at = models.DateTimeField(verbose_name=_("finished at"), null=True, blank=True)

    input = models.JSONField(verbose_name=_("input"), default=dict, blank=True, editable=False)
    # the file in `input` the plan was made from: the flow's inventory, or the
    # inventory an import or a map produced from it.
    input_entry = models.CharField(
        verbose_name=_("input entry"), max_length=500, blank=True, editable=False
    )
    input_sha256 = models.CharField(verbose_name=_("input SHA-256"), max_length=64, blank=True)
    # the plan is kept as the bytes alembic wrote: the approval covers their hash,
    # and a json column would not give the same bytes back.
    plan = models.TextField(verbose_name=_("plan"), blank=True, editable=False)
    plan_sha256 = models.CharField(verbose_name=_("plan SHA-256"), max_length=64, blank=True)
    approved_sha256 = models.CharField(
        verbose_name=_("approved SHA-256"), max_length=64, blank=True
    )
    summary = models.JSONField(verbose_name=_("summary"), default=dict, blank=True)
    drift_report = models.JSONField(verbose_name=_("drift report"), null=True, blank=True)
    apply_report = models.JSONField(verbose_name=_("apply report"), null=True, blank=True)
    alembic_version = models.CharField(verbose_name=_("alembic version"), max_length=30, blank=True)
    error = models.TextField(verbose_name=_("error"), blank=True)
    output = models.TextField(verbose_name=_("output"), blank=True, editable=False)

    class Meta:
        abstract = True

    @property
    def input_dropped(self):
        """the input snapshot went after the retention period; `input_entry` and
        `input_sha256` still name it."""
        return bool(self.input_sha256) and not self.input
