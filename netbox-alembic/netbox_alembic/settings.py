"""plugin settings, and the alembic objects they resolve to."""

import os

from alembic_runner import BUILTIN_KINDS, token_env
from alembic_runner import Backend as RunnerBackend
from alembic_runner.django import settings as runner_settings
from netbox.plugins import get_plugin_config


class SettingsError(RuntimeError):
    pass


def setting(name):
    return get_plugin_config("netbox_alembic", name)


def runner():
    return runner_settings.runner(setting)


def kind_choices():
    """(kind, label) for every kind a backend can have: the built-in ones, then
    the alembic plugins in plugins_dir."""
    return runner_settings.kind_choices(setting)


def _worker_env(name):
    try:
        return os.environ[name]
    except KeyError:
        raise SettingsError(f"worker environment variable {name} is not set") from None


def _credential_env(kind, name):
    credentials = setting("credentials")
    if name not in credentials:
        raise SettingsError(f"no credential {name!r} in plugin settings")
    entry = credentials[name]
    env = {}
    if "token" in entry:
        if kind not in BUILTIN_KINDS:
            raise SettingsError(
                f"credential {name!r} has a token; a plugin reads its variables, set them with env"
            )
        env.update(token_env(kind, _worker_env(entry["token"])))
    for adapter_var, worker_var in entry.get("env", {}).items():
        env[adapter_var] = _worker_env(worker_var)
    return env


def runner_backend(backend):
    """the alembic view of a stored backend, with credentials from the worker
    environment. a plugin kind runs as that alembic plugin."""
    env = _credential_env(backend.kind, backend.credential) if backend.credential else {}
    if backend.kind in BUILTIN_KINDS:
        return RunnerBackend(backend.kind, dict(backend.config), env=env)
    return RunnerBackend(backend.kind, env=env, plugin=True)


def runner_flow(flow):
    return runner_settings.runner_flow(flow, runner_backend)
