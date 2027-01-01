"""what a run's review page shows: ops grouped for reading, drift entries, and
the names behind the uids they reference. host-independent."""

from __future__ import annotations

import json
from collections import defaultdict

from .status import RunStatus


def _load(text):
    """an inventory's text, yaml or json. yaml when the host has it, which netbox
    and nautobot both do."""
    try:
        import yaml
    except ImportError:  # pragma: no cover
        return json.loads(text)
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ValueError(str(e)) from e


BUSY = frozenset(
    s.value for s in (RunStatus.PENDING, RunStatus.PLANNING, RunStatus.APPROVED, RunStatus.APPLYING)
)


def deferred(status: str, error: str) -> bool:
    """an approved run whose apply did not start because another run was applying
    to its target. it waits to be started again, not on a job."""
    return status == RunStatus.APPROVED.value and bool(error)


# runs whose page offers a fresh plan of the flow.
PLAN_AGAIN = frozenset(
    s.value for s in (RunStatus.STALE, RunStatus.FAILED, RunStatus.EXPIRED, RunStatus.DRIFTED)
)


def _compact(value):
    return json.dumps(value, sort_keys=True, separators=(", ", ": ")) if value is not None else "-"


def _name(key):
    values = [v for v in (key or {}).values() if isinstance(v, str | int)]
    return "/".join(str(v) for v in values) if values else None


def _key(op):
    """the key of an op's object: a delete holds it itself, the others in `desired`."""
    return op.get("key") or (op.get("desired") or {}).get("key")


def _names(ops):
    """uid -> a readable name, for every object a plan creates or updates."""
    names = {}
    for op in ops:
        name = _name(_key(op))
        if op.get("uid") and name:
            names[op["uid"]] = name
    return names


def input_names(text):
    """uid -> a readable name, for every object an inventory declares. this names
    what a plan only references, such as an adopted status object."""
    if not text:
        return {}
    try:
        doc = _load(text)
    except ValueError:
        return {}
    names = {}
    for obj in (doc or {}).get("objects") or ():
        name = _name(obj.get("key")) if isinstance(obj, dict) else None
        if name and obj.get("uid"):
            names[str(obj["uid"])] = name
    return names


def _readable(value, names):
    """a value with the uids the plan defines replaced by their objects' names."""
    if isinstance(value, str):
        return names.get(value, value)
    if isinstance(value, list):
        return [_readable(v, names) for v in value]
    if isinstance(value, dict):
        return {k: _readable(v, names) for k, v in value.items()}
    return value


def _changes(entry, names=None):
    names = names or {}
    return [
        {
            "field": c.get("field"),
            "from": _compact(_readable(c.get("from"), names)),
            "to": _compact(_readable(c.get("to"), names)),
        }
        for c in entry.get("changes") or ()
    ]


def drift_rows(report, names=None):
    """drift entries in category order, for review."""
    rows = []
    for category in ("changed", "missing", "extra"):
        for entry in (report or {}).get(category, ()):
            rows.append(
                {
                    "category": category,
                    "type_name": entry.get("type_name"),
                    "key": _compact(entry.get("key")),
                    "changes": _changes(entry, names),
                }
            )
    return rows


def group_ops(plan_text, known=None):
    """plan ops grouped for review: deletes, updates and creates, each by type."""
    if not plan_text:
        return []
    ops = json.loads(plan_text).get("ops", [])
    names = {**(known or {}), **_names(ops)}
    grouped = defaultdict(lambda: defaultdict(list))
    for op in ops:
        key = _readable(_key(op), names)
        entry = {"key": _compact(key), "changes": _changes(op, names), "uid": op.get("uid")}
        grouped[op.get("op")][op.get("type_name")].append(entry)
    return [
        (kind, sorted(grouped[kind].items()))
        for kind in ("delete", "update", "create")
        if grouped.get(kind)
    ]


def schema_changes(plan_text, report=None):
    """what applying does to the target's schema, as a plan or a drift report lists it:
    names by kind of change, without the kinds that have none. None when it has no
    preview: nobody knows then."""
    preview = (report or json.loads(plan_text or "{}")).get("schema_preview")
    return None if preview is None else {kind: names for kind, names in preview.items() if names}


# how many objects a consequence names, as `alembic plan` does; the rest are counted.
MAX_NAMED = 50


def consequences(plan_text, report=None, known=None):
    """what applying does beyond the ops, as the backend said when it was planned:
    each message with the objects whose ops cause it, and none where any apply does.
    a plan names them by uid, a drift report by key."""
    plan = json.loads(plan_text) if plan_text else {}
    ops = plan.get("ops", [])
    names = {**(known or {}), **_names(ops)}
    keys = {(op.get("type_name"), op.get("uid")): _key(op) for op in ops}
    rows = []
    for said in (report or plan.get("summary") or {}).get("consequences") or ():
        objects = {}
        for op in said.get("ops") or ():
            type_name, uid = op.get("type_name"), op.get("uid")
            key = op.get("key") or keys.get((type_name, uid))
            # a dict, since an object that is created and then updated is named once.
            # not by what is shown: the keys of two objects can read the same.
            objects[type_name, uid or _compact(key)] = type_name, _compact(_readable(key, names))
        rows.append(
            {
                "message": said.get("message"),
                "objects": list(objects.values())[:MAX_NAMED],
                "more": max(0, len(objects) - MAX_NAMED),
            }
        )
    return rows
