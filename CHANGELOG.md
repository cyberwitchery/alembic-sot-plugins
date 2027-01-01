# changelog

## Unreleased

- runs work with alembic 0.15 as well as 0.14: `alembic-runner` takes `>= 0.14, < 0.16`. on 0.15, an apply provisions schema only when the approved plan lists schema changes; if the plan lists none and the backend needs some by then, alembic refuses it before anything is written, the run ends `stale`, and planning again shows them. if it lists any, apply provisions all the schema the backend needs by then, listed or not. on 0.14, apply does that for every plan, as before
- on alembic 0.15, every apply through an adapter whose `preview_schema` answers `None` is refused; on 0.14, one goes through in a flow that allows deletes
- an apply that alembic 0.15 stops with exit `76` ends its run as `outcome_unknown`, a new status, and cannot be resumed: in a flow with *no adopt*, a create got no answer, and the same plan again could create its objects twice. the run's page says what to do before planning again. alembic 0.14 exits `1` there, so with it nothing changes
- a stale run's page shows the run's error, which says whether the target changed or needs schema changes the plan does not list
- the approval form names what is checked before an apply, the objects the plan creates or updates. it used to promise that nothing is written if the target changed at all
- a run's page lists what applying does beyond the ops, such as restarting a service, when an adapter says so (`consequences` in a plan or drift report by alembic 0.15), and points to it above the approve button
- a run whose plan has no schema preview, because it failed, the adapter has none or the target can only be read, says that schema changes are not known, also if it was planned before this version. it used to say `No schema changes`, and `The target already matches the inventory.` if the plan had no ops either
- **breaking** when a plan has no schema preview, `schema_preview` in the run's `summary` is `null` in the api, and `alembic-runner`'s `Plan.schema_preview` is `None`. both were `{}`, so code that goes through the kinds fails on such a plan; `{}` now only means that no schema changes. a run planned before this version keeps its `{}` in the api
- a drift run's page lists the schema changes in its report, or says that they are not known. a drift run that found no drift used to say `The target already matches the inventory.` in those cases as well; it now says so only if the report lists no schema changes. if it lists some, the page lists the consequences of converging them as well
- a drift run that has no report, because it failed or has not finished, no longer says `No drift.`

## [0.4.0] - 2026-12-05

- netbox refuses a plugin backend whose credential has a token when it is saved; it used to fail every run of the backend. netbox's run api adds `input_entry`, and its plan endpoint refuses with nautobot's texts (`You may not start runs.`, `Unknown run kind.`). nautobot's flow search matches the description and its run list shows the kind as a badge, as netbox's do (#9)
- runs that are over can drop the input their plan was made from (a copy of up to 20 MB each) after a retention period: set `input_retention_days`, and the sweeper (netbox's hourly system job, the nautobot job you schedule) drops it once a run's last change is older than that. the run keeps the input's SHA-256 and file name, and its page and api (`input_dropped`) say it was dropped. a failed apply keeps its input while it can resume. unset, the default, every input is kept as before. a run's change records leave the input out, so the host's change log no longer keeps a copy of its own; records written before keep theirs until the host deletes them: netbox's daily housekeeping after `CHANGELOG_RETENTION` days, nautobot's *Logs Cleanup* job when an admin runs or schedules it (#10)
- a run whose job ended, failed or is gone while the run still waited on it (pending, planning, approved or applying) now ends as a failed job would leave it, an applying one as `apply_failed` so it can be resumed, instead of blocking its flow forever. a run's page and its api detail check this, and a sweeper checks every run: a netbox system job that runs hourly, and a nautobot job to schedule. a job its queue refuses fails its run with the error, and a resume is refused while the run's job is still queued or running. on nautobot a run records its last job, so let runs in progress finish before upgrading (#10)
- editing a flow supersedes its runs that are not applying yet, so an approval no longer carries over to a changed flow
- **breaking** runs need alembic 0.14: `alembic-runner` refuses anything outside `>= 0.14, < 0.15`
- **breaking** alembic 0.13 names netbox and nautobot types `app_label.model`: every netbox type with a multi-word model is renamed (`ipam.ip_address` is now `ipam.ipaddress`, `dcim.device_type` `dcim.devicetype`), and some nautobot types change too (see alembic's 0.13.0 changelog). rename them in stored inventories, map specs and alembic state before the first run on 0.14
- **breaking** alembic 0.14 reads some inputs differently (see its 0.14.0 changelog): an unquoted `uid` of only digits fails to load, so quote it; netbox and infrahub requests go through the proxy in the worker's `HTTP_PROXY` or `HTTPS_PROXY`, which runs pass on, so add a backend reached directly to `NO_PROXY`; and an apply of a flow that does not adopt fails a create that meets an object of the same key, where it used to bind it. remove that object and resume the run, or let the flow adopt and plan again
- apply leaves the stale check to alembic, which since 0.13 re-diffs with the plan's own adopt mode, and a plan alembic refuses as stale (exit `65`) ends the run as stale. the runner's dry-run comparison is gone, and with it the check skipped on a resume: alembic checks a resumed apply as well, and lets through what already landed. so a run that failed before writing anything is checked again before it applies (#7)
- a failed command names what alembic's exit code means: a usage error (`64`), invalid input or a stale plan (`65`), a backend that could not be reached (`69`), or an apply that stopped partway with its journal kept (`75`)
- `apply_run` takes no inventory files or `resuming` flag, `hosting.start_apply` returns only the plan, and `Runner.check_stale`, `StaleCheck` and `Plan.same_work` are removed
- the docs say where a failed apply can resume: on the same worker with local state, on any worker with postgres state for the built-in backends
- the docs keep one install text that the readmes point at, the runs page covers both hosts and lists the rest endpoints, every setting is explained (`rust_log` and `state.postgres_tls` were missing), the nautobot page says why `post_upgrade` matters, and the `alembic-runner` readme lists its modules
- a peeringdb backend takes no config keys, as alembic's peeringdb adapter takes none. one saved with `url` or `instance` passed validation and then failed every run with "exited 65"; it is now refused when saved
- an approved run whose target is busy with another apply stays approved, with the reason on the run, instead of failing. the resume action starts it once the target is free
- two approved runs of different flows on one target can no longer both start applying
- a flow cannot both allow deletes and refuse adoption. alembic refuses that pair, so every plan of such a flow exited `64`; it is now refused when saved
- nautobot: a partial api update of a backend, such as a `PATCH` of its description, no longer fails validation
- a backend of a plugin named `external` that sets config, or on nautobot a secrets group, is refused when saved, as for any other plugin. both used to be accepted and then ignored by every run. `alembic-runner` drops the leftover `external` kind and `Backend.command`, and exports `BUILTIN_KINDS` in place of `KINDS`
- `alembic-runner` no longer has `TERMINAL`, `Plan.has_deletes` or `ApplyReport.resumed_count`
- `alembic-runner`'s django code is its own layer, `alembic_runner.django`, installed with the `django` extra: `hosting` is now `alembic_runner.django.hosting`, and `alembic_runner.django.models.AbstractRun` holds the run fields both hosts' run models share. the rest of `alembic-runner` is stdlib-only (#9)

## [0.3.0] - 2026-10-26

- runs need alembic 0.12: `alembic-runner` refuses anything outside `>= 0.12, < 0.13`, and a drift run reads `plan --report`'s exit `2` as drift found, not as a failure
- apply passes `--no-stale-check`: the runner's own check against the approved plan, with the flow's flags, stays the one that decides
- upgrading from alembic 0.10: a plugin for an external adapter with no `instance:` gets a new identity, and with it fresh state, so pin `instance:` first; finish any interrupted apply before upgrading, since alembic 0.12 keeps postgres-state journals in the database and does not read the old ones

## [0.2.0] - 2026-09-29

- alembic plugins are backend kinds: every plugin in `plugins_dir` is offered in the form next to netbox and nautobot, and a run uses it as `alembic --backend <name>`. this replaces the `external` kind and the `external_adapters` setting

## [0.1.0] - 2026-09-29

- first release of `alembic-runner`, `netbox-alembic` (netbox 4.6+) and `nautobot-alembic` (nautobot 3.2+)
- plan in a background job, review the plan in the ui, approve as someone other than the requester, and apply exactly the approved plan after a stale check against the target
- a flow can import from a source backend and reshape the inventory with an `alembic map` spec, so netbox or nautobot can be the source and another system the target
- drift runs record how a target differs from the inventory without going to approval
- a failed apply resumes from alembic's journal
- nautobot runs are decided by nautobot approval workflows, with the app's own `approve` permission where no workflow applies
