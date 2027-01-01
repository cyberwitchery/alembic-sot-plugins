import hashlib
import json
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alembic_runner import (
    ACTIVE,
    BUILTIN_KINDS,
    CONFIG_KEYS,
    STARTABLE,
    TERMINAL,
    TOKEN_ENV,
    TRANSITIONS,
    WORKED_ON,
    ApplyReport,
    Backend,
    BackendError,
    DocumentError,
    DriftReport,
    JobState,
    Plan,
    RunStatus,
    StateStore,
    TransitionError,
    Workspace,
    WorkspaceError,
    check_transition,
    drops_input,
    failure_status,
    plugin_names,
    reconcile,
    token_env,
)
from alembic_runner.review import BUSY, MAX_NAMED, consequences, deferred, schema_changes


def plan_bytes(ops, schema_preview=None):
    doc = {"schema": {"types": {}}, "ops": ops}
    if schema_preview is not None:
        doc["schema_preview"] = schema_preview
    return json.dumps(doc).encode()


CREATE = {"op": "create", "uid": "u1", "type_name": "dcim.site", "desired": {}}
DELETE = {"op": "delete", "uid": "u2", "type_name": "dcim.site", "key": {}, "backend_id": 4}

FINAL = (
    "no_changes",
    "drifted",
    "failed",
    "rejected",
    "superseded",
    "expired",
    "applied",
    "stale",
    "outcome_unknown",
)


class StatusTests(unittest.TestCase):
    def test_happy_path(self):
        path = [
            RunStatus.PENDING,
            RunStatus.PLANNING,
            RunStatus.AWAITING_APPROVAL,
            RunStatus.APPROVED,
            RunStatus.APPLYING,
            RunStatus.APPLIED,
        ]
        for current, new in zip(path, path[1:], strict=False):
            self.assertEqual(check_transition(current, new), new)

    def test_accepts_strings(self):
        self.assertEqual(check_transition("planning", "failed"), RunStatus.FAILED)

    def test_refuses_skipping_approval(self):
        with self.assertRaises(TransitionError):
            check_transition(RunStatus.AWAITING_APPROVAL, RunStatus.APPLYING)

    def test_terminal_states_are_final(self):
        for status in FINAL:
            for new in RunStatus:
                with self.assertRaises(TransitionError):
                    check_transition(status, new)

    def test_the_terminal_states_are_the_final_ones(self):
        self.assertEqual(TERMINAL, {RunStatus(s) for s in FINAL})

    def test_a_run_over_for_longer_than_the_retention_drops_its_input(self):
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        old, recent = now - timedelta(days=91), now - timedelta(days=89)
        for status in FINAL:
            self.assertTrue(drops_input(status, old, now, 90))
            self.assertFalse(drops_input(status, recent, now, 90))
        for status in set(RunStatus) - TERMINAL:
            self.assertFalse(drops_input(status, old, now, 90))
        self.assertFalse(drops_input(RunStatus.APPLY_FAILED, old, now, 90))
        self.assertFalse(drops_input(RunStatus.APPLIED, None, now, 90))

    def test_an_unset_retention_keeps_every_input(self):
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        for retention in (None, 0):
            self.assertFalse(drops_input("applied", now - timedelta(days=9999), now, retention))

    def test_resume_after_failed_apply(self):
        self.assertEqual(
            check_transition(RunStatus.APPLY_FAILED, RunStatus.APPLYING), RunStatus.APPLYING
        )

    def test_an_apply_that_must_not_run_again_ends_the_run(self):
        unknown = RunStatus.OUTCOME_UNKNOWN
        self.assertEqual(check_transition(RunStatus.APPLYING, unknown), unknown)
        self.assertNotIn(unknown, STARTABLE)

    def test_failure_status_follows_the_phase(self):
        self.assertEqual(failure_status(RunStatus.PLANNING), RunStatus.FAILED)
        self.assertEqual(failure_status(RunStatus.APPROVED), RunStatus.FAILED)
        self.assertEqual(failure_status(RunStatus.APPLYING), RunStatus.APPLY_FAILED)
        self.assertIsNone(failure_status(RunStatus.AWAITING_APPROVAL))
        for status in FINAL:
            self.assertIsNone(failure_status(status))

    def test_an_active_run_can_move_on(self):
        self.assertLessEqual(ACTIVE, set(TRANSITIONS))

    def test_an_apply_starts_from_an_approval_or_a_failed_apply(self):
        self.assertEqual(
            STARTABLE, {s for s, moves in TRANSITIONS.items() if RunStatus.APPLYING in moves}
        )
        self.assertIn("approved", STARTABLE)

    def test_a_job_works_on_the_runs_a_failed_job_moves(self):
        self.assertEqual(WORKED_ON, {s for s in RunStatus if failure_status(s) is not None})
        self.assertEqual(WORKED_ON, BUSY)
        self.assertLessEqual(WORKED_ON, ACTIVE)

    def test_a_run_whose_job_ended_or_is_gone_fails_as_its_job_would(self):
        for status in WORKED_ON:
            for job in (JobState.FINISHED, JobState.FAILED, JobState.MISSING):
                new, error = reconcile(status, "", job)
                self.assertEqual(new, failure_status(status))
                self.assertIn(f"still {status.value}", error)
        self.assertEqual(
            reconcile("applying", "", "failed"),
            (RunStatus.APPLY_FAILED, "Its job failed while the run was still applying."),
        )
        self.assertEqual(
            reconcile("pending", "", "missing"),
            (RunStatus.FAILED, "Its job is gone; the run was still pending."),
        )
        self.assertEqual(
            reconcile("approved", "", "finished"),
            (RunStatus.FAILED, "Its job ended while the run was still approved."),
        )

    def test_a_run_whose_job_can_still_move_it_stays(self):
        for status in WORKED_ON:
            for job in (JobState.QUEUED, JobState.RUNNING):
                self.assertIsNone(reconcile(status, "", job))

    def test_a_run_no_job_works_on_stays(self):
        for status in set(RunStatus) - WORKED_ON:
            for job in JobState:
                self.assertIsNone(reconcile(status, "", job))
                self.assertIsNone(reconcile(status, "boom", job))

    def test_an_approved_run_waiting_for_its_target_stays_without_a_job(self):
        busy = "Another run is applying to t; try again later."
        for job in JobState:
            self.assertIsNone(reconcile("approved", busy, job))

    def test_reconcile_refuses_what_is_not_a_status_or_a_job_state(self):
        with self.assertRaises(ValueError):
            reconcile("nonsense", "", "missing")
        with self.assertRaises(ValueError):
            reconcile("pending", "", "nonsense")

    def test_an_approved_run_with_a_reason_waits_to_be_started(self):
        self.assertTrue(deferred("approved", "Another run is applying to t; try again later."))
        self.assertFalse(deferred("approved", ""))
        self.assertFalse(deferred("apply_failed", "boom"))


class PlanTests(unittest.TestCase):
    def test_summary_counts_ops(self):
        plan = Plan.from_bytes(plan_bytes([CREATE, DELETE]))
        self.assertEqual(plan.summary(), {"create": 1, "update": 0, "delete": 1})
        self.assertFalse(plan.is_empty)

    def test_empty(self):
        self.assertTrue(Plan.from_bytes(plan_bytes([], {})).is_empty)
        self.assertTrue(Plan.from_bytes(plan_bytes([], {"created_fields": []})).is_empty)

    def test_schema_work_alone_is_not_empty(self):
        plan = Plan.from_bytes(plan_bytes([], {"created_fields": ["dcim.device.x"]}))
        self.assertFalse(plan.is_empty)

    def test_no_preview_is_not_an_empty_one(self):
        self.assertIsNone(Plan.from_bytes(plan_bytes([CREATE])).schema_preview)
        self.assertEqual(Plan.from_bytes(plan_bytes([CREATE], {})).schema_preview, {})
        self.assertFalse(Plan.from_bytes(plan_bytes([CREATE])).lists_schema_changes)

    def test_sha256_is_of_the_bytes(self):
        raw = plan_bytes([CREATE])
        self.assertEqual(Plan.from_bytes(raw).sha256, hashlib.sha256(raw).hexdigest())
        self.assertNotEqual(Plan.from_bytes(raw).sha256, Plan.from_bytes(raw + b" ").sha256)

    def test_rejects_non_plans(self):
        for raw in (b"not json", b"[]", b'{"schema": {}}'):
            with self.assertRaises(DocumentError):
                Plan.from_bytes(raw)

    def test_drift_report(self):
        empty = {"changed": [], "missing": [], "extra": []}
        self.assertFalse(DriftReport.from_bytes(json.dumps(empty).encode()).has_drift)
        drifted = DriftReport.from_bytes(json.dumps({**empty, "missing": [{}]}).encode())
        self.assertEqual(drifted.counts(), {"changed": 0, "missing": 1, "extra": 0})
        with self.assertRaises(DocumentError):
            DriftReport.from_bytes(b'{"changed": []}')

    def test_apply_report(self):
        report = ApplyReport.from_bytes(b'{"applied": [{}], "previously_applied_count": 2}')
        self.assertEqual(report.applied_count, 1)
        with self.assertRaises(DocumentError):
            ApplyReport.from_bytes(b"{}")


class ConsequenceTests(unittest.TestCase):
    SITE = {"uid": "u1", "type_name": "dcim.site"}
    LEAF = {"uid": "u2", "type_name": "dcim.device"}
    OPS = [
        {**SITE, "op": "create", "desired": {"key": {"slug": "fra1"}}},
        {**LEAF, "op": "create", "desired": {"key": {"site": "u1", "name": "leaf1"}}},
        {**LEAF, "op": "update", "desired": {"key": {"site": "u1", "name": "leaf1"}}},
        {"op": "delete", "uid": "u2", "type_name": "dcim.old", "key": {"name": "leaf0"}},
    ]

    def of_plan(self, *said, ops=OPS):
        return consequences(json.dumps({"ops": ops, "summary": {"consequences": said}}))

    def test_a_plan_names_what_causes_each_by_key(self):
        old = {"uid": "u2", "type_name": "dcim.old"}
        restart = {"message": "restarts", "ops": [self.SITE, self.LEAF, self.LEAF, old]}
        self.assertEqual(
            self.of_plan(restart, {"message": "reloads the firewall"}),
            [
                {
                    "message": "restarts",
                    "objects": [
                        ("dcim.site", '{"slug": "fra1"}'),
                        ("dcim.device", '{"name": "leaf1", "site": "fra1"}'),
                        ("dcim.old", '{"name": "leaf0"}'),
                    ],
                    "more": 0,
                },
                {"message": "reloads the firewall", "objects": [], "more": 0},
            ],
        )

    def test_objects_whose_keys_read_the_same_are_told_apart(self):
        # two racks of the same name, one in each of two rooms that share theirs.
        keys = {"r1": {"name": "room"}, "r2": {"name": "room"}}
        racks = {f"k{n}": {"name": "a", "room": f"r{n % 2 + 1}"} for n in range(MAX_NAMED + 2)}
        ops = [
            {"op": "create", "uid": uid, "type_name": "dcim.rack", "desired": {"key": key}}
            for uid, key in {**keys, **racks}.items()
        ]
        shown = ("dcim.rack", '{"name": "a", "room": "room"}')
        (row,) = self.of_plan({"message": "restarts", "ops": ops[2:4]}, ops=ops)
        self.assertEqual(row["objects"], [shown, shown])
        (row,) = self.of_plan({"message": "restarts", "ops": ops[2:]}, ops=ops)
        self.assertEqual((len(row["objects"]), row["more"]), (MAX_NAMED, 2))
        # a drift report has no uids, but its keys hold those of the rooms.
        entries = [{"type_name": "dcim.rack", "key": racks[uid]} for uid in ("k0", "k1")]
        report = {"consequences": [{"message": "restarts", "ops": entries}]}
        (row,) = consequences("", report, {"r1": "room", "r2": "room"})
        self.assertEqual(row["objects"], [shown, shown])

    def test_a_drift_report_names_them_by_key_itself(self):
        entry = {"type_name": "dcim.site", "key": {"slug": "fra1"}}
        report = {"changed": [], "consequences": [{"message": "restarts", "ops": [entry]}]}
        (row,) = consequences("", report)
        self.assertEqual(row["objects"], [("dcim.site", '{"slug": "fra1"}')])

    def test_a_long_list_is_cut_and_counted(self):
        ops = [
            {"op": "create", "uid": str(n), "type_name": "t", "desired": {"key": {"id": n}}}
            for n in range(MAX_NAMED + 2)
        ]
        (row,) = self.of_plan({"message": "restarts", "ops": ops}, ops=ops)
        self.assertEqual((len(row["objects"]), row["more"]), (MAX_NAMED, 2))

    def test_a_plan_without_any_has_none(self):
        # 0.14 writes no such key, and a plan may lack the summary.
        for plan in ("", '{"ops": []}', '{"ops": [], "summary": {"create": 0}}'):
            self.assertEqual(consequences(plan), [])


class SchemaChangeTests(unittest.TestCase):
    def test_a_plan_lists_its_schema_changes_by_kind(self):
        sites = {"created_object_types": ["dcim.site"]}
        for preview, listed in (
            ({**sites, "created_fields": []}, sites),
            ({"created_fields": []}, {}),
            ({}, {}),
        ):
            with self.subTest(preview=preview):
                self.assertEqual(schema_changes(plan_bytes([], preview).decode()), listed)

    def test_without_a_preview_they_are_not_known(self):
        for plan in ("", plan_bytes([CREATE]).decode(), '{"ops": [], "schema_preview": null}'):
            with self.subTest(plan=plan):
                self.assertIsNone(schema_changes(plan))

    def test_a_drift_report_lists_its_own(self):
        sites = {"created_object_types": ["dcim.site"]}
        for preview, listed in (
            ({"schema_preview": sites}, sites),
            ({"schema_preview": {}}, {}),
            ({}, None),
        ):
            with self.subTest(preview=preview):
                self.assertEqual(schema_changes("", {"changed": [], **preview}), listed)


class BackendTests(unittest.TestCase):
    def test_config_document(self):
        backend = Backend("netbox", {"url": "https://nb"}, env={"NETBOX_TOKEN": "t"})
        self.assertEqual(backend.config_document(), {"backend": "netbox", "url": "https://nb"})

    def test_refuses_tokens_in_config(self):
        with self.assertRaises(BackendError):
            Backend("netbox", {"url": "https://nb", "token": "t"})

    def test_refuses_process_control_in_config(self):
        for kind in BUILTIN_KINDS:
            for key in ("command", "working_dir", "env", "backend"):
                with self.assertRaises(BackendError, msg=f"{kind} {key}"):
                    Backend(kind, {key: "x"})

    def test_every_builtin_kind_has_config_keys_and_a_token(self):
        self.assertEqual(set(CONFIG_KEYS), set(BUILTIN_KINDS))
        self.assertEqual(set(TOKEN_ENV), set(BUILTIN_KINDS))

    def test_peeringdb_takes_no_config(self):
        Backend("peeringdb", {})
        for key in ("url", "instance"):
            with self.assertRaises(BackendError, msg=key):
                Backend("peeringdb", {key: "x"})

    def test_unknown_kind(self):
        for kind in ("generic", "external"):
            with self.assertRaises(BackendError, msg=kind):
                Backend(kind, {})

    def test_plugin_names_follow_alembic(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("lab.yaml", "Prom.YML", "notes.txt", ".yaml"):
                (Path(d) / name).write_text("backend: external\n")
            (Path(d) / "dir.yaml").mkdir()
            self.assertEqual(plugin_names(d), ["lab", "prom"])
        self.assertEqual(plugin_names(None), [])
        self.assertEqual(plugin_names("/nonexistent"), [])

    def test_a_plugin_backend_has_no_config(self):
        Backend("lab", plugin=True)
        with self.assertRaises(BackendError):
            Backend("lab", {"setup": {}}, plugin=True)

    def test_token_env(self):
        self.assertEqual(token_env("nautobot", "t"), {"NAUTOBOT_TOKEN": "t"})
        with self.assertRaises(BackendError):
            token_env("lab", "t")

    def test_state_env(self):
        self.assertEqual(StateStore().env("flow-1"), {"ALEMBIC_STATE_BACKEND": "local"})
        pg = StateStore.from_settings({"backend": "postgres", "postgres_url": "postgres://x"})
        self.assertEqual(
            pg.env("flow-1"),
            {
                "ALEMBIC_STATE_BACKEND": "postgres",
                "ALEMBIC_STATE_POSTGRES_URL": "postgres://x",
                "ALEMBIC_STATE_KEY": "flow-1",
            },
        )
        with self.assertRaises(BackendError):
            StateStore("postgres")


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Workspace(Path(self.tmp.name), "7")

    def tearDown(self):
        self.tmp.cleanup()

    def test_writes_input_tree(self):
        entry = self.ws.write_input("3", {"inv.yaml": "a", "lib/sites.yaml": "b"}, "inv.yaml")
        self.assertEqual(entry.read_text(), "a")
        self.assertEqual((entry.parent / "lib" / "sites.yaml").read_text(), "b")

    def test_rewriting_input_drops_old_files(self):
        self.ws.write_input("3", {"inv.yaml": "a", "old.yaml": "x"}, "inv.yaml")
        entry = self.ws.write_input("3", {"inv.yaml": "a"}, "inv.yaml")
        self.assertFalse((entry.parent / "old.yaml").exists())

    def test_refuses_paths_outside_input(self):
        for path in ("../x.yaml", "/etc/passwd", "a/../../x", ""):
            with self.assertRaises(WorkspaceError, msg=path):
                self.ws.write_input("3", {path: "x", "inv.yaml": "a"}, "inv.yaml")

    def test_entry_must_be_an_input(self):
        with self.assertRaises(WorkspaceError):
            self.ws.write_input("3", {"inv.yaml": "a"}, "other.yaml")

    def test_refuses_unsafe_ids(self):
        with self.assertRaises(WorkspaceError):
            Workspace(Path(self.tmp.name), "../7")
        with self.assertRaises(WorkspaceError):
            self.ws.run_dir("a/b")
        with self.assertRaises(WorkspaceError):
            self.ws.write_file("3", "../plan.json", b"")

    def test_config_is_private(self):
        path = self.ws.write_backend_config("3", "target", {"backend": "netbox"})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(path.read_text()), {"backend": "netbox"})


class StdlibOnlyTests(unittest.TestCase):
    def test_everything_but_the_django_layer_imports_without_django(self):
        code = (
            "import importlib, pkgutil, sys\n"
            "sys.modules['django'] = None\n"
            "import alembic_runner\n"
            "for module in pkgutil.iter_modules(alembic_runner.__path__):\n"
            "    if module.name != 'django':\n"
            "        importlib.import_module('alembic_runner.' + module.name)\n"
        )
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
