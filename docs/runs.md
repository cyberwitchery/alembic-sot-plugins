# how a run goes

this page holds for both hosts. where netbox and nautobot differ, it says so.

a **backend** is something alembic plans against: another system, or the
netbox or nautobot the app runs in, reached through its own rest api like any
other. a **flow** names an inventory and a target backend. the inventory lives
in a netbox data source or a nautobot git repository. a **run** is one plan of a
flow and at most one apply of it.

a flow can also name a **source** backend and a **map spec**. with a source, the
run imports from it (`alembic import`, the inventory file selecting which types),
so the host can be the source and another system the target. a map spec
(`alembic map`, a file next to the inventory) reshapes the inventory into the
target's model on the way, as netbox to nautobot needs. the run keeps what the
import and the map produced, and plans and applies from that.

```text
plan (background job: fetch the flow's files, snapshot them, alembic plan)
  → awaiting approval
  → approve (with the approve permission, or a nautobot approval workflow)
  → apply of the approved plan bytes (alembic apply, which checks the target first)
```

the plan job fetches the files the host's way: netbox syncs the data source,
nautobot pulls the git repository. with `require_distinct_approver` (the
default), someone other than the requester decides a run.

- plan never writes to a backend. schema work shows up in the plan and happens
  at apply. on alembic 0.15, apply provisions schema only when the approved plan
  lists schema changes. if it lists none and the backend needs some by then,
  alembic refuses it before anything is written and the run ends `stale`; plan
  again to have them approved. if it lists any, apply provisions all the schema
  the backend needs by then, not only what the plan lists: a declared field that
  somebody changed in the backend after the plan is set back too, though no
  approver saw that. alembic 0.14 does this for every plan. on both, a schema
  delete needs a flow that allows deletes.
- an adapter whose `preview_schema` answers `None` cannot say what it would
  provision, so alembic 0.15 refuses every apply through it until it implements
  `preview_schema`. alembic 0.14 lets one through in a flow that allows deletes.
- the worker's alembic can be swapped between 0.14 and 0.15 while a run waits for
  its approval: the version that applies decides how schema is provisioned. one
  case does not survive going back to 0.14, which cannot read a plan that lists
  `consequences`: the run ends `stale`, with nothing written. plan again.
- applying can do more than a plan's ops, such as restarting a service. from alembic
  0.15 on, an adapter can say so at plan time, and the run's page lists each effect
  under *consequences*, with the objects that cause it. a drift run lists what
  converging would do. in the rest api they are in the plan (`summary.consequences`)
  or in the drift report (`consequences`).
- when a plan has no schema preview, the run's page says that schema changes are not
  known. if the preview failed or the adapter has none, the run's output says so. a
  target that can only be read is never asked for one, which the output does not
  mention, and alembic refuses every apply to it. in the other two cases, alembic
  0.15 asks the adapter again before it applies such a plan, and refuses it unless
  the adapter then says that nothing has to change. alembic 0.14 provisions what the
  backend needs, though no approver saw it; through an adapter without a preview,
  only in a flow that allows deletes.
- apply writes exactly the plan that was approved: the job checks the stored
  plan against the hash recorded at approval.
- before it writes, alembic checks the objects the plan creates or updates against
  the target again. if applying would overwrite a change to one of them, it refuses
  the plan, the run ends `stale`, and nothing is written. plan again. deletes are
  not checked, and neither is a target that alembic can only write to.
- a failed apply can be resumed; alembic checks the target again and its
  journal skips what already landed.
- one failed apply cannot be resumed: in a flow with *no adopt*, netbox or
  nautobot may never answer a create, so alembic does not know whether its objects
  are there, and the same plan again could create them twice. alembic 0.15 exits
  `76` then, and the run ends `outcome_unknown`. look in the target first;
  alembic's message on the run's page says for what. then turn *no adopt* off on
  the flow for the next plan, which adopts what is there and creates what is not,
  or delete everything the run created. only then plan again: a plan made with *no
  adopt* creates again whatever the run had created before it stopped. alembic
  0.14 exits `1` there, so with it such a run still ends `apply_failed` and can be
  resumed.
- a newer plan supersedes the flow's waiting plan and takes away a pending
  resume. editing the flow supersedes every run of it that is not applying
  yet, approved ones included. a flow has one run in progress at a time, and a
  target one apply. an approved run whose target is busy stays approved and
  says why; resume starts it once the other apply is done.

## runs and their jobs

a plan, an approval and a resume each queue a job: netbox's rq or nautobot's
celery. the job is recorded in the same transaction that moves the run, and
handed to the queue once that transaction commits. if the hand-off fails, the
run ends where a failed job would leave it, with the error, the job is recorded
as ended (errored on netbox, failed on nautobot), and the action answers with
that error. on netbox, ending that job sends no notification and runs no
job-completed event rules. a resume is refused while the run's last job is
still queued or running; a resume whose hand-off failed has ended its job, so
it can be tried again.

on nautobot, an approval workflow approves a run inside nautobot's own
transaction, and a hand-off that fails there raises in nautobot, not in the
app. the run stays `approved`, with a job result that stays pending and that
nothing will run, and resume refuses it. to free such a run, delete that job
result under jobs, job results: the run's job is then gone, and the next read
of the run, or the sweeper, fails it. plan again from there.

a run in `pending`, `planning`, `approved` or `applying` waits on its job. if
that job ended, failed or is gone while the run still waits, the run moves to
where a failed job leaves it: `failed`, or `apply_failed` for an applying run,
which keeps its journal and can be resumed. an approved run whose target was
busy waits for a resume, not a job, and stays.

reading a run's page or its rest detail checks this, and a sweeper checks every
waiting run:

- netbox: the system job `alembic reconcile runs`, which netbox's worker
  schedules hourly.
- nautobot: the job *Alembic reconcile runs*. it does not run on its own;
  schedule it, hourly for example, under jobs.

the check goes by the job's record, so a job still recorded as queued or
running counts as alive. on nautobot each run records its last job; runs
queued before that record existed (0.3.0 and earlier) have none, so let runs in
progress finish before upgrading.

a drift run (`alembic plan --report`) records how the target differs from the
inventory and never goes to approval. its page lists the schema changes as a plan's
does, or says that they are not known. alembic does not count them as drift: when
only the schema differs, the run ends `no_changes`, and its page says that the
objects match but the schema does not, and lists the consequences of converging
it.

## input retention

each run keeps a copy of the input its plan was made from, up to 20 MB. with
`input_retention_days` set, the sweeper above drops that copy from runs that
are over (no changes, drifted, failed, rejected, superseded, expired, applied,
stale or outcome unknown) and whose last change is older than that many days.
the host's change log keeps no copy of its own: a run's change records leave
the input out. records written by earlier versions keep theirs until the host
deletes them: on netbox its daily housekeeping, after `CHANGELOG_RETENTION`
days (with `CHANGELOG_RETAIN_CREATE_LAST_UPDATE` on, it keeps a run's create
and latest update record), on nautobot the *Logs Cleanup* job, when an admin
runs or schedules it. a failed apply keeps its input while it can still resume.
the run keeps the input's SHA-256 and the name of the file the plan was made
from, and its page says the input was dropped. nothing reads the input after
the plan: approve, apply and resume work from the stored plan, and planning
again reads the flow's source. unset, every input is kept.

## rest api

both hosts serve the same endpoints under `/api/plugins/alembic/`:

- `backends/`, `flows/`: list, create, read, update and delete, like any other
  model.
- `runs/`: list and read only. runs start through a flow.
- `POST flows/<id>/plan/`: start a plan, or a drift run with
  `{"kind": "drift"}`. needs `add` on runs.
- `POST runs/<id>/approve/`, `runs/<id>/reject/`: decide a run that awaits
  approval. needs `approve` on runs. on nautobot, a run with a pending approval
  workflow is decided there instead.
- `POST runs/<id>/resume/`: start an approved run whose target was busy, or
  resume a failed apply. needs `approve` on runs. an `outcome_unknown` run
  answers `409`.
- `GET runs/<id>/`: the run, after the check above. `input_dropped` says
  whether its input went after the retention period.
- `GET runs/<id>/plan/`: the plan exactly as alembic wrote it.

an action that is not allowed answers `403`; one the run's state does not allow,
or whose job could not be queued, answers `409` with the reason.
