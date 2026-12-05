"""what the hosts' settings resolve to: the runner, the kinds a backend can have
and the alembic view of a flow. each host passes in how it reads a setting and
how it resolves a stored backend, credentials included."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .. import BUILTIN_KINDS, Backend, Flow, Runner, StateStore, plugin_names


def runner(setting: Callable[[str], Any]) -> Runner:
    """the runner the host's settings describe, each read with `setting(name)`."""
    return Runner(
        workspace_root=setting("work_root"),
        state=StateStore.from_settings(setting("state")),
        alembic_path=setting("alembic_path"),
        timeout=setting("run_timeout_seconds"),
        rust_log=setting("rust_log"),
        plugins_dir=setting("plugins_dir"),
    )


def kind_choices(setting: Callable[[str], Any]) -> list[tuple[str, str]]:
    """(kind, label) for every kind a backend can have: the built-in ones, then
    the alembic plugins in the `plugins_dir` setting."""
    plugins = [(name, name) for name in plugin_names(setting("plugins_dir"))]
    return [*BUILTIN_KINDS.items(), *(p for p in plugins if p[0] not in BUILTIN_KINDS)]


def runner_flow(flow, runner_backend: Callable[[Any], Backend]) -> Flow:
    """the alembic view of a stored flow, its backends resolved with the host's
    `runner_backend(backend)`."""
    return Flow(
        id=str(flow.pk),
        target=runner_backend(flow.target),
        source=runner_backend(flow.source) if flow.source_id else None,
        allow_delete=flow.allow_delete,
        no_adopt=flow.no_adopt,
        state_key=flow.state_key or None,
    )
