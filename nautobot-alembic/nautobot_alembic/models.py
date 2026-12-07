from alembic_runner import BUILTIN_KINDS, RunStatus
from alembic_runner.django import hosting
from alembic_runner.django.models import AbstractRun, clean_backend, clean_flow
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from nautobot.apps.choices import ChoiceSet
from nautobot.apps.constants import CHARFIELD_MAX_LENGTH
from nautobot.apps.models import (
    ApprovableModelMixin,
    BaseModel,
    ChangeLoggedModel,
    PrimaryModel,
    extras_features,
)
from nautobot.extras.choices import ApprovalWorkflowStateChoices

from .settings import kind_choices


class RunKindChoices(ChoiceSet):
    PLAN = "plan"
    DRIFT = "drift"
    CHOICES = ((PLAN, "Plan"), (DRIFT, "Drift report"))
    CSS_CLASSES = {PLAN: "primary", DRIFT: "secondary"}


class RunStatusChoices(ChoiceSet):
    CHOICES = tuple((s.value, s.value.replace("_", " ").capitalize()) for s in RunStatus)

    # bootstrap background colours, as nautobot's own status badges use them.
    CSS_CLASSES = {
        RunStatus.PENDING.value: "secondary",
        RunStatus.PLANNING.value: "info",
        RunStatus.NO_CHANGES.value: "success",
        RunStatus.DRIFTED.value: "warning",
        RunStatus.FAILED.value: "danger",
        RunStatus.AWAITING_APPROVAL.value: "warning",
        RunStatus.REJECTED.value: "secondary",
        RunStatus.SUPERSEDED.value: "secondary",
        RunStatus.EXPIRED.value: "secondary",
        RunStatus.APPROVED.value: "primary",
        RunStatus.APPLYING.value: "info",
        RunStatus.APPLIED.value: "success",
        RunStatus.STALE.value: "warning",
        RunStatus.APPLY_FAILED.value: "danger",
    }


@extras_features("custom_links", "custom_validators", "export_templates", "graphql", "webhooks")
class Backend(PrimaryModel):
    """a system alembic can plan against, or import from."""

    name = models.CharField(max_length=CHARFIELD_MAX_LENGTH, unique=True)
    kind = models.CharField(
        max_length=CHARFIELD_MAX_LENGTH,
        help_text="A built-in kind, or the name of an alembic plugin.",
    )
    config = models.JSONField(
        default=dict,
        blank=True,
        help_text="The non-secret part of an alembic backend config, without the backend key.",
    )
    secrets_group = models.ForeignKey(
        to="extras.SecretsGroup",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
        help_text="Holds the backend's token as an HTTP(S) access, token secret.",
    )
    description = models.CharField(max_length=CHARFIELD_MAX_LENGTH, blank=True)

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name

    @property
    def kind_label(self):
        return dict(kind_choices()).get(self.kind, self.kind)

    def clean(self):
        super().clean()
        clean_backend(self, kind_choices())
        if self.kind not in BUILTIN_KINDS and self.secrets_group_id:
            raise ValidationError(
                {"secrets_group": _("A plugin backend reads its credentials as its file says.")}
            )


@extras_features("custom_links", "custom_validators", "export_templates", "graphql", "webhooks")
class Flow(PrimaryModel):
    """a reusable run definition: an inventory in a git repository, planned
    against a target, optionally imported from a source and mapped on the way."""

    name = models.CharField(max_length=CHARFIELD_MAX_LENGTH, unique=True)
    git_repository = models.ForeignKey(
        to="extras.GitRepository", on_delete=models.PROTECT, related_name="+"
    )
    root = models.CharField(
        max_length=500,
        blank=True,
        help_text="Directory inside the repository whose files a run snapshots. Empty means all.",
    )
    inventory = models.CharField(
        max_length=500, help_text="Path of the inventory file, relative to the root."
    )
    source = models.ForeignKey(
        to=Backend,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="source_flows",
        help_text="Import the inventory from this backend. The inventory file then only "
        "selects the types to import.",
    )
    map_spec = models.CharField(
        max_length=500,
        blank=True,
        help_text="Map spec that reshapes the inventory for the target, relative to the root.",
    )
    target = models.ForeignKey(to=Backend, on_delete=models.PROTECT, related_name="flows")
    allow_delete = models.BooleanField(default=False)
    no_adopt = models.BooleanField(
        default=False, help_text="Do not bind existing backend objects to declared ones by key."
    )
    state_key = models.CharField(
        max_length=100,
        blank=True,
        help_text="Workspace for PostgreSQL state. Defaults to flow- followed by the flow's ID.",
    )
    description = models.CharField(max_length=CHARFIELD_MAX_LENGTH, blank=True)

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        clean_flow(self, _("Must be a relative path inside the repository."))

    def save(self, *args, **kwargs):
        edited = not self._state.adding
        with transaction.atomic():
            super().save(*args, **kwargs)
            if edited:
                hosting.supersede_runs(
                    Run, self, hosting.EDIT_SUPERSEDES, retire=Run.cancel_workflows
                )


@extras_features("graphql", "webhooks")
class Run(ApprovableModelMixin, ChangeLoggedModel, BaseModel, AbstractRun):
    """one plan of a flow, and at most one apply of it."""

    # the last job queued for the run, recorded with the move that queued it.
    job_result = models.ForeignKey(
        to="extras.JobResult",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
    )

    class Meta(AbstractRun.Meta):
        ordering = ("-created",)
        permissions = [("approve_run", "Approve or reject a run")]

    def __str__(self):
        return f"{self.flow} #{str(self.pk)[:8]}"

    def get_kind_class(self):
        return RunKindChoices.CSS_CLASSES.get(self.kind, "secondary")

    def get_status_class(self):
        return RunStatusChoices.CSS_CLASSES.get(self.status, "secondary")

    def get_absolute_url(self, api=False):
        if api:
            return reverse("plugins-api:nautobot_alembic-api:run-detail", args=[self.pk])
        return reverse("plugins:nautobot_alembic:run", args=[self.pk])

    def to_objectchange(self, action, *, object_data_exclude=None, **kwargs):
        # the change log keeps object_data until the Logs Cleanup job deletes it, so
        # the input stays out of it: input_retention_days decides how long that lives.
        exclude = [*(object_data_exclude or ()), "input"]
        return super().to_objectchange(action, object_data_exclude=exclude, **kwargs)

    # approval workflows (nautobot.extras.models.approvals). the run's own state
    # moves through `actions`, which also covers runs no workflow applies to.

    def on_workflow_initiated(self, approval_workflow):
        pass

    def cancel_workflows(self):
        self.associated_approval_workflows.filter(
            current_state=ApprovalWorkflowStateChoices.PENDING
        ).update(current_state=ApprovalWorkflowStateChoices.CANCELED)

    def on_workflow_approved(self, approval_workflow):
        from .actions import workflow_approved

        workflow_approved(self, approval_workflow)

    def on_workflow_denied(self, approval_workflow):
        from .actions import workflow_denied

        workflow_denied(self, approval_workflow)

    def on_workflow_canceled(self, approval_workflow):
        from .actions import workflow_denied

        workflow_denied(self, approval_workflow)
