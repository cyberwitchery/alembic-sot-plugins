import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from alembic_runner import Backend as RunnerBackend
from alembic_runner import Flow as RunnerFlow
from alembic_runner import Runner, StateStore
from alembic_runner.django import hosting
from alembic_runner.django.testing import EMPTY_PLAN, IMPORTED, INVENTORY, FakeRunner
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import NON_FIELD_ERRORS, PermissionDenied, ValidationError
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from nautobot.extras.models import GitRepository, Job, JobResult, SecretsGroup
from nautobot.users.models import ObjectPermission

from nautobot_alembic import actions, jobs, settings
from nautobot_alembic.models import Backend, Flow, Run, RunKindChoices, RunStatusChoices

User = get_user_model()
# the real enqueue, before a test patches it.
ENQUEUE = actions.enqueue
REFUSED = "Its job could not be queued: ConnectionError: redis is down"

SETTINGS = {"nautobot_alembic": {"work_root": tempfile.mkdtemp()}}


class FakeWorkflow:
    """the parts of an approval workflow the app's hooks read."""

    def __init__(self, responses):
        self.responses = responses


@override_settings(PLUGINS_CONFIG=SETTINGS)
class RunTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.requester = User.objects.create_user(username="requester")
        cls.approver = User.objects.create_user(username="approver")
        cls.bystander = User.objects.create_user(username="bystander")
        permission = ObjectPermission.objects.create(name="runs", actions=["view", "approve"])
        permission.object_types.add(ContentType.objects.get_for_model(Run))
        permission.users.add(cls.requester, cls.approver)
        cls.repository = GitRepository.objects.create(
            name="inventory", slug="inventory", remote_url="file:///tmp/none", branch="main"
        )
        cls.target = Backend.objects.create(
            name="nautobot", kind="nautobot", config={"url": "http://nautobot:8080"}
        )
        cls.flow = Flow.objects.create(
            name="sites",
            git_repository=cls.repository,
            inventory="inventory.yaml",
            target=cls.target,
        )

    def setUp(self):
        self.enqueued = []
        patcher = mock.patch.object(
            actions, "enqueue", lambda name, run, user: self.enqueued.append((name, run.pk))
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        files = mock.patch.object(
            jobs, "flow_files", lambda flow, logger: {"inventory.yaml": INVENTORY}
        )
        files.start()
        self.addCleanup(files.stop)

    def job(self, cls):
        job = cls()
        job.logger = mock.Mock()
        return job

    def plan(self, runner=None, user=None):
        with self.captureOnCommitCallbacks(execute=True):
            run = actions.request_run(self.flow, user or self.requester)
        with mock.patch.object(jobs, "runner", return_value=runner or FakeRunner()):
            self.job(jobs.PlanRun).run(str(run.pk))
        run.refresh_from_db()
        return run

    def approve(self, run, user=None):
        with self.captureOnCommitCallbacks(execute=True):
            return actions.approve(run, user or self.approver)

    def apply(self, run, runner):
        with mock.patch.object(jobs, "runner", return_value=runner):
            self.job(jobs.ApplyRun).run(str(run.pk))
        run.refresh_from_db()
        return run

    def approvals(self, *users):
        return [SimpleNamespace(user=u, user_id=u.pk) for u in users]


class PlanTests(RunTestCase):
    def test_plan_awaits_approval(self):
        run = self.plan()
        self.assertEqual(run.status, "awaiting_approval", run.error)
        self.assertEqual(run.summary["create"], 1)
        self.assertEqual(run.input, {"inventory.yaml": INVENTORY})
        self.assertEqual(run.alembic_version, "0.14.0")
        self.assertIn(("PlanRun", run.pk), self.enqueued)

    def test_empty_plan_is_no_changes(self):
        self.assertEqual(self.plan(FakeRunner(plan=EMPTY_PLAN)).status, "no_changes")

    def test_one_run_in_progress_per_flow(self):
        with self.captureOnCommitCallbacks(execute=True):
            actions.request_run(self.flow, self.requester)
        with self.assertRaises(ValidationError):
            actions.request_run(self.flow, self.requester)

    def test_new_plan_supersedes_the_waiting_one(self):
        first = self.plan()
        self.plan()
        first.refresh_from_db()
        self.assertEqual(first.status, "superseded")

    def test_import_is_what_the_run_plans_from(self):
        Flow.objects.filter(pk=self.flow.pk).update(source=self.target)
        self.flow.refresh_from_db()
        runner = FakeRunner()
        run = self.plan(runner)
        self.assertEqual(runner.calls, ["import", "plan"])
        self.assertEqual(run.input, {"inventory.json": IMPORTED})


class FallbackApprovalTests(RunTestCase):
    """no approval workflow applies, so the app's own approve action decides."""

    def test_requester_cannot_approve(self):
        with self.assertRaises(PermissionDenied):
            self.approve(self.plan(), self.requester)

    def test_approve_needs_the_permission(self):
        with self.assertRaises(PermissionDenied):
            self.approve(self.plan(), self.bystander)

    def test_approve_and_apply(self):
        run = self.approve(self.plan())
        self.assertEqual(run.status, "approved")
        self.assertIn(("ApplyRun", run.pk), self.enqueued)
        runner = FakeRunner()
        run = self.apply(run, runner)
        self.assertEqual(run.status, "applied", run.error)
        self.assertEqual(runner.calls, ["apply"])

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

    def test_editing_the_flow_takes_away_the_approval(self):
        run = self.approve(self.plan())
        self.flow.description = "edited"
        self.flow.validated_save()
        runner = FakeRunner()
        run = self.apply(run, runner)
        self.assertEqual(run.status, "superseded")
        self.assertEqual(runner.calls, [])

    def test_failed_apply_resumes(self):
        run = self.apply(self.approve(self.plan()), FakeRunner(apply_ok=False))
        self.assertEqual(run.status, "apply_failed")
        with self.captureOnCommitCallbacks(execute=True):
            actions.resume(run, self.approver)
        runner = FakeRunner()
        self.assertEqual(self.apply(run, runner).status, "applied")
        self.assertEqual(runner.calls, ["apply"])

    def test_an_apply_that_must_not_run_again_cannot_be_resumed(self):
        run = self.apply(self.approve(self.plan()), FakeRunner(outcome_unknown=True))
        self.assertEqual(run.status, "outcome_unknown")
        self.assertTrue(run.error.startswith("alembic apply exited 76: "), run.error)
        self.assertIn("look for them there", run.error)
        self.assertIn("look for them there", run.output)
        self.assertIsNotNone(run.finished_at)
        self.enqueued.clear()
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(hosting.ActionError) as refused:
                actions.resume(run, self.approver)
        self.assertIn("could create objects twice", refused.exception.messages[0])
        self.assertEqual(self.enqueued, [])
        # an apply job that is there all the same starts nothing.
        runner = FakeRunner()
        self.assertEqual(self.apply(run, runner).status, "outcome_unknown")
        self.assertEqual(runner.calls, [])
        # a newer plan leaves the run as it is.
        self.assertEqual(self.plan().status, "awaiting_approval")
        run.refresh_from_db()
        self.assertEqual(run.status, "outcome_unknown")

    def applying_elsewhere(self):
        """a run of another flow, applying to the same target."""
        flow = Flow.objects.create(
            name="other",
            git_repository=self.repository,
            inventory="inventory.yaml",
            target=self.target,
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
        self.assertEqual(self.enqueued, [("ApplyRun", run.pk)])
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


class WorkflowTests(RunTestCase):
    """a matching approval workflow decides; the app's hooks move the run."""

    def workflow(self, *users):
        return mock.patch.object(actions, "_approvers", return_value=self.approvals(*users))

    def test_approval_moves_the_run_and_queues_apply(self):
        run = self.plan()
        with self.workflow(self.approver), self.captureOnCommitCallbacks(execute=True):
            run.on_workflow_approved(None)
        run.refresh_from_db()
        self.assertEqual(run.status, "approved")
        self.assertEqual(run.decided_by, self.approver)
        self.assertEqual(run.approved_sha256, run.plan_sha256)
        self.assertIn(("ApplyRun", run.pk), self.enqueued)

    def test_the_requester_alone_does_not_count(self):
        run = self.plan()
        with self.workflow(self.requester):
            run.on_workflow_approved(None)
        run.refresh_from_db()
        self.assertEqual(run.status, "rejected")
        self.assertIn("requester", run.error)

    def test_denied_and_canceled_reject(self):
        for hook in ("on_workflow_denied", "on_workflow_canceled"):
            run = self.plan()
            with self.workflow(self.approver):
                getattr(run, hook)(None)
            run.refresh_from_db()
            self.assertEqual(run.status, "rejected", hook)

    def test_the_app_approve_defers_to_a_workflow(self):
        run = self.plan()
        with mock.patch.object(actions, "workflow_for", return_value=object()):
            with self.assertRaises(ValidationError) as raised:
                self.approve(run)
        self.assertEqual(
            raised.exception.messages, ["This run is approved through its approval workflow."]
        )
        run.refresh_from_db()
        self.assertEqual(run.status, "awaiting_approval")
        self.assertIsNone(run.decided_by)

    def test_pending_workflows_are_canceled_by_a_new_plan(self):
        run = self.plan()
        with mock.patch.object(Run, "cancel_workflows") as cancel:
            self.plan()
        cancel.assert_called_once()
        self.assertEqual(cancel.call_args.args[0].pk, run.pk)

    def test_pending_workflows_are_canceled_by_a_flow_edit(self):
        run = self.plan()
        self.flow.description = "edited"
        with mock.patch.object(Run, "cancel_workflows") as cancel:
            self.flow.validated_save()
        cancel.assert_called_once()
        self.assertEqual(cancel.call_args.args[0].pk, run.pk)


# an alembic plugins directory, as an admin would install it. one plugin has the
# name the runner's old external kind had.
PLUGINS_DIR = tempfile.mkdtemp(prefix="nautobot-alembic-plugins-")
for _name in ("store", "Lab", "external"):
    Path(PLUGINS_DIR, f"{_name}.yaml").write_text("backend: external\ncommand: /bin/true\n")
PLUGINS = {"nautobot_alembic": {"plugins_dir": PLUGINS_DIR}}


@override_settings(PLUGINS_CONFIG=PLUGINS)
class BackendValidationTests(TestCase):
    def check(self, **fields):
        Backend(name="b", **fields).full_clean()

    def test_valid(self):
        self.check(kind="nautobot", config={"url": "https://n"})
        self.check(kind="store")

    def test_invalid(self):
        group = SecretsGroup.objects.create(name="g")
        for fields in (
            {"kind": "netbox", "config": {"url": "x", "token": "leak"}},
            {"kind": "store", "config": {"setup": {"a": 1}}},
            {"kind": "store", "secrets_group": group},
            {"kind": "nope"},
            {"kind": "external", "config": {"args": ["x"]}},
            {"kind": "external", "secrets_group": group},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                self.check(**fields)

    def test_each_check_names_its_field_and_says_why(self):
        group = SecretsGroup.objects.create(name="g")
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
                {"kind": "store", "secrets_group": group},
                "secrets_group",
                "A plugin backend reads its credentials as its file says.",
            ),
            (
                {"kind": "store", "config": {"setup": {"a": 1}}, "secrets_group": group},
                "config",
                "A plugin backend takes no config: its plugin file is its config.",
            ),
        ]
        for fields, field, message in cases:
            with self.subTest(fields=fields):
                with self.assertRaises(ValidationError) as caught:
                    self.check(**fields)
                self.assertEqual(caught.exception.message_dict, {field: [message]})


class FlowValidationTests(TestCase):
    def test_a_flow_that_may_delete_adopts(self):
        repository = GitRepository.objects.create(
            name="r", slug="r", remote_url="file:///tmp/none", branch="main"
        )
        target = Backend.objects.create(name="t", kind="nautobot", config={"url": "http://x"})
        flow = Flow(
            name="f",
            git_repository=repository,
            inventory="inv.yaml",
            target=target,
            allow_delete=True,
            no_adopt=True,
        )
        with self.assertRaises(ValidationError) as caught:
            flow.full_clean()
        self.assertIn("no_adopt", caught.exception.message_dict)
        flow.no_adopt = False
        flow.full_clean()

    def test_each_check_names_its_field_and_says_why(self):
        repository = GitRepository.objects.create(
            name="r", slug="r", remote_url="file:///tmp/none", branch="main"
        )
        target = Backend.objects.create(name="t", kind="nautobot", config={"url": "http://x"})
        owner = {"git_repository": repository}
        outside = "Must be a relative path inside the repository."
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
        repository = GitRepository.objects.create(
            name="r", slug="r", remote_url="file:///tmp/none", branch="main"
        )
        target = Backend.objects.create(name="t", kind="nautobot", config={"url": "http://x"})
        owner = {"git_repository": repository}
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


@override_settings(PLUGINS_CONFIG=PLUGINS)
class PluginKindTests(TestCase):
    def test_a_plugin_is_a_kind(self):
        kinds = [kind for kind, _ in settings.kind_choices()]
        self.assertEqual(
            kinds, ["netbox", "nautobot", "infrahub", "peeringdb", "external", "lab", "store"]
        )

    def test_a_plugin_backend_runs_as_the_plugin(self):
        backend = settings.runner_backend(Backend(name="l", kind="lab"))
        self.assertTrue(backend.plugin)
        self.assertEqual(backend.kind, "lab")


@override_settings(PLUGINS_CONFIG=SETTINGS)
class RunnerSettingsTests(TestCase):
    def test_the_runner_comes_from_the_settings(self):
        config = {
            **SETTINGS["nautobot_alembic"],
            "alembic_path": "/opt/alembic/bin/alembic",
            "state": {"backend": "postgres", "postgres_url": "postgres://state"},
            "run_timeout_seconds": 60,
            "rust_log": "debug",
            "plugins_dir": "/opt/alembic/plugins",
        }
        with override_settings(PLUGINS_CONFIG={"nautobot_alembic": config}):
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


def record_job(run, status):
    """the job result nautobot keeps for `run`'s last job, in `status`."""
    result = JobResult.objects.create(name="Alembic plan", status=status)
    Run.objects.filter(pk=run.pk).update(job_result=result)
    run.refresh_from_db()
    return result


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

    def test_each_kind_and_status_keeps_its_colour(self):
        def colours(name, colour):
            return {
                value: colour(Run(**{name: value}))
                for value, label in Run._meta.get_field(name).choices
            }

        self.assertEqual(
            colours("kind", Run.get_kind_class), {"plan": "primary", "drift": "secondary"}
        )
        self.assertEqual(
            colours("status", Run.get_status_class),
            {
                "pending": "secondary",
                "planning": "info",
                "no_changes": "success",
                "drifted": "warning",
                "failed": "danger",
                "awaiting_approval": "warning",
                "rejected": "secondary",
                "superseded": "secondary",
                "expired": "secondary",
                "approved": "primary",
                "applying": "info",
                "applied": "success",
                "stale": "warning",
                "apply_failed": "danger",
                "outcome_unknown": "danger",
            },
        )


class RunConstraintTests(RunTestCase):
    def test_a_flow_has_one_active_run(self):
        self.assertEqual(
            [c.name for c in Run._meta.constraints], ["nautobot_alembic_run_one_active_per_flow"]
        )
        Run.objects.create(flow=self.flow)
        with self.assertRaises(ValidationError) as caught:
            Run(flow=self.flow).validate_constraints()
        self.assertEqual(
            caught.exception.message_dict,
            {NON_FIELD_ERRORS: ["This flow already has a run in progress."]},
        )


class ReconcileTests(RunTestCase):
    def request(self):
        with self.captureOnCommitCallbacks(execute=True):
            return actions.request_run(self.flow, self.requester)

    def test_a_run_whose_job_is_queued_or_running_stays(self):
        run = self.request()
        for status in ("PENDING", "RECEIVED", "RETRY", "STARTED"):
            record_job(run, status)
            with self.subTest(job=status):
                self.assertFalse(actions.reconcile(run))
                self.assertEqual(run.status, "pending")

    def test_a_run_whose_job_ended_fails_and_frees_its_flow(self):
        run = self.request()
        record_job(run, "SUCCESS")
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

    def test_a_run_whose_job_result_was_deleted_fails(self):
        run = self.request()
        record_job(run, "STARTED").delete()
        run.refresh_from_db()
        self.assertTrue(actions.reconcile(run))
        self.assertEqual(run.status, "failed")

    def test_an_applying_run_whose_job_failed_can_be_resumed(self):
        run = self.approve(self.plan())
        result = record_job(run, "STARTED")
        hosting.start_apply(run)
        self.assertFalse(actions.reconcile(run))
        JobResult.objects.filter(pk=result.pk).update(status="FAILURE")
        self.assertTrue(actions.reconcile(run))
        self.assertEqual(run.status, "apply_failed")
        self.assertEqual(run.error, "Its job failed while the run was still applying.")
        self.assertIsNone(run.finished_at)
        self.enqueued.clear()
        with self.captureOnCommitCallbacks(execute=True):
            actions.resume(run, self.approver)
        self.assertEqual(self.enqueued, [("ApplyRun", run.pk)])

    def test_a_plan_job_that_handed_the_run_on_does_not_end_it(self):
        run = self.plan()
        record_job(run, "SUCCESS")
        run = self.approve(run)
        record_job(run, "PENDING")
        self.assertFalse(actions.reconcile(run))
        self.assertEqual(run.status, "approved")

    def test_an_approved_run_waiting_for_its_target_stays(self):
        run = self.approve(self.plan())
        record_job(run, "SUCCESS")
        hosting.defer(run, "Another run is applying to nautobot; try again later.")
        run.refresh_from_db()
        self.assertFalse(actions.reconcile(run))
        self.assertEqual(run.status, "approved")

    def test_resume_refuses_a_run_whose_job_is_queued_or_running(self):
        run = self.approve(self.plan())
        hosting.start_apply(run)
        hosting.fail(run, "boom")
        for status in ("PENDING", "STARTED"):
            record_job(run, status)
            with self.subTest(job=status), self.assertRaises(ValidationError):
                actions.resume(run, self.approver)

    def test_the_sweeper_ends_the_runs_whose_job_is_gone(self):
        stuck = self.request()
        other = Flow.objects.create(
            name="other",
            git_repository=self.repository,
            inventory="inventory.yaml",
            target=self.target,
        )
        with self.captureOnCommitCallbacks(execute=True):
            queued = actions.request_run(other, self.requester)
        record_job(queued, "PENDING")
        self.job(jobs.ReconcileRuns).run()
        stuck.refresh_from_db()
        queued.refresh_from_db()
        self.assertEqual(stuck.status, "failed")
        self.assertEqual(queued.status, "pending")

    def test_the_sweeper_logs_each_run_it_ends(self):
        stuck = self.request()
        job = self.job(jobs.ReconcileRuns)
        job.run()
        stuck.refresh_from_db()
        job.logger.warning.assert_called_once_with(f"run {stuck.pk}: {stuck.error}")
        job.logger.info.assert_not_called()

    def test_enqueue_records_the_job_result_on_the_run(self):
        run = self.request()
        result = JobResult.objects.create(name="Alembic plan")
        with (
            mock.patch.object(Job.objects, "get", return_value=mock.sentinel.job),
            mock.patch.object(JobResult, "enqueue_job", return_value=result) as enqueue_job,
        ):
            ENQUEUE("PlanRun", run, self.requester)
        enqueue_job.assert_called_once_with(
            mock.sentinel.job, self.requester, job_kwargs={"run_id": str(run.pk)}
        )
        run.refresh_from_db()
        self.assertEqual(run.job_result, result)

    def test_a_job_that_is_not_installed_refuses_the_run(self):
        with (
            mock.patch.object(actions, "enqueue", ENQUEUE),
            mock.patch.object(Job.objects, "get", side_effect=Job.DoesNotExist),
            self.assertRaises(ValidationError) as caught,
        ):
            actions.request_run(self.flow, self.requester)
        self.assertIn("PlanRun job is not installed", caught.exception.messages[0])
        self.assertFalse(Run.objects.filter(flow=self.flow).exists())


@override_settings(PLUGINS_CONFIG=SETTINGS)
class HandOffTests(TransactionTestCase):
    """the hand-off to celery happens on commit, so these commit for real."""

    def setUp(self):
        self.user = User.objects.create_user(username="requester")
        repository = GitRepository.objects.create(
            name="inventory", slug="inventory", remote_url="file:///tmp/none", branch="main"
        )
        target = Backend.objects.create(
            name="nautobot", kind="nautobot", config={"url": "http://nautobot:8080"}
        )
        self.flow = Flow.objects.create(
            name="sites", git_repository=repository, inventory="inventory.yaml", target=target
        )

    def flaky_celery(self):
        """celery refuses the first job handed to it and takes the next. only
        `run_job` is replaced; nautobot's own enqueue saves the job result."""
        run_job = mock.MagicMock()
        run_job.apply_async.side_effect = [ConnectionError("redis is down"), None]
        return mock.patch("nautobot.extras.jobs.run_job", run_job)

    def test_a_job_celery_refused_fails_its_run(self):
        with self.flaky_celery(), self.assertRaises(ValidationError) as caught:
            actions.request_run(self.flow, self.user)
        run = Run.objects.get(flow=self.flow)
        self.assertEqual(run.status, "failed")
        self.assertEqual(run.error, REFUSED)
        self.assertEqual(caught.exception.messages, [REFUSED])
        self.assertEqual(run.job_result.status, "FAILURE")
        self.assertEqual(run.job_result.traceback, REFUSED)

    def test_a_job_that_cannot_be_ended_leaves_its_run_failed(self):
        with (
            self.flaky_celery(),
            mock.patch.object(actions, "end_job", side_effect=RuntimeError("no")),
            self.assertLogs("alembic_runner.django.hosting", "ERROR"),
            self.assertRaises(ValidationError) as caught,
        ):
            actions.request_run(self.flow, self.user)
        self.assertEqual(caught.exception.messages, [REFUSED])
        run = Run.objects.get(flow=self.flow)
        self.assertEqual((run.status, run.error), ("failed", REFUSED))

    def test_a_resume_celery_refused_leaves_the_run_resumable(self):
        approver = User.objects.create_user(username="approver", is_superuser=True)
        run = Run.objects.create(flow=self.flow, kind="plan", status="apply_failed")
        with self.flaky_celery() as run_job:
            with self.assertRaises(ValidationError) as caught:
                actions.resume(run, approver)
            self.assertEqual(caught.exception.messages, [REFUSED])
            run.refresh_from_db()
            self.assertEqual(run.status, "apply_failed")
            refused = run.job_result
            self.assertEqual((refused.status, refused.traceback), ("FAILURE", REFUSED))
            actions.resume(run, approver)
        run.refresh_from_db()
        self.assertEqual(run.status, "apply_failed")
        self.assertNotEqual(run.job_result, refused)
        self.assertEqual(run.job_result.status, "PENDING")
        self.assertEqual(run_job.apply_async.call_count, 2)


RETAINED = {"nautobot_alembic": {**SETTINGS["nautobot_alembic"], "input_retention_days": 90}}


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

    def test_the_sweeper_drops_the_input_of_a_run_over_for_longer_than_the_retention(self):
        old, recent = self.finished("applied", 91), self.finished("rejected", 89)
        resumable = self.finished("apply_failed", 91)
        with override_settings(PLUGINS_CONFIG=RETAINED):
            self.job(jobs.ReconcileRuns).run()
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
        job = self.job(jobs.ReconcileRuns)
        with override_settings(PLUGINS_CONFIG=RETAINED):
            job.run()
        job.logger.info.assert_called_once_with("dropped the input of 2 runs past their retention")

    def test_the_sweeper_keeps_every_input_when_the_retention_is_unset(self):
        old = self.finished("applied", 9999)
        self.job(jobs.ReconcileRuns).run()
        old.refresh_from_db()
        self.assertEqual(old.input, {"inventory.yaml": INVENTORY})
