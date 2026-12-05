from netbox.plugins import PluginConfig

__version__ = "0.4.0"


class AlembicConfig(PluginConfig):
    name = "netbox_alembic"
    verbose_name = "Alembic"
    description = "Plan, review and apply alembic runs"
    version = __version__
    author = "cyberwitchery lab"
    author_email = "contact@cyberwitchery.com"
    base_url = "alembic"
    min_version = "4.6.0"
    queues = ["alembic"]
    default_settings = {
        "alembic_path": "alembic",
        "work_root": "/opt/alembic-work",
        "state": {"backend": "local"},
        "credentials": {},
        # alembic's plugins directory: each plugin in it is a backend kind.
        "plugins_dir": None,
        "require_distinct_approver": True,
        "plan_ttl_hours": 72,
        # days a finished run keeps its input snapshot; unset keeps it forever.
        "input_retention_days": None,
        "run_timeout_seconds": 1800,
        "rust_log": None,
    }

    def ready(self):
        super().ready()
        # registers the reconcile system job, which netbox's worker schedules.
        from . import jobs  # noqa: F401


config = AlembicConfig
