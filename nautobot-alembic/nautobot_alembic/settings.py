"""app settings, and the alembic objects they resolve to."""

from alembic_runner import BUILTIN_KINDS, token_env
from alembic_runner import Backend as RunnerBackend
from alembic_runner.django import settings as runner_settings
from django.conf import settings


class SettingsError(RuntimeError):
    pass


def setting(name):
    from . import AlembicConfig

    configured = settings.PLUGINS_CONFIG.get("nautobot_alembic", {})
    return configured.get(name, AlembicConfig.default_settings[name])


def runner():
    return runner_settings.runner(setting)


def kind_choices():
    """(kind, label) for every kind a backend can have: the built-in ones, then
    the alembic plugins in plugins_dir."""
    return runner_settings.kind_choices(setting)


def _token(backend):
    from nautobot.extras.choices import SecretsGroupAccessTypeChoices, SecretsGroupSecretTypeChoices

    try:
        return backend.secrets_group.get_secret_value(
            SecretsGroupAccessTypeChoices.TYPE_HTTP,
            SecretsGroupSecretTypeChoices.TYPE_TOKEN,
            obj=backend,
        )
    except Exception as e:  # SecretError, or a group without that secret
        raise SettingsError(
            f"no token for {backend} in secrets group {backend.secrets_group}: {e}"
        ) from e


def runner_backend(backend):
    """the alembic view of a stored backend, with its token from its secrets group.
    a plugin kind runs as that alembic plugin."""
    if backend.kind not in BUILTIN_KINDS:
        return RunnerBackend(backend.kind, plugin=True)
    env = token_env(backend.kind, _token(backend)) if backend.secrets_group_id else {}
    return RunnerBackend(backend.kind, dict(backend.config), env=env)


def runner_flow(flow):
    return runner_settings.runner_flow(flow, runner_backend)
