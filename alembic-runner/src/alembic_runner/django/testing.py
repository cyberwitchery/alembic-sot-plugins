"""what the host apps' tests share: a fake runner and the inputs it answers with.
it ships in the wheel, as django.test ships in django, so both dev stacks import
it the way they import the rest of the django layer."""

import json
import tempfile
from pathlib import Path

from .. import (
    ApplyOutcome,
    ApplyReport,
    Completed,
    InventoryOutcome,
    Plan,
    PlanOutcome,
    Workspace,
)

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
