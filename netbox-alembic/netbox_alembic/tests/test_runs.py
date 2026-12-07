import json
import tempfile
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from alembic_runner import (
    ApplyOutcome,
    ApplyReport,
    Completed,
    InventoryOutcome,
    Plan,
    PlanOutcome,
    Runner,
    StateStore,
    Workspace,
)
from alembic_runner import Backend as RunnerBackend
from alembic_runner import Flow as RunnerFlow
from alembic_runner.django import hosting
from core.events import JOB_COMPLETED
from core.models import DataFile, DataSource, Job, ObjectType
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import NON_FIELD_ERRORS, PermissionDenied, ValidationError
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from extras.choices import EventRuleActionChoices
from extras.models import EventRule, Webhook
from users.models import ObjectPermission, User

from netbox_alembic import AlembicConfig, actions, settings
from netbox_alembic.jobs import ApplyRunJob, PlanRunJob, ReconcileRunsJob
from netbox_alembic.models import Backend, Flow, Run, RunKindChoices, RunStatusChoices

# an alembic plugins directory, as an admin would install it. one plugin has the
# name the runner's old external kind had.
PLUGINS_DIR = tempfile.mkdtemp(prefix="netbox-alembic-plugins-")
for _name in ("store", "Lab", "external"):
    Path(PLUGINS_DIR, f"{_name}.yaml").write_text("backend: external\ncommand: /bin/true\n")

PLUGIN_SETTINGS = {
    "netbox_alembic": {
        **AlembicConfig.default_settings,
        "work_root": "/tmp/netbox-alembic-tests",
        "credentials": {
            "netbox": {"token": "TEST_NETBOX_TOKEN"},
            "other": {"token": "TEST_OTHER"},
            "lab": {"env": {"LAB_TOKEN": "TEST_OTHER"}},
        },
        "plugins_dir": PLUGINS_DIR,
    }
}

INVENTORY = "schema:\n  types: {}\n"
CREATE = {"op": "create", "uid": "u", "type_name": "t"}
PLAN = json.dumps({"schema": {"types": {}}, "ops": [CREATE]})
EMPTY_PLAN = json.dumps({"schema": {"types": {}}, "ops": []})
IMPORTED = '{"schema": {"types": {}}, "objects": [], "from": "import"}'
MAPPED = '{"schema": {"types": {}}, "objects": [], "from": "map"}'


def completed(argv=("alembic", "plan"), code=0, stdout="", stderr=""):
    return Completed(list(argv), code, stdout, stderr, 0.1)


class FakeRunner:
    """stands in for alembic_runner.Runner; tests set what each command returns."""

    def __init__(self, plan=PLAN, stale=False, apply_ok=True):
        self.plan_text, self.stale, self.apply_ok = plan, stale, apply_ok
        self.calls = []
        self.planned_from = None
        self.root = Path(tempfile.mkdtemp())

    def check_version(self):
        return "0.14.0"

    def workspace(self, flow):
        return Workspace(self.root, flow.id)

    def _written(self, flow, run, name, text):
        path = Workspace(self.root, flow.id).prepare(run) / name
        path.write_text(text)
        return path

    def import_(self, flow, run, schema_inventory):
        self.calls.append("import")
        path = self._written(flow, run, "imported.json", IMPORTED)
        return InventoryOutcome(completed(("alembic", "import")), inventory=path)

    def map(self, flow, run, inventory, spec):
        self.calls.append("map")
        self.mapped_from = Path(inventory).read_text()
        path = self._written(flow, run, "mapped.json", MAPPED)
        return InventoryOutcome(completed(("alembic", "map")), inventory=path)

    def plan(self, flow, run, inventory):
        self.calls.append("plan")
        self.planned_from = Path(inventory).read_text()
        return PlanOutcome(completed(), plan=Plan.from_bytes(self.plan_text.encode()))

    def apply(self, flow, run, plan, expected):
        self.calls.append("apply")
        if self.stale:
            c = completed(("alembic", "apply"), code=65, stderr="Error: the plan is stale")
            return ApplyOutcome(c, stale=True)
        if not self.apply_ok:
            c = completed(("alembic", "apply"), code=1, stderr="Error: boom")
            return ApplyOutcome(c, error="alembic apply exited 1")
        report = ApplyReport.from_bytes(b'{"applied": [{"uid": "u"}], "provision": {}}')
        return ApplyOutcome(completed(("alembic", "apply")), report=report)


def job_for(run):
    return SimpleNamespace(object_id=run.pk, log=lambda record: None)


def record_job(run, status, name="alembic plan"):
    """a job netbox recorded for `run`, in `status`."""
    return Job.objects.create(
        object_type=ObjectType.objects.get_for_model(Run),
        object_id=run.pk,
        name=name,
        status=status,
        job_id=uuid.uuid4(),
        queue_name=actions.QUEUE,
    )


@override_settings(PLUGINS_CONFIG=PLUGIN_SETTINGS)
class RunTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.requester = User.objects.create_user(username="requester")
        cls.approver = User.objects.create_user(username="approver")
        cls.bystander = User.objects.create_user(username="bystander")
        permission = ObjectPermission.objects.create(
            name="approve runs", actions=["view", "approve"]
        )
        permission.object_types.add(ContentType.objects.get_for_model(Run))
        permission.users.add(cls.requester, cls.approver)
        cls.source = DataSource.objects.create(
            name="inventory", type="local", source_url="file:///tmp/inventory"
        )
        files = {"inv/inventory.yaml": INVENTORY, "inv/map.yaml": "rules: []\n", "other.yaml": "x"}
        for path, content in files.items():
            DataFile.objects.create(
                source=cls.source,
                path=path,
                data=content.encode(),
                size=len(content),
                hash="0" * 64,
                last_updated=timezone.now(),
            )
        cls.target = Backend.objects.create(
            name="netbox", kind="netbox", config={"url": "http://netbox:8080"}, credential="netbox"
        )
        cls.flow = Flow.objects.create(
            name="sites",
            data_source=cls.source,
            root="inv",
            inventory="inventory.yaml",
            target=cls.target,
        )

    def setUp(self):
        patcher = mock.patch.dict("os.environ", {"TEST_NETBOX_TOKEN": "t", "TEST_OTHER": "o"})
        patcher.start()
        self.addCleanup(patcher.stop)
        sync = mock.patch.object(DataSource, "sync")
        sync.start()
        self.addCleanup(sync.stop)
        self.enqueued = []
        for job in (PlanRunJob, ApplyRunJob):
            p = mock.patch.object(
                job,
                "enqueue",
                lambda *a, _j=job, **k: self.enqueued.append((_j.__name__, k["instance"].pk)),
            )
            p.start()
            self.addCleanup(p.stop)

    def request(self, user=None):
        with self.captureOnCommitCallbacks(execute=True):
            return actions.request_run(self.flow, user or self.requester)

    def plan(self, runner=None, user=None):
        run = self.request(user)
        with mock.patch("netbox_alembic.jobs.runner", return_value=runner or FakeRunner()):
            PlanRunJob(job_for(run)).run()
        run.refresh_from_db()
        return run

    def approve(self, run, user=None):
        with self.captureOnCommitCallbacks(execute=True):
            return actions.approve(run, user or self.approver)

    def apply(self, run, runner):
        with mock.patch("netbox_alembic.jobs.runner", return_value=runner):
            ApplyRunJob(job_for(run)).run()
        run.refresh_from_db()
        return run


class PlanTests(RunTestCase):
    def test_plan_awaits_approval(self):
        run = self.plan()
        self.assertEqual(run.status, "awaiting_approval")
        self.assertEqual(run.summary["create"], 1)
        self.assertEqual(run.plan_sha256, Plan.from_bytes(PLAN.encode()).sha256)
        self.assertEqual(run.alembic_version, "0.14.0")
        self.assertIn(("PlanRunJob", run.pk), self.enqueued)

    def test_input_is_snapshotted_under_the_root(self):
        run = self.plan()
        # everything under the root, nothing outside it.
        self.assertEqual(run.input, {"inventory.yaml": INVENTORY, "map.yaml": "rules: []\n"})

    def test_empty_plan_is_no_changes(self):
        run = self.plan(FakeRunner(plan=EMPTY_PLAN))
        self.assertEqual(run.status, "no_changes")
        self.assertIsNotNone(run.finished_at)

    def test_missing_inventory_fails_the_run(self):
        Flow.objects.filter(pk=self.flow.pk).update(inventory="missing.yaml")
        self.flow.refresh_from_db()
        run = self.plan()
        self.assertEqual(run.status, "failed")
        self.assertIn("missing.yaml", run.error)

    def test_missing_credential_fails_the_run(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            run = self.plan()
        self.assertEqual(run.status, "failed")
        self.assertIn("TEST_NETBOX_TOKEN", run.error)

    def test_one_run_in_progress_per_flow(self):
        self.request()
        with self.assertRaises(ValidationError):
            self.request()

    def test_new_plan_supersedes_the_waiting_one(self):
        first = self.plan()
        second = self.plan()
        first.refresh_from_db()
        self.assertEqual(first.status, "superseded")
        self.assertEqual(second.status, "awaiting_approval")

    def test_editing_the_flow_drops_a_requested_plan(self):
        run = self.request()
        self.flow.comments = "edited"
        self.flow.save()
        runner = FakeRunner()
        with mock.patch("netbox_alembic.jobs.runner", return_value=runner):
            PlanRunJob(job_for(run)).run()
        run.refresh_from_db()
        self.assertEqual(run.status, "superseded")
        self.assertEqual(runner.calls, [])


class ApprovalTests(RunTestCase):
    def test_requester_cannot_approve(self):
        run = self.plan()
        with self.assertRaises(PermissionDenied):
            self.approve(run, self.requester)

    def test_approve_needs_the_permission(self):
        run = self.plan()
        with self.assertRaises(PermissionDenied):
            self.approve(run, self.bystander)
        with self.assertRaises(PermissionDenied):
            actions.reject(run, self.bystander)

    def test_distinct_approver_can_be_switched_off(self):
        settings = {"netbox_alembic": {**PLUGIN_SETTINGS["netbox_alembic"]}}
        settings["netbox_alembic"]["require_distinct_approver"] = False
        run = self.plan()
        with override_settings(PLUGINS_CONFIG=settings):
            run = self.approve(run, self.requester)
        self.assertEqual(run.status, "approved")

    def test_approve_records_the_hash_and_queues_apply(self):
        run = self.approve(self.plan())
        self.assertEqual(run.status, "approved")
        self.assertEqual(run.approved_sha256, run.plan_sha256)
        self.assertEqual(run.decided_by, self.approver)
        self.assertIn(("ApplyRunJob", run.pk), self.enqueued)

    def test_reject(self):
        run = actions.reject(self.plan(), self.approver)
        self.assertEqual(run.status, "rejected")
        self.assertEqual(run.decided_by, self.approver)
        self.assertIsNotNone(run.decided_at)
        self.assertIsNotNone(run.finished_at)

    def test_old_plans_expire(self):
        run = self.plan()
        Run.objects.filter(pk=run.pk).update(planned_at=timezone.now() - timedelta(days=30))
        with self.assertRaises(ValidationError):
            self.approve(run)
        run.refresh_from_db()
        self.assertEqual(run.status, "expired")

    def test_cannot_approve_twice(self):
        run = self.approve(self.plan())
        with self.assertRaises(ValidationError):
            self.approve(run)


class ApplyTests(RunTestCase):
    def test_apply(self):
        runner = FakeRunner()
        run = self.apply(self.approve(self.plan()), runner)
        self.assertEqual(run.status, "applied")
        self.assertEqual(runner.calls, ["apply"])
        self.assertEqual(run.apply_report["applied"], [{"uid": "u"}])

    def test_stale_plan_writes_nothing(self):
        runner = FakeRunner(stale=True)
        run = self.apply(self.approve(self.plan()), runner)
        self.assertEqual(run.status, "stale")
        self.assertEqual(runner.calls, ["apply"])

    def test_changed_plan_is_refused(self):
        run = self.approve(self.plan())
        Run.objects.filter(pk=run.pk).update(plan=EMPTY_PLAN)
        runner = FakeRunner()
        run = self.apply(run, runner)
        self.assertEqual(run.status, "failed")
        self.assertEqual(runner.calls, [])

    def test_unapproved_run_does_not_apply(self):
        run = self.plan()
        runner = FakeRunner()
        run = self.apply(run, runner)
        self.assertEqual(run.status, "awaiting_approval")
        self.assertEqual(runner.calls, [])

    def test_failed_apply_resumes(self):
        run = self.apply(self.approve(self.plan()), FakeRunner(apply_ok=False))
        self.assertEqual(run.status, "apply_failed")
        self.assertIn("boom", run.error)
        with self.captureOnCommitCallbacks(execute=True):
            actions.resume(run, self.approver)
        runner = FakeRunner()
        run = self.apply(run, runner)
        self.assertEqual(run.status, "applied")
        self.assertEqual(runner.calls, ["apply"])

    def test_editing_the_flow_takes_away_the_approval(self):
        run = self.approve(self.plan())
        self.flow.comments = "edited"
        self.flow.save()
        runner = FakeRunner()
        run = self.apply(run, runner)
        self.assertEqual(run.status, "superseded")
        self.assertEqual(runner.calls, [])

    def test_new_plan_takes_away_the_resume(self):
        failed = self.apply(self.approve(self.plan()), FakeRunner(apply_ok=False))
        self.plan()
        failed.refresh_from_db()
        self.assertEqual(failed.status, "superseded")

    def applying_elsewhere(self):
        """a run of another flow, applying to the same target."""
        flow = Flow.objects.create(
            name="other", data_source=self.source, inventory="inventory.yaml", target=self.target
        )
        return Run.objects.create(flow=flow, status="applying")

    def test_a_busy_target_keeps_the_approval(self):
        other = self.applying_elsewhere()
        runner = FakeRunner()
        run = self.apply(self.approve(self.plan()), runner)
        self.assertEqual(run.status, "approved")
        self.assertIn("Another run is applying", run.error)
        self.assertEqual(runner.calls, [])
        Run.objects.filter(pk=other.pk).update(status="applied")
        self.enqueued.clear()
        with self.captureOnCommitCallbacks(execute=True):
            actions.resume(run, self.approver)
        self.assertEqual(self.enqueued, [("ApplyRunJob", run.pk)])
        run = self.apply(run, runner)
        self.assertEqual(run.status, "applied")
        self.assertEqual(run.error, "")

    def test_a_busy_target_leaves_a_failed_apply_its_error(self):
        run = self.apply(self.approve(self.plan()), FakeRunner(apply_ok=False))
        error = run.error
        self.applying_elsewhere()
        with self.captureOnCommitCallbacks(execute=True):
            actions.resume(run, self.approver)
        runner = FakeRunner()
        run = self.apply(run, runner)
        self.assertEqual(run.status, "apply_failed")
        self.assertEqual(run.error, error)
        self.assertIn("boom", run.error)
        self.assertEqual(runner.calls, [])

    def test_the_target_is_locked_before_it_is_checked(self):
        run = self.approve(self.plan())
        with CaptureQueriesContext(connection) as queries:
            hosting.start_apply(run)
        sql = [q["sql"] for q in queries.captured_queries]
        locks = [i for i, q in enumerate(sql) if "_backend" in q and "FOR UPDATE" in q]
        checks = [i for i, q in enumerate(sql) if q.startswith("SELECT 1") and "'applying'" in q]
        self.assertTrue(locks and checks and locks[0] < checks[0], sql)


@override_settings(PLUGINS_CONFIG=PLUGIN_SETTINGS)
class SourceTests(RunTestCase):
    """a flow with a source imports its inventory; a map spec reshapes it."""

    def set_flow(self, **fields):
        Flow.objects.filter(pk=self.flow.pk).update(**fields)
        self.flow.refresh_from_db()

    def other_backend(self):
        return Backend.objects.create(
            name="nautobot",
            kind="nautobot",
            config={"url": "http://nautobot:8080"},
            credential="other",
        )

    def test_import_is_what_the_run_plans_from(self):
        self.set_flow(source=self.target, target=self.other_backend())
        runner = FakeRunner()
        run = self.plan(runner)
        self.assertEqual(run.status, "awaiting_approval", run.error)
        self.assertEqual(runner.calls, ["import", "plan"])
        self.assertEqual(run.input, {"inventory.json": IMPORTED})
        self.assertEqual(run.input_entry, "inventory.json")
        self.assertEqual(runner.planned_from, IMPORTED)

    def test_map_reshapes_the_import(self):
        self.set_flow(source=self.target, target=self.other_backend(), map_spec="map.yaml")
        runner = FakeRunner()
        run = self.plan(runner)
        self.assertEqual(runner.calls, ["import", "map", "plan"])
        self.assertEqual(runner.mapped_from, IMPORTED)
        self.assertEqual(run.input, {"inventory.json": MAPPED})

    def test_map_without_a_source_reshapes_the_inventory(self):
        self.set_flow(map_spec="map.yaml")
        runner = FakeRunner()
        self.plan(runner)
        self.assertEqual(runner.calls, ["map", "plan"])
        self.assertEqual(runner.mapped_from, INVENTORY)

    def test_missing_map_spec_fails_the_run(self):
        self.set_flow(map_spec="missing.yaml")
        run = self.plan(FakeRunner())
        self.assertEqual(run.status, "failed")
        self.assertIn("missing.yaml", run.error)


@override_settings(PLUGINS_CONFIG=PLUGIN_SETTINGS)
class BackendValidationTests(TestCase):
    def check(self, **fields):
        Backend(name="b", **fields).full_clean()

    def test_valid(self):
        self.check(kind="nautobot", config={"url": "https://n"}, credential="other")
        self.check(kind="store")
        self.check(kind="lab", credential="lab")

    def test_invalid(self):
        cases = [
            {"kind": "netbox", "config": {"url": "x", "token": "leak"}},
            {"kind": "store", "config": {"setup": {"a": 1}}},
            {"kind": "store", "config": {"command": "/bin/sh"}},
            {"kind": "nope"},
            {"kind": "external", "config": {"args": ["x"]}},
            {"kind": "netbox", "credential": "nope"},
            {"kind": "store", "credential": "other"},
        ]
        for fields in cases:
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                self.check(**fields)

    def test_each_check_names_its_field_and_says_why(self):
        cases = [
            ({"kind": "netbox", "config": ["url"]}, "config", "Config must be a mapping."),
            ({"kind": "nope"}, "kind", "No built-in kind or alembic plugin by that name."),
            (
                {"kind": "store", "config": {"setup": {"a": 1}}},
                "config",
                "A plugin backend takes no config: its plugin file is its config.",
            ),
            (
                {"kind": "netbox", "config": {"url": "x", "token": "leak"}},
                "config",
                "A netbox backend cannot set token; it takes instance, url.",
            ),
            (
                {"kind": "netbox", "credential": "nope"},
                "credential",
                "No credential by that name in settings.",
            ),
            (
                {"kind": "store", "credential": "other"},
                "credential",
                "A plugin backend's credential sets variables with env, not a token.",
            ),
            (
                {"kind": "store", "config": {"setup": {"a": 1}}, "credential": "nope"},
                "config",
                "A plugin backend takes no config: its plugin file is its config.",
            ),
        ]
        for fields, field, message in cases:
            with self.subTest(fields=fields):
                with self.assertRaises(ValidationError) as caught:
                    self.check(**fields)
                self.assertEqual(caught.exception.message_dict, {field: [message]})


@override_settings(PLUGINS_CONFIG=PLUGIN_SETTINGS)
class PluginKindTests(TestCase):
    def test_a_plugin_is_a_kind(self):
        kinds = [kind for kind, _ in settings.kind_choices()]
        self.assertEqual(
            kinds, ["netbox", "nautobot", "infrahub", "peeringdb", "external", "lab", "store"]
        )

    @mock.patch.dict("os.environ", {"TEST_OTHER": "secret"})
    def test_a_plugin_backend_runs_as_the_plugin(self):
        backend = settings.runner_backend(Backend(name="l", kind="lab", credential="lab"))
        self.assertTrue(backend.plugin)
        self.assertEqual(backend.kind, "lab")
        self.assertEqual(backend.env, {"LAB_TOKEN": "secret"})
        with self.assertRaises(settings.SettingsError):
            settings.runner_backend(Backend(name="s", kind="store", credential="other"))


@override_settings(PLUGINS_CONFIG=PLUGIN_SETTINGS)
class RunnerSettingsTests(TestCase):
    def test_the_runner_comes_from_the_settings(self):
        config = {
            **PLUGIN_SETTINGS["netbox_alembic"],
            "alembic_path": "/opt/alembic/bin/alembic",
            "state": {"backend": "postgres", "postgres_url": "postgres://state"},
            "run_timeout_seconds": 60,
            "rust_log": "debug",
            "plugins_dir": "/opt/alembic/plugins",
        }
        with override_settings(PLUGINS_CONFIG={"netbox_alembic": config}):
            runner = settings.runner()
        self.assertEqual(
            runner,
            Runner(
                workspace_root=config["work_root"],
                state=StateStore("postgres", "postgres://state"),
                alembic_path="/opt/alembic/bin/alembic",
                timeout=60,
                rust_log="debug",
                plugins_dir="/opt/alembic/plugins",
            ),
        )

    def test_a_flow_runs_with_its_options(self):
        target = Backend(name="t", kind="netbox", config={"url": "http://nb"})
        flow = Flow(pk=7, target=target, allow_delete=True, state_key="k")
        self.assertEqual(
            settings.runner_flow(flow),
            RunnerFlow(
                id="7",
                target=RunnerBackend("netbox", {"url": "http://nb"}),
                allow_delete=True,
                state_key="k",
            ),
        )


class FlowValidationTests(TestCase):
    def test_paths_stay_inside_the_source(self):
        source = DataSource.objects.create(name="s", type="local", source_url="file:///tmp")
        target = Backend.objects.create(name="t", kind="netbox", config={"url": "https://x"})
        for root, inventory in (("../x", "inv.yaml"), ("", "../inv.yaml"), ("", "")):
            flow = Flow(name="f", data_source=source, target=target, root=root, inventory=inventory)
            with self.subTest(root=root, inventory=inventory), self.assertRaises(ValidationError):
                flow.full_clean()

    def test_a_flow_that_may_delete_adopts(self):
        source = DataSource.objects.create(name="s", type="local", source_url="file:///tmp")
        target = Backend.objects.create(name="t", kind="netbox", config={"url": "https://x"})
        flow = Flow(
            name="f",
            data_source=source,
            target=target,
            inventory="inv.yaml",
            allow_delete=True,
            no_adopt=True,
        )
        with self.assertRaises(ValidationError) as caught:
            flow.full_clean()
        self.assertIn("no_adopt", caught.exception.message_dict)
        flow.no_adopt = False
        flow.full_clean()

    def test_each_check_names_its_field_and_says_why(self):
        source = DataSource.objects.create(name="s", type="local", source_url="file:///tmp")
        target = Backend.objects.create(name="t", kind="netbox", config={"url": "https://x"})
        owner = {"data_source": source}
        outside = "Must be a relative path inside the data source."
        cases = [
            ({"root": "../x"}, "root", outside),
            ({"inventory": "a/../inv.yaml"}, "inventory", outside),
            ({"map_spec": "../map.yaml"}, "map_spec", outside),
            ({"inventory": "/"}, "inventory", "Name the inventory file."),
            (
                {"allow_delete": True, "no_adopt": True},
                "no_adopt",
                "A flow that may delete has to adopt: alembic refuses both.",
            ),
        ]
        for fields, field, message in cases:
            flow = Flow(name="f", target=target, **{"inventory": "inv.yaml", **fields}, **owner)
            with self.subTest(fields=fields):
                with self.assertRaises(ValidationError) as caught:
                    flow.full_clean()
                self.assertEqual(caught.exception.message_dict, {field: [message]})

    def test_paths_lose_their_outer_slashes(self):
        source = DataSource.objects.create(name="s", type="local", source_url="file:///tmp")
        target = Backend.objects.create(name="t", kind="netbox", config={"url": "https://x"})
        owner = {"data_source": source}
        flow = Flow(
            name="f",
            target=target,
            root="/inv/",
            inventory="/inventory.yaml",
            map_spec="map.yaml/",
            **owner,
        )
        flow.full_clean()
        self.assertEqual(
            (flow.root, flow.inventory, flow.map_spec), ("inv", "inventory.yaml", "map.yaml")
        )


class RunModelTests(TestCase):
    def test_the_shared_flow_field_names_this_apps_flow(self):
        self.assertIs(Run._meta.get_field("flow").related_model, Flow)

    def test_the_shared_choices_show_what_the_choice_sets_show(self):
        for name, choices in (("kind", RunKindChoices), ("status", RunStatusChoices)):
            with self.subTest(name=name):
                self.assertEqual(
                    [(value, str(label)) for value, label in Run._meta.get_field(name).choices],
                    [(value, str(label)) for value, label in choices],
                )


class RunConstraintTests(RunTestCase):
    def test_a_flow_has_one_active_run(self):
        self.assertEqual(
            [c.name for c in Run._meta.constraints], ["netbox_alembic_run_one_active_per_flow"]
        )
        Run.objects.create(flow=self.flow)
        with self.assertRaises(ValidationError) as caught:
            Run(flow=self.flow).validate_constraints()
        self.assertEqual(
            caught.exception.message_dict,
            {NON_FIELD_ERRORS: ["This flow already has a run in progress."]},
        )


class ReconcileTests(RunTestCase):
    def test_a_run_whose_job_is_queued_or_running_stays(self):
        run = self.request()
        for status in ("pending", "scheduled", "running"):
            job = record_job(run, status)
            with self.subTest(job=status):
                self.assertFalse(actions.reconcile(run))
                self.assertEqual(run.status, "pending")
            job.delete()

    def test_a_run_whose_job_ended_fails_and_frees_its_flow(self):
        run = self.request()
        record_job(run, "completed")
        self.assertTrue(actions.reconcile(run))
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error, "Its job ended while the run was still pending.")
        self.assertIsNotNone(run.finished_at)
        self.assertEqual(self.request().status, "pending")

    def test_a_run_without_a_job_fails(self):
        run = self.request()
        self.assertTrue(actions.reconcile(run))
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error, "Its job is gone; the run was still pending.")

    def test_an_applying_run_whose_job_failed_can_be_resumed(self):
        run = self.approve(self.plan())
        job = record_job(run, "running", "alembic apply")
        hosting.start_apply(run)
        self.assertFalse(actions.reconcile(run))
        job.status = "errored"
        job.save()
        self.assertTrue(actions.reconcile(run))
        self.assertEqual(run.status, "apply_failed")
        self.assertEqual(run.error, "Its job failed while the run was still applying.")
        self.assertIsNone(run.finished_at)
        self.enqueued.clear()
        with self.captureOnCommitCallbacks(execute=True):
            actions.resume(run, self.approver)
        self.assertEqual(self.enqueued, [("ApplyRunJob", run.pk)])

    def test_a_plan_job_that_handed_the_run_on_does_not_end_it(self):
        run = self.plan()
        record_job(run, "completed")
        run = self.approve(run)
        record_job(run, "pending", "alembic apply")
        self.assertFalse(actions.reconcile(run))
        self.assertEqual(run.status, "approved")

    def test_an_approved_run_waiting_for_its_target_stays(self):
        run = self.approve(self.plan())
        record_job(run, "completed", "alembic apply")
        hosting.defer(run, "Another run is applying to netbox; try again later.")
        run.refresh_from_db()
        self.assertFalse(actions.reconcile(run))
        self.assertEqual(run.status, "approved")

    def test_a_settled_run_is_left_alone(self):
        run = self.plan()
        self.assertFalse(actions.reconcile(run))
        self.assertEqual(run.status, "awaiting_approval")

    def test_resume_refuses_a_run_whose_job_is_queued_or_running(self):
        run = self.approve(self.plan())
        hosting.start_apply(run)
        hosting.fail(run, "boom")
        for status in ("pending", "running"):
            job = record_job(run, status, "alembic apply")
            with self.subTest(job=status), self.assertRaises(ValidationError):
                actions.resume(run, self.approver)
            job.delete()

    def test_the_sweeper_ends_the_runs_whose_job_is_gone(self):
        stuck = self.request()
        other = Flow.objects.create(
            name="other",
            data_source=self.source,
            root="inv",
            inventory="inventory.yaml",
            target=self.target,
        )
        with self.captureOnCommitCallbacks(execute=True):
            queued = actions.request_run(other, self.requester)
        record_job(queued, "pending")
        ReconcileRunsJob(SimpleNamespace(log=lambda record: None)).run()
        stuck.refresh_from_db()
        queued.refresh_from_db()
        self.assertEqual(stuck.status, "failed")
        self.assertEqual(queued.status, "pending")

    def test_the_sweeper_logs_each_run_it_ends(self):
        stuck = self.request()
        job = ReconcileRunsJob(SimpleNamespace(log=lambda record: None))
        with self.assertLogs(job.logger, "INFO") as logs:
            job.run()
        stuck.refresh_from_db()
        self.assertEqual(
            [(r.levelname, r.getMessage()) for r in logs.records],
            [("WARNING", f"run {stuck.pk}: {stuck.error}")],
        )


class FlakyQueue:
    """an rq queue that refuses the first `refusals` jobs handed to it and takes
    the rest."""

    def __init__(self, refusals=1):
        self.refusals, self.taken = refusals, []

    def enqueue(self, func, **kwargs):
        if self.refusals:
            self.refusals -= 1
            raise ConnectionError("redis is down")
        self.taken.append(kwargs["job"])


REFUSED = "Its job could not be queued: ConnectionError: redis is down"


@override_settings(PLUGINS_CONFIG=PLUGIN_SETTINGS)
class HandOffTests(TransactionTestCase):
    """the hand-off to rq happens on commit, so these commit for real. they go
    through netbox's own enqueue, which records the job before the hand-off, and
    replace only the rq queue."""

    def setUp(self):
        self.user = User.objects.create_user(username="requester")
        source = DataSource.objects.create(name="s", type="local", source_url="file:///tmp")
        target = Backend.objects.create(name="t", kind="netbox", config={"url": "http://x"})
        self.flow = Flow.objects.create(
            name="f", data_source=source, inventory="inventory.yaml", target=target
        )

    def test_a_job_rq_refused_fails_its_run(self):
        with (
            mock.patch("django_rq.get_queue", return_value=FlakyQueue()),
            self.assertRaises(ValidationError) as caught,
        ):
            actions.request_run(self.flow, self.user)
        run = Run.objects.get(flow=self.flow)
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error, REFUSED)
        self.assertEqual(caught.exception.messages, [REFUSED])
        job = run.jobs.get()
        self.assertEqual((job.status, job.error), ("errored", REFUSED))

    def test_a_resume_rq_refused_leaves_the_run_resumable(self):
        approver = User.objects.create_user(username="approver", is_superuser=True)
        run = Run.objects.create(flow=self.flow, kind="plan", status="apply_failed")
        queue = FlakyQueue()
        with mock.patch("django_rq.get_queue", return_value=queue):
            with self.assertRaises(ValidationError) as caught:
                actions.resume(run, approver)
            self.assertEqual(caught.exception.messages, [REFUSED])
            run.refresh_from_db()
            self.assertEqual(run.status, "apply_failed")
            job = run.jobs.get()
            self.assertEqual((job.status, job.error), ("errored", REFUSED))
            actions.resume(run, approver)
        jobs = list(run.jobs.order_by("pk"))
        self.assertEqual([j.status for j in jobs], ["errored", "pending"])
        self.assertEqual(queue.taken, [jobs[1]])
        self.assertEqual(Run.objects.get(pk=run.pk).status, "apply_failed")

    @contextmanager
    def redis_down_once(self):
        """redis refuses the first job, for the app's queue and for webhooks.
        netbox 4.6's `extras.events` queues webhooks with its own `get_queue`;
        4.7.1's has none."""
        queue = FlakyQueue()
        with (
            mock.patch("django_rq.get_queue", return_value=queue),
            mock.patch("extras.events.get_queue", return_value=queue, create=True),
        ):
            yield queue

    def add_job_end_rule(self):
        """an enabled event rule on runs' jobs completing, as an admin could add."""
        webhook = Webhook.objects.create(name="w", payload_url="http://hooks.invalid/")
        rule = EventRule.objects.create(
            name="r",
            event_types=[JOB_COMPLETED],
            enabled=True,
            action_type=EventRuleActionChoices.WEBHOOK,
            action_object_type=ContentType.objects.get_for_model(Webhook),
            action_object_id=webhook.pk,
        )
        rule.object_types.set([ObjectType.objects.get_for_model(Run)])

    def test_a_job_end_rule_leaves_a_refused_plan_failed(self):
        self.add_job_end_rule()
        with self.redis_down_once() as queue:
            with self.assertRaises(ValidationError) as caught:
                actions.request_run(self.flow, self.user)
            self.assertEqual(caught.exception.messages, [REFUSED])
            run = Run.objects.get(flow=self.flow)
            self.assertEqual((run.status, run.error), ("failed", REFUSED))
            self.assertEqual(run.jobs.get().status, "errored")
            second = actions.request_run(self.flow, self.user)
        self.assertEqual(queue.taken, [second.jobs.get()])

    def test_a_job_end_rule_leaves_a_refused_resume_resumable(self):
        self.add_job_end_rule()
        approver = User.objects.create_user(username="approver", is_superuser=True)
        run = Run.objects.create(flow=self.flow, kind="plan", status="apply_failed")
        with self.redis_down_once() as queue:
            with self.assertRaises(ValidationError) as caught:
                actions.resume(run, approver)
            self.assertEqual(caught.exception.messages, [REFUSED])
            job = run.jobs.get()
            self.assertEqual((job.status, job.error), ("errored", REFUSED))
            actions.resume(run, approver)
        jobs = list(run.jobs.order_by("pk"))
        self.assertEqual([j.status for j in jobs], ["errored", "pending"])
        self.assertEqual(queue.taken, [jobs[1]])

    def test_a_job_that_cannot_be_ended_leaves_its_run_failed(self):
        with (
            mock.patch("django_rq.get_queue", return_value=FlakyQueue()),
            mock.patch.object(actions, "end_job", side_effect=RuntimeError("no")),
            self.assertLogs("alembic_runner.django.hosting", "ERROR"),
            self.assertRaises(ValidationError) as caught,
        ):
            actions.request_run(self.flow, self.user)
        self.assertEqual(caught.exception.messages, [REFUSED])
        run = Run.objects.get(flow=self.flow)
        self.assertEqual((run.status, run.error), ("failed", REFUSED))

    def test_a_refused_action_queues_nothing_and_leaves_no_run(self):
        with (
            mock.patch.object(PlanRunJob, "enqueue", side_effect=RuntimeError("no")),
            self.assertRaises(RuntimeError),
        ):
            actions.request_run(self.flow, self.user)
        self.assertFalse(Run.objects.exists())


RETAINED = {"netbox_alembic": {**PLUGIN_SETTINGS["netbox_alembic"], "input_retention_days": 90}}


class InputRetentionTests(RunTestCase):
    def finished(self, status, days_ago):
        run = Run.objects.create(
            flow=self.flow,
            kind="plan",
            status=status,
            input={"inventory.yaml": INVENTORY},
            input_entry="inventory.yaml",
            input_sha256="a" * 64,
        )
        changed = timezone.now() - timedelta(days=days_ago)
        Run.objects.filter(pk=run.pk).update(last_updated=changed)
        return run

    def sweep(self):
        ReconcileRunsJob(SimpleNamespace(log=lambda record: None)).run()

    def test_the_sweeper_drops_the_input_of_a_run_over_for_longer_than_the_retention(self):
        old, recent = self.finished("applied", 91), self.finished("rejected", 89)
        resumable = self.finished("apply_failed", 91)
        with override_settings(PLUGINS_CONFIG=RETAINED):
            self.sweep()
        for run in (old, recent, resumable):
            run.refresh_from_db()
        self.assertEqual(old.input, {})
        self.assertEqual((old.input_entry, old.input_sha256), ("inventory.yaml", "a" * 64))
        self.assertTrue(old.input_dropped)
        self.assertEqual(recent.input, {"inventory.yaml": INVENTORY})
        self.assertEqual(resumable.input, {"inventory.yaml": INVENTORY})
        self.assertFalse(resumable.input_dropped)

    def test_the_sweeper_logs_how_many_inputs_it_dropped(self):
        self.finished("applied", 91)
        self.finished("rejected", 91)
        job = ReconcileRunsJob(SimpleNamespace(log=lambda record: None))
        with (
            override_settings(PLUGINS_CONFIG=RETAINED),
            self.assertLogs(job.logger, "INFO") as logs,
        ):
            job.run()
        self.assertEqual(
            [(r.levelname, r.getMessage()) for r in logs.records],
            [("INFO", "dropped the input of 2 runs past their retention")],
        )

    def test_the_sweeper_keeps_every_input_when_the_retention_is_unset(self):
        old = self.finished("applied", 9999)
        self.sweep()
        old.refresh_from_db()
        self.assertEqual(old.input, {"inventory.yaml": INVENTORY})
