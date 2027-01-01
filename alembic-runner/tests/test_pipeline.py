import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from alembic_runner import ApplyOutcome, Backend, Flow, Runner, RunStatus
from alembic_runner.pipeline import (
    DERIVED_ENTRY,
    SCHEMA_UNLISTED,
    TARGET_CHANGED,
    RunFailed,
    apply_run,
    approved_plan,
    output_text,
    plan_run,
    snapshot,
)
from alembic_runner.plan import sha256
from alembic_runner.review import schema_changes
from alembic_runner.runner import PROVISION_FLAG, Completed

FIXTURES = Path(__file__).parent / "fixtures"
LOG = logging.getLogger("test")

INVENTORY = """\
schema:
  types:
    dcim.site:
      key:
        slug: { type: slug }
      fields:
        name: { type: string }
        slug: { type: slug }
objects:
  - uid: "11111111-1111-1111-1111-111111111111"
    type: dcim.site
    key: { slug: fra1 }
    attrs: { name: FRA1, slug: fra1 }
"""

MAP = """\
schema:
  types:
    dcim.site:
      key:
        slug: { type: slug }
      fields:
        name: { type: string }
        slug: { type: slug }
rules:
  - name: sites
    match: "dcim.site"
    emit:
      type: dcim.site
      key: { slug: "${key.slug}" }
      attrs: { name: "m-${key.slug}", slug: "${key.slug}" }
"""


class SnapshotTests(unittest.TestCase):
    def test_keeps_text_and_skips_binary(self):
        files = snapshot([("inv.yaml", b"a"), ("logo.png", b"\xff\xfe")], "inv.yaml", "x", LOG)
        self.assertEqual(files, {"inv.yaml": "a"})

    def test_needs_the_entry(self):
        with self.assertRaises(RunFailed) as ctx:
            snapshot([("other.yaml", b"a")], "inv.yaml", "repo x", LOG)
        self.assertIn("inv.yaml", str(ctx.exception))

    def test_caps_the_total(self):
        big = b"a" * ((20 << 20) + 1)
        with self.assertRaises(RunFailed):
            snapshot([("inv.yaml", big)], "inv.yaml", "x", LOG)

    def test_output_names_the_drift_report(self):
        c = Completed(["alembic", "plan", "-f", "x", "--report"], 0, "", "", 0.1)
        self.assertEqual(output_text(c, before="earlier"), "earlier\n\n$ alembic plan --report")

    def test_approved_plan_refuses_other_bytes(self):
        with self.assertRaises(RunFailed):
            approved_plan('{"ops": []}', "0" * 64)

    def test_a_stale_run_says_which_refusal_it_was(self):
        c = Completed(["alembic", "apply"], 1, "", "Error: refused", 0.1)
        for unlisted, reason in ((False, TARGET_CHANGED), (True, SCHEMA_UNLISTED)):
            refused = ApplyOutcome(c, stale=True, unlisted_schema=unlisted)
            runner = mock.Mock(apply=mock.Mock(return_value=refused))
            outcome = apply_run(runner, None, "1", None, "", "", LOG)
            self.assertEqual(outcome.status, RunStatus.STALE)
            self.assertEqual(outcome.fields["error"], reason)
            self.assertIn("Error: refused", outcome.fields["output"])

    def test_an_apply_that_must_not_run_again_ends_the_run(self):
        # as alembic 0.15 prints it, shortened.
        c = Completed(
            ["alembic", "apply"],
            76,
            "",
            "Error: apply stopped after 1 of 2 create/update operations, and running the same "
            "plan again could create objects twice\n\nCaused by:\n    0: netbox did not say "
            "whether it created 1 ipam.vlan object(s), so they may exist",
            0.1,
        )
        lost = ApplyOutcome(c, error=c.describe(), outcome_unknown=True)
        runner = mock.Mock(apply=mock.Mock(return_value=lost))
        with self.assertLogs(LOG, "ERROR") as logs:
            outcome = apply_run(runner, None, "1", None, "", "earlier", LOG)
        self.assertEqual(outcome.status, RunStatus.OUTCOME_UNKNOWN)
        self.assertTrue(outcome.finished)
        error = outcome.fields["error"]
        self.assertTrue(error.startswith("alembic apply exited 76: "))
        self.assertTrue(error.endswith("so they may exist"))
        self.assertTrue(outcome.fields["output"].startswith("earlier\n\n$ alembic apply\nError: "))
        self.assertEqual(logs.records[0].getMessage(), error)

    def test_any_other_failed_apply_can_be_resumed(self):
        for code in (None, 1, 69, 75):
            c = Completed(["alembic", "apply"], code, "", "Error: boom", 0.1, code is None)
            runner = mock.Mock(apply=mock.Mock(return_value=ApplyOutcome(c, error=c.describe())))
            with self.assertRaises(RunFailed) as ctx:
                apply_run(runner, None, "1", None, "", "", LOG)
            self.assertIn("Error: boom", str(ctx.exception))


ALEMBIC = shutil.which(os.environ.get("ALEMBIC", "alembic"))


@unittest.skipUnless(ALEMBIC, "needs the alembic binary on PATH or in $ALEMBIC")
class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.store = self.tmp / "store.json"
        self.plugins = self.tmp / "plugins"
        self.plugins.mkdir()
        self.runner = Runner(
            self.tmp / "work", alembic_path=ALEMBIC, timeout=60, plugins_dir=self.plugins
        )
        self.runner.check_version()
        self.flow = Flow("1", self.store_backend(self.store))
        self.files = {"inv.yaml": INVENTORY}

    def store_backend(self, path):
        """an alembic plugin named for `path`, over the store adapter keeping its
        objects in `path`."""
        plugin = {
            "backend": "external",
            "command": sys.executable,
            "args": [str(FIXTURES / "store_adapter.py")],
            "setup": {"path": str(path)},
        }
        (self.plugins / f"{path.stem}.yaml").write_text(json.dumps(plugin))
        return Backend(path.stem.lower(), plugin=True)

    def plan(self, run, drift=False, flow=None, files=None, entry="inv.yaml", map_spec=""):
        return plan_run(
            self.runner,
            flow or self.flow,
            run,
            files or self.files,
            entry,
            map_spec,
            "x",
            drift,
            LOG,
        )

    def apply(self, run, outcome):
        plan = approved_plan(outcome.fields["plan"], outcome.fields["plan_sha256"])
        return apply_run(
            self.runner,
            self.flow,
            run,
            plan,
            outcome.fields["plan_sha256"],
            outcome.fields["output"],
            LOG,
        )

    def test_plan_then_apply(self):
        planned = self.plan("1")
        self.assertEqual(planned.status, RunStatus.AWAITING_APPROVAL)
        self.assertFalse(planned.finished)
        applied = self.apply("1", planned)
        self.assertEqual(applied.status, RunStatus.APPLIED)
        self.assertIn("$ alembic apply", applied.fields["output"])
        self.assertEqual(self.plan("2").status, RunStatus.NO_CHANGES)
        self.assertEqual(self.plan("3", drift=True).status, RunStatus.NO_CHANGES)

    def test_a_changed_target_is_stale(self):
        planned = self.plan("1")
        self.store.write_text(
            json.dumps(
                {
                    "next_id": 2,
                    "objects": {
                        "1": {
                            "type": "dcim.site",
                            "key": {"slug": "fra1"},
                            "attrs": {"name": "hand", "slug": "fra1"},
                        }
                    },
                }
            )
        )
        outcome = self.apply("1", planned)
        self.assertEqual(outcome.status, RunStatus.STALE)
        self.assertEqual(outcome.fields["error"], TARGET_CHANGED)

    def test_a_run_keeps_that_its_schema_is_not_known(self):
        self.assertEqual(
            self.plan("1").fields["summary"]["schema_preview"],
            {"created_object_types": ["dcim.site"]},
        )
        self.store.write_text(json.dumps({"next_id": 1, "objects": {}, "no_preview": True}))
        self.assertIsNone(self.plan("2").fields["summary"]["schema_preview"])

    def test_a_drift_run_without_drift_keeps_what_the_schema_needs(self):
        # alembic calls it no drift when only the schema differs.
        self.files = {"inv.yaml": INVENTORY.partition("objects:")[0] + "objects: []\n"}
        for store, listed in (
            ({"types": ["dcim.site"]}, {}),
            ({}, {"created_object_types": ["dcim.site"]}),
            ({"no_preview": True}, None),
        ):
            with self.subTest(store=store):
                self.store.write_text(json.dumps({"next_id": 1, "objects": {}, **store}))
                outcome = self.plan("1", drift=True)
                self.assertEqual(outcome.status, RunStatus.NO_CHANGES)
                self.assertEqual(schema_changes("", outcome.fields["drift_report"]), listed)

    def test_a_plan_without_a_preview_is_stale_when_the_target_needs_schema(self):
        # nothing changed in the target: the plan could not say what it needs.
        if self.runner.version() < PROVISION_FLAG:
            self.skipTest("before 0.15, apply provisions what the plan does not list")
        planned = self.plan("1")
        doc = json.loads(planned.fields["plan"])
        del doc["schema_preview"]
        text = json.dumps(doc)
        planned.fields.update(plan=text, plan_sha256=sha256(text.encode()))
        outcome = self.apply("1", planned)
        self.assertEqual(outcome.status, RunStatus.STALE)
        self.assertEqual(outcome.fields["error"], SCHEMA_UNLISTED)
        self.assertFalse(self.store.exists())

    def test_a_source_is_imported_and_kept(self):
        self.apply("1", self.plan("1"))
        mirror = Flow("2", self.store_backend(self.tmp / "mirror.json"), source=self.flow.target)
        planned = self.plan("1", flow=mirror)
        self.assertEqual(planned.status, RunStatus.AWAITING_APPROVAL)
        self.assertEqual(planned.fields["input_entry"], DERIVED_ENTRY)
        self.assertEqual(list(planned.fields["input"]), [DERIVED_ENTRY])

    def test_a_plugin_backend_runs_by_name(self):
        self.flow = Flow("3", self.store_backend(self.tmp / "Lab.json"))
        self.assertEqual(self.flow.target.kind, "lab")
        planned = self.plan("1")
        self.assertEqual(planned.status, RunStatus.AWAITING_APPROVAL, planned.fields.get("error"))
        self.assertEqual(self.apply("1", planned).status, RunStatus.APPLIED)
        self.assertTrue((self.tmp / "Lab.json").exists())
        self.assertEqual(self.plan("2").status, RunStatus.NO_CHANGES)

    def test_a_map_spec_is_relative_to_the_root(self):
        files = {"schemas/inv.yaml": INVENTORY, "maps/sites.yaml": MAP}
        planned = self.plan("1", files=files, entry="schemas/inv.yaml", map_spec="maps/sites.yaml")
        self.assertEqual(planned.status, RunStatus.AWAITING_APPROVAL, planned.fields.get("error"))
        derived = json.loads(planned.fields["input"][DERIVED_ENTRY])
        self.assertEqual(
            [o["attrs"] for o in derived["objects"]], [{"name": "m-fra1", "slug": "fra1"}]
        )


if __name__ == "__main__":
    unittest.main()
