"""the ui and the rest api: who may do what, and what each page shows."""

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from alembic_runner import Plan, RunStatus
from alembic_runner.django.testing import UNANSWERED
from alembic_runner.pipeline import SCHEMA_UNLISTED, TARGET_CHANGED
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.contrib.messages import get_messages
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from nautobot.extras.models import GitRepository, ObjectChange
from nautobot.users.models import ObjectPermission
from rest_framework.test import APIClient

from nautobot_alembic import actions
from nautobot_alembic.models import Backend, Flow, Run

User = get_user_model()
PLAN = json.dumps(
    {
        "schema": {"types": {}},
        "ops": [{"op": "create", "uid": "u", "type_name": "t"}],
        "schema_preview": {},
    }
)


def grant(name, models, verbs, *users):
    permission = ObjectPermission.objects.create(name=name, actions=verbs)
    permission.object_types.add(*(ContentType.objects.get_for_model(m) for m in models))
    permission.users.add(*users)


@override_settings(PLUGINS_CONFIG={"nautobot_alembic": {}})
class ViewTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.requester = User.objects.create_user(username="requester")
        cls.approver = User.objects.create_user(username="approver")
        cls.viewer = User.objects.create_user(username="viewer")
        grant("view", (Backend, Flow, Run), ["view"], cls.requester, cls.approver, cls.viewer)
        grant("start", (Run,), ["add"], cls.requester)
        grant("approve", (Run,), ["approve"], cls.requester, cls.approver)
        repository = GitRepository.objects.create(
            name="r", slug="r", remote_url="file:///tmp/none", branch="main"
        )
        cls.target = Backend.objects.create(name="t", kind="nautobot", config={"url": "http://x"})
        cls.flow = Flow.objects.create(
            name="f", git_repository=repository, inventory="inventory.yaml", target=cls.target
        )

    def setUp(self):
        self.enqueued = []
        patcher = mock.patch.object(
            actions, "enqueue", lambda name, run, user: self.enqueued.append(name)
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def waiting_run(self, flow=None):
        return Run.objects.create(
            flow=flow or self.flow,
            status=RunStatus.AWAITING_APPROVAL.value,
            requested_by=self.requester,
            plan=PLAN,
            plan_sha256=Plan.from_bytes(PLAN.encode()).sha256,
            planned_at=timezone.now(),
            summary={"create": 1, "update": 0, "delete": 0, "schema_preview": {}},
        )

    def client_for(self, user):
        client = Client()
        client.force_login(user)
        return client

    def api_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client


class PageTests(ViewTestCase):
    def test_run_page_renders_in_every_status(self):
        client = self.client_for(self.viewer)
        for status in RunStatus:
            flow = Flow.objects.create(
                name=f"f-{status.value}",
                git_repository=self.flow.git_repository,
                inventory="inventory.yaml",
                target=self.target,
            )
            run = self.waiting_run(flow)
            Run.objects.filter(pk=run.pk).update(status=status.value)
            with self.subTest(status=status.value):
                self.assertEqual(client.get(run.get_absolute_url()).status_code, 200)

    def test_list_pages_offer_only_buttons_with_views(self):
        for name in ("backend_list", "flow_list", "run_list"):
            with self.subTest(page=name):
                response = self.client_for(self.viewer).get(
                    reverse(f"plugins:nautobot_alembic:{name}")
                )
                self.assertEqual(response.status_code, 200)
                errors = [str(m) for m in get_messages(response.wsgi_request)]
                self.assertEqual(errors, [])

    def test_backend_form_offers_plugins_as_kinds(self):
        plugins = tempfile.mkdtemp(prefix="nautobot-alembic-plugins-")
        Path(plugins, "lab.yaml").write_text("backend: external\ncommand: /bin/true\n")
        admin = User.objects.create_user(username="form-admin", is_superuser=True)
        with override_settings(PLUGINS_CONFIG={"nautobot_alembic": {"plugins_dir": plugins}}):
            page = self.client_for(admin).get(reverse("plugins:nautobot_alembic:backend_add"))
        self.assertContains(page, '<option value="lab">lab</option>', html=True)
        self.assertContains(page, '<option value="nautobot">Nautobot</option>', html=True)
        self.assertNotContains(page, 'value="external"')

    def test_a_stale_run_says_why_it_was_refused(self):
        run = self.waiting_run()
        for reason in (TARGET_CHANGED, SCHEMA_UNLISTED):
            Run.objects.filter(pk=run.pk).update(status=RunStatus.STALE.value, error=reason)
            self.assertContains(self.client_for(self.viewer).get(run.get_absolute_url()), reason)

    def test_a_run_says_what_applying_does_beyond_its_ops(self):
        run = self.waiting_run()
        leaves = [{"uid": f"u{n}", "type_name": "t.x"} for n in range(52)]
        ops = [
            {"op": "create", **leaf, "desired": {"key": {"name": f"leaf-{leaf['uid']}."}}}
            for leaf in leaves
        ]
        restart = {"message": "restarts <every>\nservice", "ops": leaves}
        plan = json.dumps({"ops": ops, "summary": {"consequences": [restart]}})
        Run.objects.filter(pk=run.pk).update(plan=plan)
        said, hint = "restarts &lt;every&gt;<br>service", "See the consequences in the summary."
        page = self.client_for(self.approver).get(run.get_absolute_url())
        self.assertContains(page, said)
        self.assertContains(page, hint)
        # the first fifty are named there and in the changes, the others are counted.
        self.assertContains(page, "leaf-u49.", count=2)
        self.assertContains(page, "leaf-u50.", count=1)
        self.assertContains(page, "and 2 more")
        Run.objects.filter(pk=run.pk).update(status=RunStatus.APPLIED.value)
        page = self.client_for(self.approver).get(run.get_absolute_url())
        self.assertContains(page, said)
        self.assertNotContains(page, hint)
        # this one is never applied, so nothing follows from it.
        Run.objects.filter(pk=run.pk).update(status=RunStatus.NO_CHANGES.value)
        page = self.client_for(self.approver).get(run.get_absolute_url())
        self.assertNotContains(page, said)

    def test_a_run_an_approval_workflow_decides_says_so_too(self):
        run = self.waiting_run()
        plan = json.dumps({"ops": [], "summary": {"consequences": [{"message": "restarts"}]}})
        Run.objects.filter(pk=run.pk).update(plan=plan)
        workflow = SimpleNamespace(get_absolute_url="/workflow/")
        with mock.patch.object(actions, "workflow_for", return_value=workflow):
            page = self.client_for(self.approver).get(run.get_absolute_url())
        self.assertContains(page, "Open the approval workflow")
        self.assertContains(page, "See the consequences in the summary.")

    def page_without_ops(self, run, kind, status, preview):
        """`run`'s page when its plan or drift report holds only `preview`."""
        report = {"changed": [], "missing": [], "extra": [], **preview}
        Run.objects.filter(pk=run.pk).update(
            kind=kind,
            status=status.value,
            plan=json.dumps({"ops": [], **preview}) if kind == "plan" else "",
            drift_report=report if kind == "drift" else None,
        )
        return self.client_for(self.approver).get(run.get_absolute_url())

    def test_a_run_says_what_its_plan_or_report_says_about_the_schema(self):
        run = self.waiting_run()
        # earlier versions kept this for a plan without a preview too.
        self.assertEqual(run.summary["schema_preview"], {})
        sites = {"created_object_types": ["dcim.site"], "created_fields": []}
        texts = (
            "No schema changes",
            "Not known. Alembic recorded no schema preview; see the output.",
            "<code>dcim.site</code>",
        )
        for kind, status in (
            ("plan", RunStatus.AWAITING_APPROVAL),
            ("drift", RunStatus.DRIFTED),
            ("drift", RunStatus.NO_CHANGES),
        ):
            for preview, shown in (
                ({"schema_preview": {}}, texts[0]),
                ({}, texts[1]),
                ({"schema_preview": sites}, texts[2]),
            ):
                page = self.page_without_ops(run, kind, status, preview)
                for text in texts:
                    self.assertContains(page, text, count=int(text == shown))
                self.assertNotContains(page, "created_fields")

    def test_a_run_without_changes_says_what_matches(self):
        run = self.waiting_run()
        self.assertEqual(run.summary["schema_preview"], {})
        sites = {"created_object_types": ["dcim.site"]}
        texts = (
            "The target already matches the inventory.",
            "The objects already match the inventory, but the schema does not.",
            "The objects already match the inventory. Whether the schema does is not known.",
        )
        for kind, preview, shown in (
            ("plan", {"schema_preview": {}}, texts[0]),
            ("plan", {}, texts[2]),
            ("drift", {"schema_preview": {}}, texts[0]),
            ("drift", {"schema_preview": sites}, texts[1]),
            ("drift", {}, texts[2]),
        ):
            page = self.page_without_ops(run, kind, RunStatus.NO_CHANGES, preview)
            for text in texts:
                self.assertContains(page, text, count=int(text == shown))

    def test_a_drift_run_says_what_converging_only_its_schema_does(self):
        run = self.waiting_run()
        sites = {"created_object_types": ["dcim.site"]}
        said = {"consequences": [{"message": "restarts every service"}]}
        for schema, shown in (
            ({"schema_preview": sites}, 1),
            # with nothing to converge, nothing follows either.
            ({"schema_preview": {}}, 0),
            ({"schema_preview": {"created_object_types": []}}, 0),
            ({}, 0),
        ):
            page = self.page_without_ops(run, "drift", RunStatus.NO_CHANGES, {**schema, **said})
            self.assertContains(page, "restarts every service", count=shown)

    def test_a_drift_run_without_a_report_does_not_say_that_nothing_drifted(self):
        run = self.waiting_run()
        report = {"changed": [], "missing": [], "extra": []}
        texts = ("No drift.", "No drift report.")
        for status, drift_report, shown in (
            (RunStatus.NO_CHANGES, report, texts[0]),
            (RunStatus.FAILED, None, texts[1]),
            (RunStatus.PLANNING, None, texts[1]),
        ):
            Run.objects.filter(pk=run.pk).update(
                kind="drift", status=status.value, plan="", drift_report=drift_report
            )
            # no job works on the run here, and its page would end it for that.
            with mock.patch("nautobot_alembic.views.actions.reconcile"):
                page = self.client_for(self.approver).get(run.get_absolute_url())
            run.refresh_from_db()
            self.assertEqual(run.status, status.value)
            for text in texts:
                self.assertContains(page, text, count=int(text == shown))

    def test_decision_is_offered_only_to_an_approver(self):
        run = self.waiting_run()
        page = self.client_for(self.approver).get(run.get_absolute_url()).content.decode()
        self.assertIn("Approve and apply", page)
        page = self.client_for(self.requester).get(run.get_absolute_url()).content.decode()
        self.assertNotIn("Approve and apply", page)
        self.assertIn("Someone other than the requester approves this run.", page)

    def test_a_held_run_offers_to_start_its_apply(self):
        run = self.waiting_run()
        Run.objects.filter(pk=run.pk).update(
            status="approved", error="Another run is applying to t; try again later."
        )
        page = self.client_for(self.approver).get(run.get_absolute_url()).content.decode()
        self.assertIn("Start apply", page)
        page = self.client_for(self.viewer).get(run.get_absolute_url()).content.decode()
        self.assertNotIn("Start apply", page)
        self.assertNotIn("This page reloads", page)

    def test_a_run_that_must_not_be_resumed_says_what_to_do_instead(self):
        run = self.waiting_run()
        Run.objects.filter(pk=run.pk).update(
            status="outcome_unknown", error=UNANSWERED, output="$ alembic apply"
        )
        # the requester may resume a run and start one, so it is the run that offers neither.
        client = self.client_for(self.requester)
        for _ in range(2):
            page = client.get(run.get_absolute_url()).content.decode()
            steps = (
                "This run cannot be resumed",
                "Look in the target first",
                self.target.get_absolute_url(),
                "Then turn <em>no adopt</em> off for the next plan",
                self.flow.get_absolute_url(),
                "Or delete everything this run created",
                "Only then plan the flow again",
                "look for them there",
            )
            # alembic's message repeats below them, so each is looked for after the last.
            at = 0
            for step in steps:
                self.assertIn(step, page[at:])
                at += page[at:].index(step)
            self.assertNotIn("Resume apply", page)
            self.assertNotIn(reverse("plugins:nautobot_alembic:run_resume", args=[run.pk]), page)
            self.assertNotIn("Plan again", page)
            self.assertNotIn("This page reloads", page)
            self.assertIn("<details open>", page)

    def test_plan_download_is_the_stored_bytes(self):
        run = self.waiting_run()
        url = reverse("plugins:nautobot_alembic:run_plan_json", args=[run.pk])
        self.assertEqual(self.client_for(self.viewer).get(url).content.decode(), PLAN)

    def test_plan_download_is_a_json_attachment(self):
        run = self.waiting_run()
        url = reverse("plugins:nautobot_alembic:run_plan_json", args=[run.pk])
        response = self.client_for(self.viewer).get(url)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(
            response["Content-Disposition"], f'attachment; filename="run-{run.pk}-plan.json"'
        )


class UiActionTests(ViewTestCase):
    def plan_url(self):
        return reverse("plugins:nautobot_alembic:flow_plan", args=[self.flow.pk])

    def test_starting_a_run_needs_the_add_permission(self):
        self.client_for(self.viewer).post(self.plan_url(), {"kind": "plan"})
        self.assertFalse(Run.objects.exists())
        self.client_for(self.requester).post(self.plan_url(), {"kind": "plan"})
        self.assertEqual(Run.objects.get().status, "pending")

    def test_requester_approval_is_refused(self):
        run = self.waiting_run()
        self.client_for(self.requester).post(
            reverse("plugins:nautobot_alembic:run_approve", args=[run.pk])
        )
        run.refresh_from_db()
        self.assertEqual(run.status, "awaiting_approval")
        self.assertEqual(self.enqueued, [])

    def test_approver_approves(self):
        run = self.waiting_run()
        with self.captureOnCommitCallbacks(execute=True):
            self.client_for(self.approver).post(
                reverse("plugins:nautobot_alembic:run_approve", args=[run.pk])
            )
        run.refresh_from_db()
        self.assertEqual(run.status, "approved")
        self.assertEqual(self.enqueued, ["ApplyRun"])

    def flashed(self, response):
        return [(m.level, str(m)) for m in get_messages(response.wsgi_request)]

    def test_a_refused_start_says_why_on_the_flow(self):
        response = self.client_for(self.viewer).post(self.plan_url(), {"kind": "plan"})
        self.assertRedirects(response, self.flow.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(self.flashed(response), [(messages.ERROR, "You may not start runs.")])

    def test_an_unknown_kind_is_refused_on_the_flow(self):
        response = self.client_for(self.requester).post(self.plan_url(), {"kind": "apply"})
        self.assertRedirects(response, self.flow.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(self.flashed(response), [(messages.ERROR, "Unknown run kind.")])
        self.assertFalse(Run.objects.exists())

    def test_a_plan_goes_to_its_run(self):
        response = self.client_for(self.requester).post(self.plan_url())
        run = Run.objects.get()
        self.assertEqual(run.kind, "plan")
        self.assertRedirects(response, run.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(self.flashed(response), [(messages.SUCCESS, "Plan queued.")])

    def test_a_run_in_progress_is_refused_on_the_flow(self):
        self.waiting_run()
        response = self.client_for(self.requester).post(self.plan_url(), {"kind": "drift"})
        self.assertRedirects(response, self.flow.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(
            self.flashed(response),
            [(messages.ERROR, "This flow already has a run in progress.")],
        )

    def test_a_refused_approval_says_why_on_the_run(self):
        run = self.waiting_run()
        url = reverse("plugins:nautobot_alembic:run_approve", args=[run.pk])
        response = self.client_for(self.requester).post(url)
        self.assertRedirects(response, run.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(
            self.flashed(response),
            [(messages.ERROR, "Someone other than the requester approves this run.")],
        )

    def test_a_resume_that_could_create_objects_twice_is_refused_on_the_run(self):
        run = self.waiting_run()
        Run.objects.filter(pk=run.pk).update(status="outcome_unknown")
        url = reverse("plugins:nautobot_alembic:run_resume", args=[run.pk])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client_for(self.approver).post(url)
        self.assertRedirects(response, run.get_absolute_url(), fetch_redirect_response=False)
        [(level, message)] = self.flashed(response)
        self.assertEqual(level, messages.ERROR)
        self.assertIn("could create objects twice", message)
        self.assertEqual(self.enqueued, [])

    def test_an_approval_goes_to_the_run(self):
        run = self.waiting_run()
        url = reverse("plugins:nautobot_alembic:run_approve", args=[run.pk])
        response = self.client_for(self.approver).post(url)
        self.assertRedirects(response, run.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(self.flashed(response), [(messages.SUCCESS, "Approved; apply queued.")])


class ApiTests(ViewTestCase):
    def test_plan(self):
        url = f"/api/plugins/alembic/flows/{self.flow.pk}/plan/"
        response = self.api_for(self.viewer).post(url, {}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], "You may not start runs.")
        response = self.api_for(self.requester).post(url, {"kind": "nope"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Unknown run kind.")
        response = self.api_for(self.requester).post(url, {}, format="json")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["status"], "pending")

    def test_a_second_run_in_progress_is_a_conflict(self):
        url = f"/api/plugins/alembic/flows/{self.flow.pk}/plan/"
        self.waiting_run()
        Run.objects.update(status="planning")
        self.assertEqual(self.api_for(self.requester).post(url, {}, format="json").status_code, 409)

    def test_approve_and_reject(self):
        run = self.waiting_run()
        base = f"/api/plugins/alembic/runs/{run.pk}"
        self.assertEqual(self.api_for(self.requester).post(f"{base}/approve/").status_code, 403)
        self.assertEqual(self.api_for(self.viewer).post(f"{base}/reject/").status_code, 403)
        self.assertEqual(self.api_for(self.approver).post(f"{base}/approve/").status_code, 202)
        self.assertEqual(self.api_for(self.approver).post(f"{base}/reject/").status_code, 409)

    def test_plan_file(self):
        run = self.waiting_run()
        response = self.api_for(self.viewer).get(f"/api/plugins/alembic/runs/{run.pk}/plan/")
        self.assertEqual(response.content.decode(), PLAN)

    def test_the_plan_file_is_json(self):
        run = self.waiting_run()
        response = self.api_for(self.viewer).get(f"/api/plugins/alembic/runs/{run.pk}/plan/")
        self.assertEqual(response["Content-Type"], "application/json")

    def test_a_conflict_says_why(self):
        url = f"/api/plugins/alembic/flows/{self.flow.pk}/plan/"
        self.waiting_run()
        Run.objects.update(status="planning")
        response = self.api_for(self.requester).post(url, {}, format="json")
        self.assertEqual(response.json(), {"detail": "This flow already has a run in progress."})

    def test_reject(self):
        run = self.waiting_run()
        response = self.api_for(self.approver).post(f"/api/plugins/alembic/runs/{run.pk}/reject/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "rejected")

    def test_resume(self):
        run = self.waiting_run()
        Run.objects.filter(pk=run.pk).update(status="apply_failed")
        url = f"/api/plugins/alembic/runs/{run.pk}/resume/"
        response = self.api_for(self.viewer).post(url)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], "You may not resume this run.")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.api_for(self.approver).post(url)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(self.enqueued, ["ApplyRun"])

    def test_a_resume_that_could_create_objects_twice_is_a_conflict(self):
        run = self.waiting_run()
        Run.objects.filter(pk=run.pk).update(status="outcome_unknown")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.api_for(self.approver).post(
                f"/api/plugins/alembic/runs/{run.pk}/resume/"
            )
        self.assertEqual(response.status_code, 409)
        self.assertIn("could create objects twice", response.json()["detail"])
        self.assertEqual(self.enqueued, [])

    def test_flow_search_matches_the_description(self):
        Flow.objects.filter(pk=self.flow.pk).update(description="lab fabric")
        response = self.api_for(self.viewer).get("/api/plugins/alembic/flows/", {"q": "fabric"})
        self.assertEqual([flow["name"] for flow in response.json()["results"]], ["f"])

    def test_backend_config_refuses_secrets(self):
        admin = User.objects.create_user(username="admin-user", is_superuser=True)
        response = self.api_for(admin).post(
            "/api/plugins/alembic/backends/",
            {"name": "b", "kind": "netbox", "config": {"url": "x", "token": "leak"}},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("token", json.dumps(response.json()))

    def test_a_backend_takes_a_partial_update(self):
        api = self.api_for(User.objects.create_user("patcher", is_superuser=True))
        url = f"/api/plugins/alembic/backends/{self.target.pk}/"
        response = api.patch(url, {"description": "lab"}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.target.refresh_from_db()
        self.assertEqual(self.target.description, "lab")
        response = api.patch(url, {"config": {"url": "x", "token": "leak"}}, format="json")
        self.assertEqual(response.status_code, 400)


class ReconcileOnReadTests(ViewTestCase):
    def stuck_run(self):
        run = self.waiting_run()
        Run.objects.filter(pk=run.pk).update(status="planning")
        return run

    def test_the_run_page_ends_a_run_whose_job_is_gone(self):
        run = self.stuck_run()
        page = self.client_for(self.viewer).get(run.get_absolute_url()).content.decode()
        run.refresh_from_db()
        self.assertEqual(run.status, "failed")
        self.assertIn("Its job is gone; the run was still planning.", page)

    def test_the_api_detail_ends_a_run_whose_job_is_gone(self):
        run = self.stuck_run()
        response = self.api_for(self.viewer).get(f"/api/plugins/alembic/runs/{run.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "failed")
        self.assertEqual(response.json()["error"], "Its job is gone; the run was still planning.")


class DroppedInputTests(ViewTestCase):
    def dropped_run(self):
        run = self.waiting_run()
        Run.objects.filter(pk=run.pk).update(
            status="applied", input={}, input_entry="inventory.yaml", input_sha256="a" * 64
        )
        return run

    def test_the_run_page_says_the_input_was_dropped(self):
        run = self.dropped_run()
        response = self.client_for(self.viewer).get(run.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Dropped after the retention period")

    def test_the_api_detail_says_the_input_was_dropped(self):
        run = self.dropped_run()
        response = self.api_for(self.viewer).get(f"/api/plugins/alembic/runs/{run.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertIs(response.json().get("input_dropped"), True)
        self.assertEqual(response.json()["input_sha256"], "a" * 64)
        self.assertEqual(response.json().get("input_entry"), "inventory.yaml")
        kept = self.waiting_run(
            Flow.objects.create(
                name="kept",
                git_repository=self.flow.git_repository,
                inventory="inventory.yaml",
                target=self.target,
            )
        )
        response = self.api_for(self.viewer).get(f"/api/plugins/alembic/runs/{kept.pk}/")
        self.assertIs(response.json().get("input_dropped"), False)

    def test_the_change_log_leaves_the_input_out(self):
        run = self.waiting_run()
        Run.objects.filter(pk=run.pk).update(
            input={"inventory.yaml": "objects: []\n"},
            input_entry="inventory.yaml",
            input_sha256="a" * 64,
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client_for(self.approver).post(
                reverse("plugins:nautobot_alembic:run_approve", args=[run.pk])
            )
        changes = ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(Run), changed_object_id=run.pk
        )
        self.assertTrue(changes)
        for change in changes:
            self.assertNotIn("input", change.object_data)
            self.assertNotIn("input", change.object_data_v2)
            self.assertEqual(change.object_data["input_sha256"], "a" * 64)
            self.assertEqual(change.object_data["status"], "approved")
