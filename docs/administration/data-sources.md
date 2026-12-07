# Data Source Projects

Connect a Project to one directory in a NetBox Data Source, or to the whole
source. Synchronization copies that tree into revisions. You choose which Python
files are selected for Script discovery.

## Connect a Data Source directory

Open *Scripts > Projects*, choose **Add**, and select `Data source` as the source
type. This reveals the source and path fields.

| Field | Meaning |
|---|---|
| Data source | The NetBox Data Source holding the files. |
| Data path | The directory whose contents form the Project's source. Leave it empty for the whole Data Source. |
| Activation policy | Whether valid revisions activate automatically or wait for an operator. |

Use a directory path relative to the Data Source root, without a leading slash
or traversal segments, or leave it empty to use the whole source. Paths are
matched by segment, so `automation/netbox` does not include
`automation/netbox-old`.

Projects on the same Data Source must have separate, non-overlapping
directories. They cannot use the same directory or contain one another's
directories. A Project at the Data Source root contains every other path, so it
must be the only Project on that source.

Before its first synchronization, a new Project has no source. You can still
choose **Select Script Files**, because candidates come from the Data Source's
file inventory.

## What a synchronization does

After a Data Source synchronizes, each Project reconciles its whole directory
in a background Job. This requires an RQ worker. A failure in one Project does not
affect the other Projects or the Data Source.

Reconciliation stages the complete directory, not just changed files. Deleted
files are absent from the next snapshot. Templates, data and other non-Python
files are included alongside source modules.

A Project at the Data Source root includes files such as a README and
documentation. Changes to included files can create a revision and queue
validation. Add patterns to the Data Source's ignore rules to leave such files
out. The whole tree counts toward the
[size and file count limits](configuration.md#settings).

When the directory and Script File selection are unchanged, the existing revision
is reused. It may still be validated or activated, depending on its status and the
Project's activation settings.

Compiled Python files, native extension modules and `__pycache__` directories
are skipped. Other violations of the
[source path policy](configuration.md#source-path-policy) produce an `invalid`
revision naming the affected paths. The active revision stays in service.

Scripts in an active revision containing native extensions cannot run until a
compliant revision is activated. Synchronize the Data Source or select
**Reconcile Source** to stage a new revision.

## Select Script Files

A new Python file becomes a **candidate**. Choose **Select Script Files** on the
Project's page, select the file and save to declare it as a file used for
discovery. Synchronization does not change your selection. Selected files can
still import undeclared helpers, as described
in [Authoring](../user-guide/authoring.md#publishing-scripts-from-a-project).

When the source contains exactly one importable module, the form selects it by
default. The default alone creates no declaration and publishes no Script. Save
the form to confirm it. Clearing that selection and saving writes no declaration,
so the default appears again the next time you open the form.

Each revision freezes the enabled Script File declarations. Saving a changed
selection applies it to the source the Project already holds, creating or reusing
a revision for that content and selection. Validation and any policy-driven
activation run in the background. **Source state** on the Project's page reports
that work is in progress.

An unchanged selection stages and queues nothing.

Use **Reconcile Source** when you also need to stage the directory from the
Data Source's current inventory.

## Reconciling on demand

Choose **Reconcile Source** to rebuild a Project without waiting for another
synchronization. Use it after creating a Project between synchronizations, or when
you need its selection applied to the current source inventory.

Reconciliation does not synchronize the Data Source. To fetch newer files,
synchronize the Data Source from its own page first. Wait for its
Synchronization Job to complete successfully before reconciling.

This action requires the Project's `reconcile` permission, separately from
`change`. See [Permissions](permissions.md).

Over REST, `POST /api/plugins/netbox-scripts/projects/<id>/reconcile/` queues
the same Job and returns it. The plugin schedules no synchronization of its
own. Use the Data Source's sync interval, its page or NetBox's REST API.

A pipeline deploying a Data Source Project:

1. Pushes to the repository behind the Data Source.
2. Synchronizes it with `POST /api/core/data-sources/<id>/sync/`, which
   requires NetBox's `core.sync_datasource`. The response is the Data Source
   rather than its Job, so the pipeline finds its Synchronization Job at
   `/api/core/jobs/?object_type=core.datasource&object_id=<id>`, narrowed with
   `user=<token user>&created__after=<request time>`. Overlapping
   synchronizations by the same user match the same query, so pipeline runs
   that share a user take turns synchronizing the Data Source, and a run stops
   unless exactly one Job matches. It polls that Job at `/api/core/jobs/<id>/`
   until its `status.value` is `completed`, and stops on `failed` or
   `errored`. The Data Source's own `status` returns to `queued` when a
   recurring synchronization schedules its next run, so it is no signal to
   wait for. A successful synchronization queues each Project's
   reconciliation.
3. Reconciles the Project over REST, which returns a Job to follow. It polls
   that Job at `/api/core/jobs/<id>/` until its `status.value` is
   `completed`, and stops on `failed` or `errored`, reporting the reason from
   the Job's `log_entries`. A completed Job's `data.revision_id` names the
   revision it staged. If it is missing, for example because the Job found
   its Project deleted, the pipeline stops.
4. Polls that revision for its verdict and activates it, as described for
   [uploads](uploading.md#over-rest).

Give each poll a timeout, and stop the deployment when one expires.
Synchronization, reconciliation and validation run as background Jobs, which
need a running RQ worker. A timeout cancels none of them. Before you retry,
check the relevant Job and its log on the **Jobs** page, the queues and workers
under *Admin > System > Background Tasks* and, where one exists, the revision.

## When a selected script file disappears

Deleting a selected Script File from the source makes the next revision invalid.
The revision's selection still names that path, so validation cannot import it
and reports the missing file.

The previous active revision stays in service. Check **Source state** and the
**Revisions** tab for the failure details. **Select Script Files** reports the
deleted path as missing from the source.

If the file was removed intentionally, deselect it and reconcile again.

## Activate a revision

The activation policy applies after validation, just as it does for uploaded source.

| Policy | Behaviour |
|---|---|
| Automatic if valid | Reconciliation activates the revision after a `valid` verdict. |
| Manual | The revision remains `valid` until an operator chooses **Activate**. |

Activation verifies stored content again before changing the active revision.
The previous active revision is retired in the same step.

## Reverting the source

Returning to previous source with the same Script File selection reuses its
revision. If it already holds a successful validation result, it can be activated
without repeating validation. An automatic policy can put it back into service.
Under Manual policy, choose **Activate** on the Project's page, which offers the
reused revision, or activate it from the **Revisions** tab.

Retired revisions keep their content, so you can return to a known-good version
without rebuilding it. Other reused revisions may still need processing, as
described in [What a synchronization does](#what-a-synchronization-does).

## Limitations

| Area | Status |
|---|---|
| A manifest in the repository declaring its own script files | Script File selection is configured on the Project in NetBox. |
| Declared pip requirements | Revision requirements are not read or installed. |
| Reconciling one file at a time | Not planned. A revision holds the whole source tree. |
| Driving a Data Source's synchronization from a Project | Not planned. Synchronize the Data Source itself. |
