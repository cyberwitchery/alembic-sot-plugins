from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils.translation import gettext_lazy as _

from ..backend import BUILTIN_KINDS, CONFIG_KEYS
from ..status import ACTIVE, RunStatus

# what both hosts show for a run's kind and status, and the tone of each. each
# host's choice sets map the tones to its own colours.
KIND_CHOICES = (("plan", _("Plan")), ("drift", _("Drift report")))
STATUS_CHOICES = tuple((s.value, s.value.replace("_", " ").capitalize()) for s in RunStatus)
KIND_TONES = {"plan": "highlight", "drift": "neutral"}
STATUS_TONES = {
    RunStatus.PENDING.value: "neutral",
    RunStatus.PLANNING.value: "running",
    RunStatus.NO_CHANGES.value: "success",
    RunStatus.DRIFTED.value: "changed",
    RunStatus.FAILED.value: "failure",
    RunStatus.AWAITING_APPROVAL.value: "waiting",
    RunStatus.REJECTED.value: "neutral",
    RunStatus.SUPERSEDED.value: "neutral",
    RunStatus.EXPIRED.value: "neutral",
    RunStatus.APPROVED.value: "highlight",
    RunStatus.APPLYING.value: "running",
    RunStatus.APPLIED.value: "success",
    RunStatus.STALE.value: "changed",
    RunStatus.APPLY_FAILED.value: "failure",
    RunStatus.OUTCOME_UNKNOWN.value: "failure",
}


class AbstractBackend(models.Model):
    """the backend fields both hosts' backend models share."""

    config = models.JSONField(
        verbose_name=_("config"),
        default=dict,
        blank=True,
        help_text=_("The non-secret part of an alembic backend config, without the backend key."),
    )

    class Meta:
        abstract = True


class AbstractFlow(models.Model):
    """the flow fields both hosts' flow models share. `source` and `target` name
    the `Backend` model of the concrete model's app."""

    inventory = models.CharField(
        verbose_name=_("inventory"),
        max_length=500,
        help_text=_("Path of the inventory file, relative to the root."),
    )
    source = models.ForeignKey(
        to="Backend",
        on_delete=models.PROTECT,
        related_name="source_flows",
        null=True,
        blank=True,
        verbose_name=_("source"),
        help_text=_(
            "Import the inventory from this backend. The inventory file then only selects "
            "the types to import."
        ),
    )
    map_spec = models.CharField(
        verbose_name=_("map spec"),
        max_length=500,
        blank=True,
        help_text=_("Map spec that reshapes the inventory for the target, relative to the root."),
    )
    target = models.ForeignKey(
        to="Backend",
        on_delete=models.PROTECT,
        related_name="flows",
        verbose_name=_("target"),
    )
    allow_delete = models.BooleanField(verbose_name=_("allow delete"), default=False)
    no_adopt = models.BooleanField(
        verbose_name=_("no adopt"),
        default=False,
        help_text=_("Do not bind existing backend objects to declared ones by key."),
    )
    state_key = models.CharField(
        verbose_name=_("state key"),
        max_length=100,
        blank=True,
        help_text=_("Workspace for PostgreSQL state. Defaults to flow- followed by the flow's ID."),
    )

    class Meta:
        abstract = True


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
        constraints = [
            models.UniqueConstraint(
                fields=["flow"],
                condition=Q(status__in=sorted(s.value for s in ACTIVE)),
                name="%(app_label)s_run_one_active_per_flow",
                violation_error_message=_("This flow already has a run in progress."),
            ),
        ]

    @property
    def input_dropped(self):
        """the input snapshot went after the retention period; `input_entry` and
        `input_sha256` still name it."""
        return bool(self.input_sha256) and not self.input


def clean_backend(backend, kinds):
    """the checks both hosts make of a backend's kind and config, in this order.
    `kinds` is the host's `kind_choices()`. a host checks its credential after."""
    if not isinstance(backend.config, dict):
        raise ValidationError({"config": _("Config must be a mapping.")})
    if backend.kind not in dict(kinds):
        raise ValidationError({"kind": _("No built-in kind or alembic plugin by that name.")})
    # a plugin's file is its whole config, its environment included.
    if backend.kind not in BUILTIN_KINDS and backend.config:
        raise ValidationError(
            {"config": _("A plugin backend takes no config: its plugin file is its config.")}
        )
    allowed = CONFIG_KEYS.get(backend.kind, frozenset())
    unknown = set(backend.config) - allowed
    if unknown:
        raise ValidationError(
            {
                "config": _("A {kind} backend cannot set {keys}; it takes {allowed}.").format(
                    kind=backend.kind,
                    keys=", ".join(sorted(unknown)),
                    allowed=", ".join(sorted(allowed)),
                )
            }
        )


def clean_flow(flow, outside):
    """the checks both hosts make of a flow, in this order. the paths lose their
    outer slashes; `outside` is the host's error for one that leaves its files."""
    for field in ("root", "inventory", "map_spec"):
        value = getattr(flow, field).strip("/")
        if ".." in value.split("/"):
            raise ValidationError({field: outside})
        setattr(flow, field, value)
    if not flow.inventory:
        raise ValidationError({"inventory": _("Name the inventory file.")})
    if flow.allow_delete and flow.no_adopt:
        raise ValidationError(
            {"no_adopt": _("A flow that may delete has to adopt: alembic refuses both.")}
        )
