# alembic-runner

the host-independent core of the alembic netbox and nautobot plugins. it runs
the `alembic` cli for a flow's import, map, plan, apply and drift report, parses
what the cli writes, and owns the run state machine.

each run gets an environment built from scratch: the worker's own secrets never
reach alembic, and credentials go through environment variables, never a file.

it is installed as a dependency of
[netbox-alembic](https://pypi.org/project/netbox-alembic/) and
[nautobot-alembic](https://pypi.org/project/nautobot-alembic/). it needs python
3.10+ and an `alembic` binary in `SUPPORTED` (`>= 0.14, < 0.16`). everything
but the django layer, `alembic_runner.django`, is stdlib-only; the `django`
extra installs what that layer needs.

## modules

the package root re-exports `runner`, `backend`, `plan`, `status` and
`workspace`; `pipeline`, `review` and the django layer are imported by name.

- `runner`: `Runner` runs one cli command in a flow's directory (`plan`,
  `import_`, `map`, `apply`, `drift`) and returns an outcome with what alembic
  printed. `check_version` refuses an alembic outside `SUPPORTED`. `apply`
  passes `--provision` to alembic 0.15 and later when the plan lists schema
  changes, and never to 0.14, which provisions without it. an apply that
  provisions does so for all the schema the target needs by then, not only for
  what the plan lists. `Flow` is what a run needs from the host.
- `backend`: `Backend` and `StateStore`, as the config file and environment
  alembic gets. `BUILTIN_KINDS` names alembic's built-in backends, `CONFIG_KEYS`
  is what a stored backend may set, `token_env` hands a token to a built-in
  adapter, `plugin_names` lists the alembic plugins in a directory.
- `plan`: `Plan`, `ApplyReport` and `DriftReport`, the documents the cli
  writes. a plan keeps its raw bytes and their sha256.
- `status`: `RunStatus` and `TRANSITIONS`, the run state machine, with
  `check_transition` and `failure_status`.
- `workspace`: `Workspace`, the directories a flow's runs work in.
- `pipeline`: what the plan and apply jobs do between the host's bookkeeping:
  `snapshot`, `plan_run`, `apply_run`.
- `review`: what a run's review page shows: ops grouped for reading, drift rows,
  and the names behind the uids they reference.
- `django.hosting`: the run bookkeeping both hosts share: moves, locks, approval
  checks, the job wrapper and the jobs' bodies, `execute_plan`, `execute_apply`
  and `sweep`.
- `django.settings`: what a host's settings resolve to. `runner`, `kind_choices`
  and `runner_flow` take the host's `setting` lookup and its `runner_backend`.
- `django.models`: the fields both hosts' models share, as `AbstractBackend`,
  `AbstractFlow` and `AbstractRun`, which also holds the one active run per
  flow constraint. a host's model inherits one and adds what only that host
  has. `clean_backend` and `clean_flow` are the checks both hosts make of a
  backend and a flow. `KIND_TONES` and `STATUS_TONES` name the tone of each
  run kind and status, which each host maps to its own colours.
- `django.api`: the rest api both hosts serve for runs. `viewset_mixins` gives
  a host's flow viewset its `plan` action and its run viewset the detail,
  `approve`, `reject`, `resume` and the plan file, from the host's token
  permissions, actions module and run serializer.
- `django.pages`: `run_context`, what a run's page shows beside its fields:
  whether it is busy, its output, ops and drift rows, and what the viewer may
  do with it.
- `django.ui`: the page views' glue. `perform` runs a button's action and says
  how it went, `start_run` checks a page's request for a run before starting it,
  and `plan_download` serves a run's plan as `plan.json`.
- `django.testing`: what the host apps' tests share: `FakeRunner`, which stands
  in for `Runner`, and the inputs it answers with.
