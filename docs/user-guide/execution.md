# Running Scripts

Run a Script from the Scripts list or its detail page. The plugin builds the
form from the source the Project currently serves, queues a background Job,
and records its log and output.

## Run a Script

Choose **Run**, fill in the Script's variables and execution settings, and
submit the form. The variables use the Script's fieldsets when defined.
A Script can use the experimental [input validation hook](authoring.md#validating-inputs)
to check related values. If validation fails, correct the errors on the form
and submit it again. A successful submission opens the queued Job's result page.

The **Run** button is disabled when the Script is disabled or retired, its
Project is disabled, or the Project has no active revision.

The Script's page shows its effective commit default, timeout, notification
policy and scheduling setting. Operators can override the first three. See
[Override execution defaults](#override-execution-defaults).

Running requires `run` permission, separately from `change`. Permission to edit
a Script does not grant permission to run it, or vice versa. Scheduling also
requires `schedule`. See [Permissions](../administration/permissions.md).

### Group the Scripts list

Choose **Grouped** above the Scripts list to show Scripts in a table for each
Project, with each Script's module path and class name below its name. A Project
you can view offers **View Project** beside its heading. Choose **Table** to
return to the table. Search, filters and permissions apply to both views, and
switching keeps the active filters. A Project that continues on the next page
repeats its heading there.

The grouped view has no row selection or column settings. Use the table for
bulk edits, and the **Filters** tab to search. Export works the same in both
views.

Your choice is saved to your user preferences, so the Scripts list opens in the
same view next time. You can also change it on the **Preferences** page under
**Scripts list view**.

### Bookmark a Script

Bookmark frequently used Scripts to find them on your NetBox dashboard. You
can also bookmark Projects and Script Files, but not revisions.

Bookmarks are personal to your account. They reference the Script row, so
retirement does not remove them. If a later activation republishes the class,
you can use the same bookmark to run it again.

## Commit and dry run

The commit setting controls whether the run's database changes are kept.

With commit enabled, a successful run keeps its database changes. NetBox's
automatic change logging and object-change event collection require a request
context, which also supplies the user attribution.

Scripts triggered by Event Rules for Job or NetBox Branching lifecycle events,
such as **Job completed** or **Branch merged**, run without a request. So do
runs of ownerless schedules recreated during
[migration](../administration/migration.md#schedule-timing-and-ownership).
Their committed changes do not automatically create `ObjectChange` records or
queue object-change events. Script logs and output are still recorded, and Job
lifecycle events are separate. Runs of a recreated schedule that has an owner
are attributed to that owner.

A run always writes to the main schema, even when a NetBox Branching branch is
active. See [NetBox Branching](../administration/branching.md#script-execution).

With commit disabled, database changes are rolled back when the run finishes.
The Script receives `commit=False` and can use it to adjust its behavior. Its
log and output are still recorded. The run's queued object-change events are
not published. Job start and completion events are separate. See
[Event Rules](../administration/event-rules.md#scripts-as-event-sources).

**A dry run does not undo external actions.** Device configuration, HTTP requests
and file writes still take effect. Check `commit` before performing them.

If a Script raises an exception, its database changes are rolled back and pending
object-change events are discarded. The Job fails and records the exception
and traceback. Raise `AbortScript` to fail with an explanatory message without
a traceback.

A run fails the same way when its Script returns while its database
transaction can no longer commit, for example after catching an
`IntegrityError` without a protecting savepoint. This applies to dry runs too.
To handle a database error and keep the run's other changes, run the query
that can fail in its own `transaction.atomic()` block and catch the error
outside it:

```python
from django.db import IntegrityError, transaction

from extras.models import Tag


def run(self, data, commit):
    try:
        with transaction.atomic():
            Tag.objects.create(name='Example', slug='example')
    except IntegrityError:
        self.log_warning('Tag Example already exists.')
```

With commit enabled, NetBox attempts to process any events queued during the
run after its database changes are committed. This processing is separate from
automatic object-change collection. If processing fails, for example because a
Webhook cannot be queued, the changes stay committed and the Job fails with a
message that says so. Event Rules processed before the failure may already have
run. Check the changes before running the Script again.

Callbacks registered with `transaction.on_commit()` run after a successful
commit. If a callback registered with the default `robust=False` raises, the
changes stay committed and the Job fails. NetBox still attempts to process the
run's queued events. Django skips later callbacks for that transaction.
Pass `robust=True` when a callback's failure should not fail the run or stop
later callbacks. Django then logs the error to `django.db.backends.base`,
not the Script run log.

## Schedule a run

The run form places execution settings below the Script's variables.

| Field | What it does |
|---|---|
| **Commit changes** | Keep the run's database changes. Starts with the Script's effective `commit_default`. |
| **Schedule at** | Run at a future time. Leave empty to run now. |
| **Recurs every** | Repeat at an interval in minutes. Choose a listed interval or enter a whole number. |
| **Notifications** | Choose **Follow the Script** to use its effective `notifications_default`, or select a policy for this run. |

A past time is rejected. Recurring runs cannot carry uploaded files. See
[Variables](authoring.md#variables). A recurrence without a start time begins
now. Notifications are available for both immediate and scheduled runs.

If the requesting user is deleted before a queued run starts, the Job
fails without executing the Script and records the reason in its log.
Recurring schedules stop and must be recreated under an appropriate
account. Ownerless schedules recreated during
[migration](../administration/migration.md#schedule-timing-and-ownership)
are unaffected.

**Follow the Script** preserves inheritance, not just the policy shown in its
label. Each new recurring Job uses the policy in effect when that occurrence
is queued. Jobs already queued keep their policy. Selecting a specific policy
keeps it for the recurrence until the schedule is recreated.

Effective defaults include operator overrides. See
[Override execution defaults](#override-execution-defaults).

The scheduling fields appear only when the author permits scheduling and you
have `schedule` permission.

## Read results

The result page shows the Job's status, requesting user, revision,
[inputs](#recorded-inputs), logs and output. The **Job Log** holds what the Job
itself recorded: the revision it ran, and why a run was refused or failed, even
when the Script never started. The **Script Log** holds what the Script logged,
at info and higher levels by default. Add `?log_threshold=debug` to include
debug records, or `?log_threshold=warning` to show warning and failure records.
The threshold does not filter the Job Log.

The Script's **Jobs** tab shows its history for as long as NetBox retains those
Job records. Retiring a Script does not delete it or its history. A later
activation can republish the same Script.

## Which revision runs

A one-shot run is pinned to the revision active when it is requested. If newer
source activates while the Job waits, the queued run still uses its pinned
revision. The Job and result page identify that revision.

Deactivating the revision does not cancel a pinned run. Disabling the Script or
its Project prevents execution because the worker checks `enabled` when it starts.

### Recurring runs

Each recurring occurrence resolves the Project's active revision and records
which revision it used before importing it, so a failed import still names it.
A schedule therefore follows source updates rather than remaining tied to the
revision active when the schedule was created.

An occurrence fails if the Project has no active revision. It does not fall back
to the last source it ran. Reactivating a revision allows the next occurrence
to run without recreating the schedule.

## Recorded inputs

Each Job keeps a summary of the run's inputs under `input_summary` in its data,
so its history shows what the run was asked to do after the queued task is gone:

```json
{"version": 1, "fields": [
  {"name": "site", "label": "Site", "state": "recorded",
   "value": {"object_type": "dcim.site", "id": 3, "display": "DC 1"}},
  {"name": "token", "label": "Token", "state": "redacted"}
]}
```

| State | Meaning |
|---|---|
| `recorded` | The value is kept in its summary form. |
| `redacted` | The value is withheld, by the Script's author or by the type's default. |
| `omitted` | The summary has no form for the value, or the variable's type is not recorded by default. |

The Script's author decides what is kept. See
[Recorded inputs](authoring.md#recorded-inputs). Recorded text, decimal numbers,
choice labels and the names of objects and files are cut to 255 characters and
a selection to its first 100 items. A cut entry is marked `truncated`, and a cut
selection keeps its full `count`. Text the database cannot store is omitted.

Anyone who can view the Job can read the summary, including the recorded object
names, on the Job page and through `/api/core/jobs/`. NetBox also sends a Job's
data as the payload of Event Rules for **Job started** and **Job completed** on
Scripts, so those rules and their webhooks receive the summary too.

The summary is captured when the run is queued. Each occurrence of a recurring
run records the summary its schedule was queued with, even when a run changes
its inputs. An Event Rule run has no summary. Its Job keeps the rule, the event
type and the object the event concerns under `event`, never the run's data or
the event's snapshots. Runs queued by an earlier version of the plugin, and
later occurrences of their schedules, have no summary.

The result page and the Job page show the summary in an **Inputs** card from
the moment the run is queued, so the inputs of a scheduled, pending or running
run can be checked before it finishes. A recorded object reads as the name it
had then, followed by NetBox's identifier for it, such as `DC 1 (dcim.site:3)`.
A Job without a summary says that its inputs were not recorded.

To tell runs apart in a table, add the **Script Inputs** column with
**Configure Table** on a Script's **Jobs** tab. NetBox keeps one column choice
for every Jobs table, so the column also appears on the Jobs list under
*Operations > Jobs > Jobs* and on other objects' **Jobs** tabs, where Jobs that
are not Script runs show a placeholder. The column shows recorded values only.
Redacted and omitted inputs stay on the **Inputs** card. A cell lists a run's
values on one line, shortened when long, and a run without a recorded value
shows a placeholder. Exports leave the column out.

## Run through the REST API

Request a run with `POST /api/plugins/netbox-scripts/scripts/<id>/run/`.
The endpoint uses the built-in Script endpoint's request-body structure:

```json
{
  "data": {"site": 3, "count": 5},
  "commit": true,
  "notifications": "on_failure"
}
```

The top-level fields are optional. Put the Script's variable values in `data`,
where its form requirements still apply. This separates variables named
`commit` or `interval` from execution parameters.

A Script with a `FileVar` needs a multipart request, because a file
cannot travel inside JSON. Send `data` as a JSON string and each file
as a part named after its variable:

```bash
curl -sS -X POST \
  -H "Authorization: Token $NETBOX_TOKEN" \
  -F 'data={"site": 3}' \
  -F inventory=@devices.csv \
  https://netbox.example.com/api/plugins/netbox-scripts/scripts/12/run/
```

Other top-level fields, such as `commit`, go in their own parts. In a
multipart request, the endpoint reads top-level fields from text parts
only, so a `FileVar` may share a top-level field's name. For a `FileVar`
named `commit`, `-F commit=false -F commit=@notes.txt` disables commit
and passes the file to the variable. To take `data` from a file, use
`-F 'data=<values.json'`, which sends its content as a text part rather
than as a file.

Omitting `commit` or `notifications` uses the Script's effective default: an
operator override when set, otherwise the class default. See
[Override execution defaults](#override-execution-defaults).

To schedule a run, add a future `schedule_at` timestamp and an `interval` when
it should repeat. Past timestamps are rejected. Include an explicit timezone.
A timestamp without one is interpreted in NetBox's configured timezone.
See [Schedule a run](#schedule-a-run).

The endpoint validates `data` through the same form as the run page. Invalid
inputs return HTTP 400. Field errors use the variable name as the key.
General errors use `__all__`. An accepted request returns the Job with HTTP 201:

```json
{
  "id": 88,
  "url": "/api/core/jobs/88/",
  "status": {"value": "pending", "label": "Pending"}
}
```

Poll the returned URL for the result. This route requires `run` permission,
not `add` or `change`.

The request returns HTTP 503 when no worker is running. Supplying `schedule_at`
or `interval` returns HTTP 400 when the Script has `scheduling_enabled = False`,
or HTTP 403 when you lack `schedule` permission. Unsupported scheduling
parameters are rejected rather than ignored.

## Run from the command line

NetBox removes the built-in `runscript` command along with its Custom Scripts
implementation. Use `runcustomscript` from the NetBox host, or the REST endpoint
from other callers. See [Run through the REST API](#run-through-the-rest-api).

`manage.py runcustomscript` runs a Script in the calling process and waits for
it to finish. Use it for a cron entry or a CI step with access to the NetBox host:

```bash
python netbox/manage.py runcustomscript deploy.MakeTag \
    --commit --data '{"site": 3}' --loglevel warning
```

The command has a separate name because NetBox's own `runscript` takes precedence
while both are installed. Its arguments correspond to the built-in command's:

| `runscript` | Here |
|---|---|
| `script`, as `module.ClassName` | Use `project:module.ClassName`. Omit the Project when the name identifies one Script. Ambiguous names are rejected with the candidates listed. |
| `--commit` | Same option. |
| `--data '<json>'` | Same option. The Script's form validates the inputs. Field errors include the variable name. General errors appear without a prefix. |
| `--user <name>` | Unknown names are rejected instead of falling back to the first superuser. Omitting the option still uses the first superuser. |
| `--loglevel <level>` | Uses the plugin's levels: `debug`, `info`, `success`, `warning` and `failure`, rather than the built-in command's `error` and `critical`. |

The command also accepts `--notifications`, which has no built-in equivalent.

**The command exits non-zero unless the Job completes.** A Script that raises
therefore fails a CI step rather than returning success. Calling `log_failure()`
and returning normally still completes the Job. Raise `AbortScript` when the run
should fail. A refusal before the Job is created, such as invalid `--data` or a
run form that cannot be prepared or validated, is written to standard error and
leaves no Job. A failure after the Job is created but before the Script runs is
read from the Job log and written to standard error.

**`job_timeout` is not enforced by this command.** It runs without an RQ worker,
so a runaway Script must be stopped separately. The Job row is committed before
execution, making the run visible and leaving a record if it is interrupted.

This command is for self-hosted deployments. NetBox Cloud and NetBox Enterprise
cannot invoke management commands. Use the
[REST endpoint](#run-through-the-rest-api) there.

## Override execution defaults

With the Script's `change` permission, you can override its commit default,
timeout and notification policy on the edit page, through bulk edit or over
REST. These settings take precedence over the defaults in the Script's `Meta`
class.

| Setting | Overridable | Resolved as |
|---|---|---|
| Commit by default | Yes | Override, then class `commit_default`, then on. |
| Run timeout | Yes | Override, then class `job_timeout`, then system setting. |
| Notifications | Yes | Override, then class `notifications_default`, then Always. |
| Scheduling allowed | No | Class `scheduling_enabled` only. |

Invalid recorded defaults or overrides reject the run before a Job is created,
with an error naming the setting. If this affects a recurring Script, later
occurrences are not queued and NetBox records the reason on the last Job.

Scheduling remains the author's decision. `scheduling_enabled` cannot be
overridden by an operator.

Overrides survive activation. Activation refreshes the class-derived display
name, description and metadata, along with retirement status. It preserves
`enabled`, execution overrides and other operator-maintained fields.

Clear an override to inherit the class value again. An empty timeout override
also means inheritance, so it cannot bypass a class timeout and select the system
default instead. Set an explicit timeout when you need a different value.

## Runtime behavior

Each run imports its revision afresh and unloads it afterwards. Module-level
state does not persist between runs, regardless of which worker executes them.

Each occurrence of a recurring run receives its own copy of the inputs the
schedule was queued with, so changes a Script makes to `data` in place do not
reach later occurrences, even after a dry run or a failed run. Object inputs
keep the field values and selections loaded when the schedule was queued, and
the plugin does not refresh them before a run. Call `refresh_from_db()` on an
object before relying on its current state or saving it.

Source is checked against the revision manifest before every import. An existing
cache entry is verified too.

The plugin removes its storage keys, content digests and cache paths from log
messages, tracebacks and string output before saving them. The Job retains its
revision digest to identify the source that ran.

## Limitations

| Gap | Notes |
|---|---|
| Declared pip requirements | A Script's declared external dependencies are not checked before execution. |
