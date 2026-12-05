"""the django layer the host apps share. it needs django and, for `api`, django
rest framework, which the `django` extra installs, so only the host apps import
it; the rest of alembic-runner stays stdlib-only. `models` defines models, so
import it from a host's models module, once django has loaded the apps."""
