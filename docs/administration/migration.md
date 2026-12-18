# Migration

Use this workflow to move NetBox's built-in Custom Scripts into NetBox Scripts.
It checks your installation, stages source as Script Projects and moves
supported references. Review each pass's results for items that need manual
attention.

!!! warning "Beta migration"

    NetBox Scripts is in beta and is not recommended for production use.
    Rehearse the migration in a test environment using copies of your database
    and source storage. Keep test workers isolated from production queues.

    Inventory leaves the built-in feature unchanged. Staging creates or updates
    plugin objects without activating them. **Cutover has no automatic rollback.**
    Read [Enter cutover](#enter-cutover) and [Recovery](#recovery) before
    starting it.

## Migration workflow

| Pass | What it does | Recovery |
|---|---|---|
| Inventory | Checks built-in Custom Script source, proposes Projects and counts affected references. | No changes to the built-in feature to undo. |
| Staging | Creates or reuses Projects, declares Script Files and stages revisions for validation. Activates nothing. | Remove only objects created by the migration. Review changes to reused Projects separately. |
| Cutover | Captures references and queued input, then closes the permissions, rules, runs and synchronization it controls. | No automatic rollback. |
| Activation | Activates eligible revisions and publishes their Script rows. | The built-in feature remains closed. |
| Repointing | Moves supported Event Rules, permissions and Job history, then recreates eligible captured runs. | Review unresolved and skipped items in the results. |
| Cleanup | Deletes mapped built-in modules and stored source where no protected references remain. Records completion. | No automatic undo. |
| Verification | Checks migration results without changing the objects being checked. | Safe to repeat at any stage. |

Each pass is a background Job with its own log and results. **Keep an RQ worker
running, including during cutover.** Stopping all workers also stops migration
and revision validation.

Follow the order above and review each result. A completed Job does not
necessarily satisfy the next pass's prerequisites. Verification can run before,
between or after the other passes.

A **migration run** stores the state, captured references and input in a journal,
and each pass's results. Only one run can be open at a time. Its state moves
forward through `legacy`, `staging`, `cutover` and `migrated`.

## Worker arrangement

Built-in Script runs, plugin Script runs and migration passes use the `default`
queue unless configured otherwise. One worker can serve several queues in
sequence. Several workers can execute Jobs from the same queue at once, so
separate queue names do not prevent concurrent execution.

**Use one worker throughout cutover.** It must serve the migration queue and
all queues needed for the handover. Check existing Jobs' queue names as well as
`QUEUE_MAPPINGS`. Changing a mapping does not move queued work. Migration passes
have no associated object and normally use `default`.

Before capture, cutover checks all registered workers, not just those serving
Script queues. It refuses if there is more than one unless **Accept concurrent
workers** is selected. This checks worker count only at that moment. Keep
additional workers stopped throughout the pass, including any your deployment
might restart automatically.

One worker does not stop users, integrations or Event Rules from submitting
new work. Keep the maintenance window in place.

## Cancellation and replay limits

!!! warning "A requeued run can still execute"

    Cutover cancels a waiting built-in run by marking its Job failed, and
    NetBox does not start a failed Job. **Requeue** and **Enqueue**, under
    *Admin > System > Background Tasks* or through the REST API, return a Job
    to pending, so they can still run a cancelled run on the built-in side.
    The plugin may recreate that run as well. Do not requeue or enqueue
    built-in Custom Script tasks during the migration, and keep the
    maintenance window in place.

RQ's scheduler can still queue a task it fetched just before cancellation.
NetBox does not start its failed Job, and the reference pass considers the run
for replay. The pass holds back a replacement if it finds the original started,
or requeued and waiting again. It checks once, so a run requeued after that
check can execute on both sides. If the cancelled Job's row is missing at that
check, the pass also considers the run for replay. A run whose Job was deleted
before cutover could confirm its cancellation is not recreated, even if the Job
reappears later.

This depends on every worker running the NetBox release this plugin requires.
Restart all workers after upgrading NetBox, because a worker started before the
upgrade still runs the older code.

Selecting **Accept concurrent workers** bypasses the worker-count check and
records the worker names. It also allows another worker to start a built-in run
during cancellation. Cancellation never overwrites a run a worker has already
started. Use the [single-worker arrangement](#worker-arrangement) to reduce that
overlap, not as a guarantee against duplicate execution.

### Recurring successors

A recurring run that executes queues its next occurrence. Cutover completes
only when no built-in Custom Script Job is waiting or running after its last
closure, so a run still executing keeps it incomplete until the run ends,
unless its Job is deleted while it runs. What happens to a successor depends
on when it was queued:

- **While cutover is incomplete:** entering cutover again captures it. The
  reference pass then considers it for replay. Check the results before creating
  a manual schedule, so you do not duplicate a replacement already created.
- **After cutover completes:** it is not captured and still runs the built-in
  Script, so repointing leaves its Job on the built-in Script. It keeps the
  original owner and interval. Delete the waiting successor on the **Jobs**
  page before scheduling the replacement Script.

A successor can still follow a completed cutover. A cancelled run that is
requeued and executes can queue its successor after cutover (see
[Cancellation and replay limits](#cancellation-and-replay-limits)).
So can a run whose Job was deleted while it executed, since cutover no longer
sees it.

An existing successor is different from a Script run whose worker disappeared.
For the latter, follow [Stale running Jobs](#stale-running-jobs) before
deleting or replaying anything.

## Before you start

Inventory can be run ahead of the maintenance window. Complete the following
preparation before selecting **Enter cutover**.

1. **Arrange a maintenance window and stop new submissions.** Coordinate with
   users, integrations and automation owners. Prevent new built-in Script runs
   and source changes throughout the handover. The plugin's permission changes
   do not restrict superusers or every other way of granting access.
2. **Check workers and existing runs.** Keep the single-worker arrangement above
   in place for cutover. Let running built-in Scripts finish. Cutover refuses
   while any are running and lists them. If one stays **Running** after its
   worker stopped, see [Stale running Jobs](#stale-running-jobs). Review waiting
   and scheduled work too. It can become due before cutover starts, even during
   the maintenance window. A waiting Job whose RQ task is missing, for example
   after Redis lost its data, keeps cutover incomplete. See
   [Missing queue tasks](#missing-queue-tasks).
3. **Take a consistent backup.** Back up the database, built-in source storage
   and plugin source storage together as one restore point. A mismatched
   restore can leave revisions pointing to missing source files. Record the
   NetBox and plugin versions, along with the inputs, owners, commit settings,
   queue names, times and intervals of pending runs you may need to recreate.
   These backups do not restore RQ task data. See [Recovery](#recovery).
4. **Finish Data Source synchronization.** Synchronize each source under
   *Operations > Integrations > Data Sources* and wait for completion. Avoid
   further synchronization while staging and reviewing its revisions. On a
   first migration, staging creates the Projects. Afterwards, check each
   Project's revision list. Use **Reconcile Source** to restage a directory that
   changed, then wait for validation again. A script at a Data Source's root
   makes the whole source one Project. See
   [How modules become Projects](#how-modules-become-projects).
5. **Resolve inventory blockers and review warnings.** Check existing Project
   conflicts, Reports, constrained permissions and scheduled inputs. Confirm
   that staged Projects have usable revisions before cutover. A successful
   staging Job does not mean every revision passed validation.

## Run a migration pass

Open *Scripts > Migration*. The page shows the latest Job for each pass, the
latest verification's result and the current state of proposed or staged
Projects, each only where you can view the Job it comes from. **Revision
status** is the status of the revision a Project serves, or of its newest
stored revision while it serves none. A revision waiting for validation has no
verdict yet. A Data Source proposal's row shows the Project holding its
directory, even under another key. After cutover, a row for a Project the
cutover recorded matches only that Project, as the later passes do. **Not
staged** means no Project currently matches the row. In a Project's row, **Not
visible to you** means the matching Project exists, but you cannot view it. In
a pass's row, it means the pass has a latest Job you cannot view. **No stored
revision** means the Project exists and is visible, but has no stored revision,
possibly because its source was rejected before storage.

Buttons are numbered in workflow order. The highlighted button suggests the
next action. If a Project stops serving a revision, activation may be suggested
again. A source or validation problem can leave the page without a suggested
action. Every button except **Run inventory** and **Verify** stays disabled
while a Job of its pass is queued or running. If a stopped worker left one
**Running**, see [Stale running Jobs](#stale-running-jobs).

**Run inventory** is safe to repeat. If you can view its latest Job, the page
lists blockers and summarizes warnings, and the Job holds the complete report.
Otherwise the page only says when blockers will stop staging.

**Stage Projects** asks for confirmation and refuses a second queued staging
pass. The worker runs a fresh inventory check. **Any blocking finding stops the
entire pass before it creates Projects, declarations or revisions.** Once the
check passes, review each Project's staging result.

**Enter cutover** requires confirmation that you took the backup. **Activate
Projects** and **Repoint references** become available after their prerequisites
are met and do not ask for a second confirmation. **Clean up** confirms before
removing built-in modules and their stored source.

Each action returns to the Migration page, which links to its Job if you can
view it. Read the log and results even when the Job finishes successfully. It
may report skipped Projects, unresolved references or an incomplete cutover.

Cutover, reference and cleanup warnings are recorded on the migration run as
each pass raises them, so a pass that fails later keeps what it already
reported. The run's page, which the **State** badge opens, lists every warning
under **Outstanding after this migration**, including any since resolved.
Viewing them requires the **`migrate`** action. A Job log shows only the
warnings its own pass added, so a repeated pass does not log one that is
already recorded.

Inventory and staging require permission to **add** a Script Project. Cutover,
activation, repointing, cleanup and verification require the separate Script
Project **`migrate`** action. The page itself requires `add`. It shows a pass's
latest Job, and what it reads from that Job, only if your *Core > Jobs* view
permission covers that Job, including its constraints. That covers inventory
blockers and warnings, the Projects listed by inventory or staging, and the
verification result. Otherwise the pass shows **Not visible to you**, and the
page still says when staging will refuse. The highlighted next action and the
disabled buttons do not depend on which Jobs you can view.
See [Permissions](permissions.md#migration-permissions).

## Reports are not covered

Report modules with the `reports` file root are excluded from inventory and
staging. Their Jobs, synchronization registrations and Event Rules whose action
runs a Report are not migrated. That exclusion also applies when a Report's
Event Rule watches built-in Script object types.

**Shared permissions and event subscriptions still affect Reports.** Both
Reports and Custom Scripts use `extras.script` and `extras.scriptmodule`.
Permissions and source subscriptions on those types cannot be separated by file
root. Cutover withdraws the captured grants and rules, and repointing replaces
their built-in coverage with plugin coverage where possible.

An enabled permission may therefore no longer cover Reports. Recreate the
required Report access and subscriptions explicitly. Re-enabling an old row
does not restore object types removed by repointing.

Inventory reports the number of excluded Report modules as a warning. The
plugin does not support their authoring API. Rewrite a Report as a Script before
moving its functionality into the plugin.

## Read inventory results

The inventory report is stored in the Job's data.

| Key | What it contains |
|---|---|
| `status` | The highest finding level: `ready`, `warning` or `blocking`. |
| `modules` | Built-in Custom Script modules, their paths, file roots, dialects and recorded classes. |
| `reports` | The number of excluded Report modules. |
| `projects` | Proposed Project keys, names, source types and member modules. |
| `dialects` | Module counts by authoring dialect. |
| `references` | Counts of affected Event Rules, permissions and Jobs. |
| `findings` | Levels, codes, affected modules or paths, and messages explaining what needs attention. |

These counts show which references inventory found, not how many it can
migrate. Inventory does not rewrite them.

## Inventory statuses and blocking findings

| Status | Meaning |
|---|---|
| `ready` | Inventory found no warnings or blockers. This is not a validation verdict. |
| `warning` | Staging can proceed, but review the findings and any manual work they identify. |
| `blocking` | The entire staging pass is refused. Resolve every blocking finding before trying again. |

`legacy_import` identifies source using `extras.scripts`. NetBox deprecated its
built-in Custom Scripts in 4.7.0 and schedules their removal for v5.0 in
[netbox#22935](https://github.com/netbox-community/netbox/issues/22935) and
[netbox#22938](https://github.com/netbox-community/netbox/issues/22938). Use the
warning list to plan the move to the plugin's authoring API before upgrading.
See [Authoring](../user-guide/authoring.md) for supported imports and compatibility limits.

`import_unresolvable_in_branch` identifies an unavailable import inside a
conditional branch. Inventory cannot determine whether an arbitrary branch runs
in your deployment. Review it, then use the revision's validation result to
check the staged source.

The blocking codes are:

| Code | What to check |
|---|---|
| `report_style` | A class has Report-style `test_` methods without `run()`. Rewrite it as a Script. |
| `not_importable` | A source filename cannot be used as a Python module identifier by the plugin. Rename it, for example by replacing a hyphen with an underscore. |
| `unparsable` | The stored source is not valid Python. Correct the syntax. |
| `source_unreadable` | Inventory could not read the stored source. Restore access or the missing file. |
| `import_unresolvable` | Inventory cannot resolve an unconditional external import on this host. Check the dependency or use a relative import for a Project-local helper. |
| `project_not_manual` | A Project that staging would reuse has a non-manual activation policy. Set it to Manual before staging. |
| `project_conflict` | An existing Project overlaps the proposed directory within the same Data Source. Resolve the overlap. |
| `project_key_taken` | A required Project key is held by an unrelated Project. Uploaded modules require a Project created by migration staging for that module. Data Source modules require a Project holding the proposed directory on the same Data Source. Staging and cutover refuse it. Review the conflict before staging again. |

The import check excludes imports under supported `TYPE_CHECKING` or
always-false guards, imports inside functions and imports handled by
`except ImportError`. It reads source without proving that every remaining
import or runtime path will succeed.

An unreadable or unparsable module becomes a finding. Inventory still reports
on the remaining modules.

## How modules become Projects

A Project holds one source tree that loads as a Python package. Migration
groups built-in modules by their recorded paths.

| Source | Grouping |
|---|---|
| Data Source | One Project per script-holding directory, identified by its Data Source and path. |
| Upload | One Project per module, containing that file. |

A nested script-holding directory joins the Project above it. The parent tree
already includes its subdirectories, so migration does not create overlapping
Projects.

A script at the Data Source root therefore pulls every script on that source
into one Project at the root, named after the Data Source. Staging reuses a
Project that already holds that root if its policy is Manual, and keeps its
name. Any other Project on the source blocks staging as `project_conflict`. A
root Project also stages files such as a README, as
[Data Source Projects](data-sources.md#what-a-synchronization-does) describes.

For a Data Source Project, staging copies the whole directory, not only the
files the built-in feature registered as scripts. Helpers and resources in that
tree are available to the migrated scripts. Use relative imports for
Project-local Python helpers.

## Staging

Staging creates or reuses each proposed Project and stages its source. New
Projects use **Manual** activation. Reused Projects must also have that policy.
Staging itself does not activate a revision.

Staging reuses the Project that holds a proposed Data Source directory,
whatever its key. If no Project holds the directory, staging creates one under
the proposed key, so any other Project holding that key blocks staging as
`project_key_taken`.

Staging records the identity of each uploaded module's Project it creates in
the migration run's journal, so the same or a later migration run can reuse it.
Any other Project holding the proposed key blocks staging as
`project_key_taken`.

Projects that earlier plugin versions staged for uploaded modules lack this
record. Inventory reports each one as `project_key_taken` when it proposes the
module again. Until cutover records the migration map, they also prevent
cutover, even when they have `valid` revisions.

If staging refuses the open run because of these findings, delete only the
reported Projects that its staging created, as [Before cutover](#before-cutover)
describes, then run staging again to create and record them.

If staging reports that cutover has begun, the `project_key_taken` findings for
these Projects need no action, because the remaining passes use the migration
map recorded at cutover. Do not delete Projects that serve migrated Scripts or
are otherwise still needed.

If a migration run staged by an earlier plugin version has reached `migrated`
with [retained](#clean-up-built-in-modules) uploaded modules whose Projects
migration staging has no record of creating, inventory reports those Projects
as `project_key_taken`. These findings block staging for any later migration.

Existing migrated Scripts remain unaffected. Keep their Projects and retained
modules. No action is needed unless another migration is required. There is
currently no supported recovery procedure for this case.

Repeating staging reuses the same Projects. Unchanged source and Script File
selection can reuse a revision. Changes can create another revision or add
declarations to an existing Project, so a repeated pass can still make changes.

Validation runs separately. Read each revision's verdict and errors rather than
treating the staging Job's completion as approval. See
[Activate a revision](data-sources.md#activate-a-revision).

A module that publishes no Script is staged as a helper without a Script File
declaration. Staging recognizes Scripts from executable built-in rows or
classes in the source. This also lets it select code already using the plugin
API.

Inventory warns about modules that appear to publish nothing. Check these
warnings: the module may be an intentional helper, or its Script may no longer
load. Correct the source and repeat inventory and staging before cutover.

## Enter cutover

**Cutover has no automatic rollback.** It captures references, records the
`cutover` state, then closes the parts of the built-in feature it controls.

The journal keeps the original permissions, Event Rules, migration map and
readable input from waiting runs. Retries preserve those records. Cutover stays
incomplete while a built-in Custom Script Job is still waiting or running after
the closures, and its warnings name each one. While cutover is incomplete,
capture adds unrecorded waiting runs, including new recurring occurrences.
Completed cutover steps are not repeated.

If the pass fails after entering `cutover`, resolve the reported problem and
select **Enter cutover** again. If its worker stopped instead, see
[Stale running Jobs](#stale-running-jobs). The state alone does not confirm
completion. A recorded capture can also prevent further staging even while the
state still reads `staging`. Migration passes that change data run one at a
time across workers.

Cutover affects four areas:

| Area | Effect |
|---|---|
| Permissions | Disables each captured Object Permission as a whole, including object types unrelated to Scripts. Repointing restores the unconstrained ones it can map. Shared Report coverage is affected too. |
| Event Rules | Disables captured rules. Rules whose action runs a Report are excluded. |
| Queued runs | Deletes captured waiting tasks and marks their Jobs failed, unless a worker has already started one. Records cancellation outcomes and warns when input or execution outcomes prevent automatic replay. |
| Synchronization | Removes synchronization registrations for the built-in Custom Script modules. |

Captured permissions and Event Rules are closed before any waiting run is
cancelled, and cancelling a run sends no Job-completion event. These changes do
not block every way to submit or change built-in Scripts. Superusers,
`DEFAULT_PERMISSIONS`, plain Django grants and already-authorized work can
remain unaffected. Do not resume submissions yet.

Cutover refuses if staging has not run, the migration state does not allow it,
built-in Custom Script Jobs are running or the worker check fails. Every mapped
Project must exist and either serve a revision or have a `valid` revision
available. An uploaded module's Project counts only if migration staging
created it for that module. A Data Source directory's Project counts only if
it holds that directory. A pending or invalid newest revision does not block a
Project that already has a usable one. A revision left `validating` by a
worker that stopped is validated again by the next staging pass once its
30-minute lease has expired.

This check reads revision state, not source storage. Missing files can still
make activation fail. Review activation results before repointing.

If a waiting run's RQ task is missing, migration cannot capture its input, and
the run keeps cutover incomplete. See
[Missing queue tasks](#missing-queue-tasks). Decimal and IP address values are
recorded as text that the replacement Script's form can read.

If any input cannot be recorded, including an uploaded file, migration warns
and skips the whole run rather than replaying incomplete input. Review the
warning and recreate the run manually with the required values.

## Activate staged Projects

**Activate Projects** runs after cutover and publishes the Script rows needed
for repointing. It records an outcome for each Project. One activation failure
does not stop the remaining Projects.

The pass activates each Project's latest accepted source when it is `valid`. A
Project already serving a revision keeps it when that source is not `valid`,
with its published rows repaired, and a Project serving nothing gets its newest
`valid` revision instead. It does not select `retired` revisions.

Check each outcome and active revision before repointing. Repeating activation
checks the Projects again and can make further changes.

A storage backend error is recorded as a fixed outcome instead of the error's
own text, which can name server paths. The server log keeps the original error
with its traceback under the `netbox.plugins.netbox_scripts.migration` logger.
A refused activation, such as for a missing or damaged stored revision, records
`could not be activated: check the server logs for details`, and the server
log keeps the original error as a warning under the same logger.

When the pass detects that a Project no longer exists, it records
`no longer exists, nothing to activate` as the outcome without logging
a warning or an error for the deletion. The summary counts only Projects that
still exist.

Cutover records the identity of each mapped Project, and activation and the
later passes use only those Projects. If a Project is deleted once the cutover
that records the map has checked it and another is created with its key,
migration treats the original Project as deleted and never uses the new one,
even when it publishes the same Scripts.
Activation leaves the new Project unchanged and records
`is not the Project the cutover recorded, so it was not activated` as its
outcome.

If the original Project is deleted before **Repoint references**, its
built-in Scripts keep their Job history. **Clean up** retains the modules
that hold this history.

Event Rules that still target these Scripts remain disabled and keep
**Repoint references** open until you repoint them at a Script or delete
them.

Maps recorded by earlier plugin versions identify Projects by key only and
continue to use the Project currently holding each key. If you intend a
replacement Project to receive the original Script's history and schedules,
recreate and activate it under the original key before repointing.

Completed reference steps do not run again. Recreating a Project later
may leave references that require manual attention during
[cleanup](#clean-up-built-in-modules).

Once `recreate_schedules` has completed, review the warnings and schedule
any missing runs you still need by hand. Check for existing recurring
runs before scheduling a replacement.

Verify reports the missing Project as serving no revision once activation
has recorded its key.

A pass that reaches its Job timeout stops there, and its Job ends as
**Errored**. Projects it finished before the timeout keep the changes it made,
but the pass records no outcomes, so check the active revisions before
repeating it. Each pass verifies the stored revision of every Project it
activates or repairs, so raise `RQ_DEFAULT_TIMEOUT` before repeating a pass
that ran out of time.

## Repoint references

**Repoint references** replays the journal in four steps.

| Step | What it moves |
|---|---|
| Event Rules | Replaces supported built-in action targets and source object types. A fully moved rule is re-enabled only if it was enabled when captured. |
| Permissions | Maps supported actions and object types. Mixed grants are split to preserve unrelated coverage. Constrained grants and unmappable actions are reported. |
| Job history | Associates finished Jobs of supported built-in Scripts with their replacement Scripts. Waiting and running Jobs stay on the built-in Script. Module-level history has no equivalent target. |
| Schedules | Recreates eligible captured runs against replacement Scripts. |

The activation pass must be recorded before repointing starts. Event Rules,
history and schedules also require every remaining mapped Project to serve a
revision. Permissions map object types rather than individual Scripts, so that
additional requirement does not apply to them.

Repointing does not move or edit files in a Data Source or its repository.

A supported, unconstrained permission naming only the built-in feature is
moved in place. A mixed one keeps its other object types and gains a sibling
named `<name> (Scripts)` that holds the plugin types. Both return to the
enabled state recorded at cutover.

Recreate constrained permissions manually. Neither copying nor dropping their
old constraints preserves the intended access. Check mixed grants too:
withdrawal affects the whole captured permission, including any unrelated
object types. A constrained or unsupported permission stays disabled in full,
unrelated object types included.

The reference pass warnings and the Verify Permissions check name each
permission by its ID as well as its name, since permissions can share a name.
The ID is the number in the permission's URL, and **Configure Table** adds an
**ID** column to the list under *Admin > Authentication > Permissions*.

A waiting or running Job of a built-in Script that has a replacement also
keeps the Job history step open, because its queued task still runs the
built-in Script. Let the run finish, or delete a waiting Job on the **Jobs**
page, then select **Repoint references** again. For a recurring run, see
[Recurring successors](#recurring-successors), and for one whose worker
stopped, see [Stale running Jobs](#stale-running-jobs).

If a pass ends **Errored** at its Job timeout, the schedules it already
recreated stay recorded, so the next pass continues with the rest. The Job
shows a fixed timeout message. The server log keeps the original timeout and
its full traceback, which can name server paths, under the
`netbox.plugins.netbox_scripts.jobs` logger.

### Schedule timing and ownership

Replay applies both checks below.

**Timing**

| Captured run | Replay behavior |
|---|---|
| Future schedule | Keeps its scheduled time. |
| Overdue recurrence | Becomes eligible to run immediately and keeps its interval. Its timing shifts. |
| Overdue one-shot schedule | Is skipped and reported for manual rescheduling. |
| Pending run without a scheduled time | Becomes eligible to run immediately. |

**Ownership**

| Owner | Replay behavior |
|---|---|
| Owner still active, permitted to run the Script and able to view the objects the run selects | Runs under that account. |
| Owner lacks run permission | Remains outstanding. Grant permission and retry the reference pass. |
| Owner can run the Script but cannot view an object the run selects | Is skipped. Recreate it with objects the owner can view, or have another authorized user schedule it. |
| Recorded owner was deleted after capture, or is deactivated | Is skipped. Recreate it under an appropriate account. |
| No owner recorded at capture | Remains ownerless. Migration does not assign a new owner. |

Replay preserves the captured commit setting. **Pending runs and overdue
recurrences can execute before cleanup and verification finish.** The worker
running the reference pass finishes that Job first, but replayed runs do not
wait for the maintenance window to end.

Runs recorded as already executing or executed are not automatically
recreated, and neither is a run whose Job was deleted before cutover could
confirm its cancellation, since it may have run. Review their outcome. Before
arranging a recurring schedule by hand, check
[Recurring successors](#recurring-successors). Re-entering cutover may already
have captured the next occurrence. A cancelled run found to have started or been
requeued is also held back. See
[Cancellation and replay limits](#cancellation-and-replay-limits) for the
limits of that check.

A reference step completes when no retryable work remains. A missing
replacement Script can leave it open. Once complete, the step returns its
recorded result rather than scanning for new references.

If a schedule cannot be recreated due to a storage, cache or host I/O
failure, or an unexpected error while preparing or validating its run form,
the warning gives a fixed reason instead of the error's own text, which can
name server paths, and the step remains open for retry. The original exception
and its traceback are recorded in the server log under the
`netbox.plugins.netbox_scripts.migration` logger. A missing or damaged stored
revision keeps its own message.

**Permanently skipped** means migration will not retry the item, not that you
cannot resolve it manually. Examples include classes absent from the captured
map, module-level references, constrained permissions, overdue one-shot runs,
invalid input, selected objects the owner cannot view, runs whose Job was
deleted before cutover could confirm their cancellation, input the cutover
could not record and deleted or deactivated recorded owners. Review the
warnings separately. These items do not all keep migration open.

Retained built-in rows may lose their pages when NetBox removes the feature.
Export or reconcile history you need before that upgrade. Retaining rows does
not guarantee they will remain accessible.

## Clean up built-in modules

**Clean up** removes built-in modules and their source files. It runs only after
all four reference steps have completed. Deleting a built-in Script can also
delete its attached Job history, so check the reference results first.

Cleanup considers mapped modules individually. It leaves unmapped modules
alone and does not delete a mapped module while its replacement Project is
present but serves no revision.

The results distinguish two kinds of retained work.

**Retained** modules do not keep migration open. They hold module-level Job
history, history for classes no longer published by their source, or history
for Scripts whose replacement Project was deleted. There is no replacement
identity for that history. Keep it unless you have made a separate retention
decision.

**Blocked** modules keep migration open. They have waiting or running built-in
Jobs, unresolved or retired replacement Scripts, remaining Job history,
remaining Event Rule references or replacement Projects without an active
revision. A module with waiting or running built-in Jobs is blocked, even when
it also holds retained history. Follow the reported reason: correct the source,
activate the required revision or resolve the reference, then retry.

Completed reference steps do not scan again, so repeating
**Repoint references** cannot resolve a remaining reference. Resolve it by hand:

- **Job history:** neither the **Jobs** page nor the REST API can move a Job to
  another Script. Keep the module while you need that history, or delete those
  Jobs on the **Jobs** page and select **Clean up** again. Do not delete history
  solely to clear a blocker.
- **Waiting or running Jobs:** check a Job's state before deleting it.
  NetBox does not start a deleted Job, but a worker can start a waiting one
  before it is deleted. For a recurring one, follow
  [Recurring successors](#recurring-successors) first. Deleting a running Job
  does not stop it, so let it finish. If its worker stopped, confirm that
  execution has stopped and check what it changed, as
  [Stale running Jobs](#stale-running-jobs) describes, then delete it on the
  **Jobs** page and select **Clean up** again.
- **Event Rules:** repoint the rule at a Script, or delete it, then select
  **Clean up** again.

The run reaches `migrated` when cleanup has no blocking work left. Each
retained module is named by the cleanup Job that first left it in place, and on
the migration run's page. Verification is useful afterwards, but does not
replace that detailed retention record.

## Finish the migration

1. **Restart every web and worker process.** Processes can retain imported
   built-in modules after their rows and files are removed.
2. **Run Verify and review the results.** Check warnings, manually recreated
   permissions, retained history and schedule outcomes before ending the
   maintenance window.
3. **Resume normal operation.** Re-enable submissions and restore your normal
   worker arrangement when the handover has been checked.

Replayed automation may already have run by this point. Verification does not
pause it or reverse its effects.

### What migration does not guarantee

**Disabling the plugin does not reverse migration.** Permission changes,
reference updates, removed synchronization registrations and module deletions
persist. Some modules remain for their history. Removing the plugin restores
none of the original database or storage state.

Someone who can manage Object Permissions can grant `extras.add_scriptmodule`
again, allowing new built-in Custom Scripts to be uploaded. Migration does
not permanently disable that feature.

**One worker prevents a second worker from executing alongside cutover, not
all duplicate execution.** Runs can start between an interrupted pass and its
retry, and a requeued run can execute after its cancellation. Check existing
work before retrying. See [Cancellation and replay limits](#cancellation-and-replay-limits).

Replay uses recorded cancellation outcomes and each Job's state when the
reference pass runs. It is not exactly once: a cancelled run requeued after that
check, or one that ran after a requeue and whose Job row is missing at that
check, is not detected.
Keep the maintenance window and review results even when cutover reports
completion.

## Recovery

### Before cutover

You can stop without closing the built-in feature. Remove only Projects and
revisions created by your trial migration. Staging results record `created` and
`revision_created` for each successful Project result. Since later passes
report reused Projects and revisions as `false`, check the results of every
staging Job in the run.

Staging can change an existing Project's declarations or accepted source.
Compare reused Projects with their pre-migration state rather than deleting
everything in the report. Removing staged content does not reset the journal.

### After cutover

There is no automatic rollback. A run in `cutover` may still have an unfinished
cutover step. Resolve the reported problem and use **Enter cutover** again to
resume it. Do not restart staging merely because a pass failed.

The journal supports retries of unfinished work, but cannot recreate every
captured run. Review missing queue tasks, unsupported input, invalid forms,
ownership changes and permanent skips manually.

To reverse the installation, restore a consistent pre-cutover database and both
source stores with the matching software versions. **This does not restore the
queue or undo changes to devices and other external systems.**

Before restoring, stop execution against the installation. Review built-in and
replacement plugin tasks before restarting workers. Restoring the database
does not remove newer Redis tasks. Restoring Redis without checking its contents
can replay unrelated or already-executed work.

A pre-cutover database backup does not include the journal captured later.
After a restore, use your separate record of pending runs to recreate required
work. Check what actually executed before submitting replacements.

Cleanup records completion before its Job finishes. If the worker stops after
that point, the Migration page still offers **Verify**.

If the migration state, journal and Job result disagree after another
interruption, preserve them for investigation. Do not start another migration
or advance the state manually just to make the page appear complete.

### Stale running Jobs

NetBox does not finish a Job whose execution process stops unexpectedly, so the
Job keeps showing **Running**.

**A migration pass Job** that shows **Running** keeps its pass from starting
again, except for **Run inventory** and **Verify**, which can be run again
regardless. The Migration page names each such Job you can view. Running Jobs
you cannot view hold the pass back too, and clearing them needs someone who can
view and delete them. Confirm that execution has stopped as in step 1 below,
then delete each Job it names on the **Jobs** page. Deleting needs permission
to delete Jobs and does not stop execution. Start the pass again as you would
after a failed pass. A stopped pass saves no log on its Job, and the new pass
can show **Running** while it waits for the database to end the stopped
worker's session.

**A built-in Custom Script Job** blocks cutover. Select **Enter cutover**
first, so that the refusal names the affected Jobs and records any that the
migration had already captured.

1. **Confirm that execution has stopped.** Under
   *Admin > System > Background Tasks*, every worker's **State** has to be
   **Idle**. If one is not, wait until it is, or confirm on the worker host that
   no process is still executing this Job. For a run started with
   `manage.py runscript`, confirm that the command has exited. Elapsed time and
   worker start times do not prove that a run stopped.
2. **Check what the Script changed.** A stopped run saves no log or output on
   its Job. Uncommitted database changes are rolled back, but committed changes
   and effects on external systems remain, so check the affected systems.
3. **Delete only a Job named in the latest refusal**, on the **Jobs** page.
   This needs permission to delete Jobs, and it does not stop execution.
4. **Select Enter cutover again.**

The reference pass does not recreate a run cleared this way. If cutover had
already captured it, entering cutover again records it as executed.

After cutover completes, leave stale built-in Script Jobs in place until the
migration run's **Completed steps** include `recreate_schedules`. Deleting a
Job that cutover cancelled before then can let **Repoint references** recreate
the run. A stale Job of a Script that has a replacement also holds that pass's
Job history step open. Once `recreate_schedules` is listed, follow steps 1 and
2, delete the Job on the **Jobs** page by the ID that Verify's Jobs check
names, and select **Repoint references** again. The **State** badge on the
Migration page opens the run's page.

For a recurring run, follow [Recurring successors](#recurring-successors)
before scheduling a replacement by hand.

### Missing queue tasks

A waiting built-in Custom Script Job whose RQ task is missing keeps cutover
incomplete, because the task holds the run's input. NetBox saves a Job before it
queues the task, so a missing task can still be on its way.

1. **Confirm that nothing can still queue or run a Job.** New submissions must
   be stopped, and under *Admin > System > Background Tasks* every worker's
   **State** has to be **Idle**. An Idle worker does not prove that a web or API
   request has finished queueing its task, so also make sure none is still
   running, for example by restarting the NetBox web service. Elapsed time
   proves neither.
2. **Select Enter cutover again.** A task that has arrived by then is captured,
   and cutover cancels its Job, which then shows **Failed**.
3. **Delete only a Job that still shows Pending or Scheduled and whose task a
   warning reports as not in the queue**, on the **Jobs** page. NetBox keeps no
   change record of a Job, so first note its Script, scheduled time, interval
   and owner. Deleting needs permission to delete Jobs. Leave a Job that shows
   **Failed** in place until **Repoint references** has completed, since that
   pass checks its row for a start or a requeue before recreating the run.
4. **Select Enter cutover again.**

Migration never captured a deleted Job's input, so the reference pass cannot
recreate it. Schedule it against the replacement Script after the migration if
it is still needed.

## Verify the migration

**Verify** normally reports five checks, each with a level, message and evidence
source. The overall status is the highest level reported. If no migration run
exists, the report says there is nothing to verify.

The Migration page shows that status as the **Verification result**, apart
from the Job's own status. A **Completed** Job means the checks ran, not that
the migration passed. Any other Job status, or a Job that recorded no report,
shows **No result available**. A verification queued before the open
migration run started also shows **No result available**. Once the latest
run reaches `migrated`, the same applies to one queued before then. Such a
report may describe an earlier state, so run **Verify** again for a current
result. If you cannot view the latest verification Job, its row reads
**Not visible to you** and no **Verification result** row appears.

| Check | What it examines |
|---|---|
| Modules | Recorded Projects, their active revisions and unmapped built-in modules. |
| Scripts | Replacement identities and retirement state. After built-in modules are gone, it checks publication in the migrated Projects instead. |
| Event Rules | Remaining built-in references and captured rules still disabled. |
| Permissions | Remaining built-in grants, including those left for manual recreation. |
| Jobs | Remaining built-in Jobs, recorded recreations, failed replacement Jobs and task presence for recorded replacements still waiting. |

Warnings can mean a step has not run or manual work remains, such as recreating
constrained permissions or reviewing retained history. Read each message rather
than treating warnings as harmless.

Once cutover has completed, Jobs that still reference the built-in feature
produce a **blocking** result if they are **Pending**, **Scheduled** or
**Running**, even before Job history has been repointed. They may still execute
built-in Custom Scripts. Review the listed Jobs before scheduling replacement
runs. See [Recurring successors](#recurring-successors) and
[Stale running Jobs](#stale-running-jobs). Finished Jobs left on the built-in
feature produce a warning.

A replacement Job recorded by migration produces a **blocking** result if it
is still waiting but has no RQ task. Repeating the reference pass does not repair
its completed recreation record. Investigate the missing task and recreate the
required run manually.

The Jobs check names each schedule it reports by the ID of the Job that
cutover captured, as the cutover and reference pass warnings do, and adds the
ID of its replacement Job where one was recorded. Both are the IDs the
**Jobs** page shows in its **ID** column, while those Jobs still exist.

An unreachable queue produces a warning, not a report of lost tasks. Task
checks also wait until the reference pass finishes. If a stopped worker left
that pass's Job **Running**, see [Stale running Jobs](#stale-running-jobs). Run
verification again once the queue is reachable and repointing is complete.

Job records may be removed after execution by retention cleanup. A missing ID
alone does not prove a recurrence was lost. Verification reads records, the
journal and the queue. It does not run Scripts, check stored source files,
trace every recurring occurrence or confirm external actions. Use Job history
and your operational checks alongside the report.

## Limitations

| Area | Status |
|---|---|
| A complete write fence | Not provided. Keep a maintenance window and control submissions. See [Enter cutover](#enter-cutover). |
| Choosing a different grouping | No migration grouping selector is provided. Arrange the source layout before staging and cutover. |
| Reversing a cutover automatically | Not provided. See [Recovery](#recovery). |
