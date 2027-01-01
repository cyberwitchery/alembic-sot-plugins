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
# what alembic 0.15 prints when a create of a `--no-adopt` plan got no answer (exit 76).
UNANSWERED = """\
Error: apply stopped after 1 of 2 create/update operations, and running the same plan again \
could create objects twice; the journal at ./.alembic/netbox-515220bf_journal_1.yaml records \
what was applied

Caused by:
    0: netbox did not say whether it created 1 ipam.vlan object(s), so they may exist; wait \
until it is through with the request, then look for them there: the plan was made with \
--no-adopt, so the same apply would create them again. if they exist, plan again without \
--no-adopt, and if not, run the same apply again
    1: objects are there under these keys now, such as backend id 1
    2: NetBox API error (status 504): no
"""


def completed(argv=("alembic", "plan"), code=0, stdout="", stderr=""):
    return Completed(list(argv), code, stdout, stderr, 0.1)


class FakeRunner:
    """stands in for alembic_runner.Runner; tests set what each command returns."""

    def __init__(self, plan=PLAN, stale=False, apply_ok=True, outcome_unknown=False):
        self.plan_text, self.stale, self.apply_ok = plan, stale, apply_ok
        self.outcome_unknown = outcome_unknown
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
        if self.outcome_unknown:
            c = completed(("alembic", "apply"), code=76, stderr=UNANSWERED)
            return ApplyOutcome(c, error=c.describe(), outcome_unknown=True)
        if not self.apply_ok:
            c = completed(("alembic", "apply"), code=1, stderr="Error: boom")
            return ApplyOutcome(c, error="alembic apply exited 1")
        report = ApplyReport.from_bytes(b'{"applied": [{"uid": "u"}], "provision": {}}')
        return ApplyOutcome(completed(("alembic", "apply")), report=report)
