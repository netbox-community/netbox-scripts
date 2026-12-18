# NetBox internals this plugin depends on

This reference records the NetBox integration points and supporting runtime
dependencies the plugin relies on. Use it to locate affected code when upgrading
NetBox. Interfaces outside NetBox's documented plugin API may change without
warning.

The table also includes Django and third-party dependencies, plus documented
interfaces whose behavior matters to the integration. It is a dependency ledger,
not a list of unsupported APIs alone.

## Dependency ledger

| Symbol | Where we use it | What it gives us |
|---|---|---|
| `netbox.registry.registry['request_processors']` | `execution/context.py` | Applies the registered request context managers around Script execution. They exit after a committed run's transaction, so `execution/context.py` raises a failure there as `PostCommitError`. This assumes `_execute()` committed successfully. `_call()` fails a run whose transaction would roll back on exit instead. An enclosing processor transaction, or a Script that ends its transaction with its own SQL, can still invalidate that assumption. |
| `netbox.context_managers.event_tracking` | `execution/context.py` | Provides change attribution and event queuing, and attempts to flush events when the context body completes normally. Skipped for dry runs. |
| `netbox.context.current_request` | `execution/context.py`, `forms/model_forms/projects.py`, `forms/model_forms/scripts.py` | Preserves and restores the request context after successful, failed or nested runs. Gives the Project and Script File forms their acting user without storing the request on the instance, which each queued event passes to `EVENTS_PIPELINE` consumers that may pickle it. |
| `core.signals.clear_events` | `execution/context.py` | Discards pending events when a run is abandoned. |
| `django.db.router.db_for_write` on a change-logged core model | `execution/context.py` | Resolves the database for change-logged writes, including branch routing. `execution/context.py` checks its probe model with NetBox Branching first, so a model that stopped being branch-aware is reported rather than read as the default alias. |
| `django.db.transaction.get_rollback` and `psycopg.ConnectionInfo.transaction_status` | `execution/context.py` | Detects, before a run's transaction blocks exit, a transaction that would roll back instead of committing. Django leaves a block marked for rollback without raising, and PostgreSQL turns the commit of a failed transaction into a rollback that psycopg does not report as an error. |
| `utilities.exceptions.AbortScript` | `execution/context.py` | Handles the abort raised by unchanged built-in Custom Scripts alongside the plugin's own abort. Documented for Script authors, not plugins, and expected to leave with the built-in feature at v5.0. |
| `utilities.request.copy_safe_request` | `views/scripts.py`, `api/views.py` | Copies the request for a worker and strips sensitive headers. The copy must be picklable. |
| `utilities.request.NetBoxFakeRequest` | `execution/context.py` | Builds the request that attributes a run no HTTP request started, for `runcustomscript` and for a Script run with an owner and no request, other than an Event Rule's. It carries every attribute `copy_safe_request()` reads, since NetBox copies it when the run's changes fire Event Rules. |
| `utilities.querydict.normalize_querydict` | `views/scripts.py` | Preserves repeated query parameters when prefilling the Script run form, while keeping single values as scalars. |
| `utilities.forms.restrict_form_fields` | `views/scripts.py`, `api/views.py`, `migration/references.py` | Limits a run form's object variables to objects the requesting user, or a replayed schedule's owner, can view, constraints included, before it renders or validates. |
| `utilities.htmx.htmx_partial` | `views/scripts.py` | Applies the test `ObjectListView` uses to render only its table, so partial updates such as a dashboard widget's keep the table for a user who prefers the grouped Scripts list. |
| `users.models.UserConfig.set` | `views/scripts.py` | Saves the Scripts list view a request asks for, as NetBox saves a table's sort. NetBox documents reading a plugin preference with `get()`, not writing one. In maintenance mode the change is not committed, so the choice applies to that request only. NetBox v4.7.6 and later skip such a save themselves. |
| `netbox.config.get_config` | `views/scripts.py` | Reads `MAINTENANCE_MODE`, so switching the Scripts list view writes nothing while the database is read-only, which NetBox v4.7.5 would otherwise attempt and refuse. |
| `utilities.tables.register_table_column` and `core.tables.JobTable` | `__init__.py`, `tables/scripts.py` | Adds the optional Script Inputs column to NetBox's Jobs tables. NetBox keeps one column choice per table class, so the choice applies to every Jobs table, and copies a registered column into each table it builds, so the column's read serves one rendering. Both Jobs views defer `Job.data`, so the column reads the summaries of the page it renders in one query. |
| `django_tables2.Table.paginated_rows` | `tables/scripts.py` | Gives the Script Inputs column the records of the page being rendered, or of the whole table when it is not paginated, through the rows' `data`. |
| `core.views.JobView` | `template_content.py` | Shows the Inputs card in the left column of a Script run's Job page through its layout's `left_page` plugin content. NetBox also renders `left_page` on the Job's Log tab, so the card checks for the Job page's view name, `core:job`. |
| `netbox.views.generic.ObjectJobsView` | `templates/netbox_scripts/netboxscript.html` | Renders a Script's Jobs tab on the Script's own template and passes its `JobTable` as `table`, which the template's Configure Table control and modal read. NetBox's Jobs tab has no table configuration of its own, so a release that adds one makes the plugin's control redundant. |
| `netbox.tables.columns.ActionsColumn.render` | `templates/netbox_scripts/inc/grouped_scripts.html` | Renders the grouped Scripts list's row actions. It reads the request, and with it the user and the return URL, from the context `render_table` attaches to the table, so the grouped rows are rendered through that tag. The Run button also uses that context for its permission check. |
| `core.tables.JobLogEntryTable` | `views/scripts.py` | Renders Job log entries using NetBox's native table, including severity badges and escaped messages. The table remains unconfigured to preserve recorded order and avoid sharing the Script log's pagination and sorting preferences. |
| `netbox.api.viewsets.mixins.discard_events_on_rollback` | `api/views.py` | Discards request events when a declaration-writing API action rolls back. Never used for disposable-write permission probes. |
| `netbox.api.viewsets.NetBoxModelViewSet.update`, `perform_bulk_update`, `perform_update` and `perform_destroy` | `api/views.py` | The lock-order mixin wraps `update()` and `perform_bulk_update()`, which contain the write transaction and its row locks on every supported release, so every affected Project lock is taken first and held until that transaction has ended. A single update finds its Project with the lookup NetBox's `lock_object()` makes. A delete takes the lock in `perform_destroy()`, before its conditional row lock, and a bulk delete calls that hook once per object inside its batch transaction. A Script File update gates and queues its Project's refresh in `perform_update()`, which bulk updates call once per object. The canary checks that the hooks exist, and `tests/api/test_locking.py` checks the order. |
| `netbox.api.viewsets.mixins.BulkUpdateModelMixin.get_bulk_update_queryset` | `api/views.py` | Orders Script bulk updates by primary key to match synchronization. NetBox v4.7.4 and later also lock the whole batch in that order before saving. |
| `netbox.api.viewsets.mixins.BulkDestroyModelMixin.get_bulk_destroy_queryset` | `api/views.py` | Orders Project bulk deletes by name and primary key, the REST mixin's lock order. NetBox deletes the batch in that order inside one transaction, which holds each deleted Project's write lock until it ends. |
| `utilities.exceptions.PermissionsViolation` | `projects/permissions.py`, `api/views.py` | Rejects child writes outside the user's object-permission scope through NetBox's enclosing rollback path. |
| `utilities.exceptions.AbortRequest` | `models/projects.py`, `forms/model_forms/projects.py`, `migration/staging.py` | Refuses a form or model save. REST returns 400, and the UI displays the message on the form. Documented in `docs/plugins/development/exceptions.md` and handled by `NetBoxModelViewSet.dispatch`, `ObjectEditView.post` and both bulk views. Migration staging reads its `message` to report a refused Project. |
| `netbox.views.generic.BulkDeleteView.post` | `views/projects.py` | Deletes the selected Projects one `delete()` call at a time, in the order of the view's queryset and inside one transaction. The queryset orders them by name and primary key, so their write locks follow the REST mixin's lock order and are held until the batch ends. |
| `netbox.views.generic.BulkEditView.pre_save_operations` | `views/projects.py` | Runs the source-field permission check before each save in NetBox's bulk-edit transaction. The check reads the undocumented `_nullify` list used by **Set null**. |
| `netbox.views.generic.BulkEditView._update_objects` | `views/projects.py` | Acquires every selected Project's write lock in the REST mixin's lock order before NetBox loads the objects to update. Relies on NetBox's enclosing bulk-edit transaction to retain those locks through commit or rollback. The canary checks hook availability, and the view and locking tests cover read ordering and lock lifetime. |
| `netbox.views.generic.BulkEditView.get_queryset` | `views/scripts.py` | Uses primary-key order when applying a Script bulk edit. Checks `_apply`, the undocumented name of the Apply button, to preserve the initial confirmation page's default order. |
| `netbox.views.generic.BulkImportView.create_and_update_objects` | `views/projects.py` | Acquires the write lock of every Project the import updates and the user may change, in the REST mixin's lock order, before NetBox loads the objects to update. Relies on NetBox's enclosing bulk-import transaction to retain those locks through commit or rollback. It derives the ids with NetBox's own `int(record['id'])` expression over `form.cleaned_data['data']`, which NetBox reads again afterwards. The canary checks hook availability, and the view and locking tests cover read ordering and lock lifetime. |
| `netbox.views.generic.ObjectEditView.htmx_template_name`, `template_name` and `post` | `views/projects.py` | Renders the Script File selection as a modal: `htmx_template_name` answers an htmx GET and `template_name` a refused htmx POST. The view turns a saved one's `HX-Location` into `HX-Redirect`, reloading the page the modal was opened from. |
| `netbox.forms.mixins.CustomFieldsMixin._get_custom_fields` | `forms/model_forms/projects.py` | Leaves the Script File selection form without custom fields, since it never saves the Project and would discard their input. NetBox's import and filter forms override it the same way. |
| `django.forms.models.BaseModelForm._post_clean` | `forms/model_forms/projects.py` | Skips the Project's model validation in the Script File selection form, which never saves the Project, so a required custom field the Project lacks cannot refuse a selection. NetBox's override, skipped with it, only collects many-to-many values for the form save this one replaces. |
| `netbox.object_actions.ObjectAction.get_url_params` | `templates/netbox_scripts/buttons/select_script_files.html` | Builds the query NetBox renders into each action button, which the Select Script Files button appends to its `hx-get`. On a child tab it holds the tab as `return_url`, and the modal posts back to the URL it was loaded from, so a save reloads that tab. Without it a save reloads the Project page. |
| `utilities.data.normalize_update_fields` | `models/projects.py` | Converts `update_fields` to a frozenset in the forwarded save arguments. Membership checks then cannot exhaust a one-shot iterable before the save. NetBox uses the same pattern. |
| `utilities.rqworker.get_queue_for_model` | `api/views.py`, `jobs/scripts.py`, `migration/cutover.py`, `migration/verification.py` | Selects queues for worker checks and enqueueing. Provides the fallback for Jobs without a recorded queue name. |
| `rq.utils.parse_timeout` | `runtime/introspection.py` | Parses the author's `job_timeout` using RQ's own grammar, including strings such as `"30m"`. |
| `rq.exceptions.ShutDownImminentException` | `jobs/projects.py` | Propagates the shutdown that RQ's `HerokuWorker` raises inside a running Job rather than classifying it as a content failure. Interrupted validation releases its lease without a permanent verdict. |
| `rq.exceptions.TimeoutFormatError` | `runtime/introspection.py` | Converts an invalid RQ timeout string into a Script metadata error. |
| `rq.timeouts.JobTimeoutException` | `execution/context.py`, `jobs/migration.py`, `jobs/projects.py`, `jobs/scripts.py`, `migration/references.py`, `projects/validation.py`, `storage/store.py` | Propagates the worker deadline rather than classifying it as a content, storage or per-schedule failure. Timed-out validation releases its lease without a permanent verdict, and timed-out schedule replay interrupts the reference pass. |
| `utilities.rqworker.any_workers_for_queue` | `api/views.py` | Checks whether the selected queue has a worker before accepting a REST run. |
| `utilities.rqworker.get_all_workers` | `migration/cutover.py` | Lists registered workers by name. Cutover requires acknowledgement when more than one is registered. This check does not prevent later worker startup or scheduler activity. |
| `drf_spectacular.drainage.GENERATOR_STATS` | `tests/api/test_schema.py` | Suppresses whole-API schema warnings while tests inspect the plugin's operations. NetBox's tests use the same import. |
| `utilities.exceptions.RQWorkerNotRunningException` | `api/views.py` | Returns 503 when no worker is available, matching NetBox's run endpoint. |
| `netbox.api.authentication.TokenPermissions` | `api/views.py` | Provides the base permission class for the REST run, upload, reconcile, validate and activate actions, where POST requires each action's own permission rather than `add`. |
| `core.models.DataSource.sync` | `projects/ingestion.py` | Applies each synchronization in one transaction, under a per-source advisory lock taken before the existing files are read, from NetBox v4.7.4. Reconciliation reads a directory's paths and contents in one query, so each reconciled revision holds one complete synchronization. |
| `extras.models.ScriptModule` and its manager | `migration/source.py` | Reads built-in modules through a `ManagedFile` proxy whose manager includes both `scripts` and `reports` roots. |
| `extras.models.Script` through `module.scripts` and its manager | `migration/source.py` | Reads the classes published by built-in modules and distinguishes Report-owned classes by the module file root. |
| `core.models.ManagedFile` fields `file_root`, `file_path`, `data_path`, `data_source` | `migration/source.py` | Locates stored source and its Data Source path. NetBox marks `ManagedFile` as `_netbox_private`. |
| `core.choices.ManagedFileRootPathChoices.SCRIPTS` and `.REPORTS` | `migration/source.py` | Separates Custom Scripts from Reports. Source reads select `SCRIPTS`, reference reads exclude Report-owned targets, and inventory counts excluded Report modules. |
| `extras.models.mixins.PythonModuleMixin.python_name` | `migration/source.py` | Provides a label: the filename stem, or the parent directory for `__init__.py`. It is not an importable dotted path. |
| `storages['scripts']` | `migration/source.py` | Opens built-in module source by `file_path`, matching the built-in loader. |
| `extras.models.EventRule.action_object_type` | `migration/source.py` | Counts Event Rules whose action needs repointing. |
| `users.models.ObjectPermission.object_types` | `migration/source.py` | Counts permissions referring to the built-in models. |
| `core.models.Job.object_type` | `migration/source.py` | Counts associated Job history, including scheduled and recurring work. |
| `extras.models.ScriptModule.jobs` and `.event_rules` | `migration/source.py` | Identifies history and Event Rules that module deletion would also remove. Both are `GenericRelation`s, so Django's deletion collector cascades to those rows. |
| `users.models.ObjectPermission.enabled` | `migration/cutover.py` | Disables captured Object Permission grants on the built-in feature. This is not an installation-wide write fence. |
| `extras.models.EventRule.enabled` | `migration/cutover.py`, `migration/references.py` | Disables captured rules during handover and restores eligible rules after repointing their action and source types. |
| `core.models.Job.terminate` and `extras.models.Notification.get_object_repr` | `migration/cutover.py` | `terminate()` is mirrored rather than called. Cancellation fails a waiting Job with a conditional update, because `terminate()` saves the whole row and would overwrite a start by a worker that took the task first. The guarded update and the owner notification commit together, refreshing any existing notice with the failure outcome, completion time, display text and unread state. |
| `django_rq.get_queue` and `rq.job.Job.fetch` / `.delete` | `migration/cutover.py`, `migration/verification.py` | Captures input from the RQ task, since `Job.enqueue()` does not store it on the Job row, then deletes the task. The scheduler can re-enqueue a due task fetched before deletion. Verify checks that a recorded replacement still waiting has its task. |
| `core.models.Job.start` | `migration/references.py` | Starts only a pending or scheduled Job with no recorded start, from NetBox v4.7.5. A task fetched before cancellation cannot run the Job the cancellation failed, so the reference pass considers a cancelled run for replay while its Job is still failed with no recorded start. Requeue and Enqueue return a Job to pending and clear its start, which the pass holds back. |
| `netbox.jobs.JobRunner.handle` | `jobs/scripts.py`, `migration/cutover.py` | Attempts to queue a recurring Job's next occurrence before marking the Job finished, from NetBox v4.7.5. Cutover completes only when no built-in Custom Script Job is waiting or running after its last closure, and a run that reads finished has already queued any successor. The Script runner overrides `handle()` to refresh the queued Job's owner before delegating execution to NetBox and to detect deleted owners. |
| `netbox.jobs.JobRunner._reschedule` | `jobs/scripts.py` | Queues a recurring Job's next occurrence through the runner's `enqueue()` with the keyword arguments `handle()` received, which carry the run's input summary and its notification inheritance to each successor. The `owner_deleted` flag is forwarded through the same keyword arguments, allowing `enqueue()` to reject the next occurrence. |
| `netbox.registry.registry['system_jobs']` | `jobs/scripts.py` | Resolves an immediate Script run's system job classification when no explicit override is supplied, as `JobRunner.enqueue()` does for a queued run. Used on NetBox v4.8 and later. |
| `rq.exceptions.NoSuchJobError` | `migration/cutover.py` | Handles a missing RQ task. Capture warns and leaves the Job waiting, which keeps cutover incomplete, because `Job.enqueue()` saves the row before `on_commit()` queues the task. Cancellation treats the task as already deleted. |
| `netaddr.IPAddress` and `.IPNetwork` | `migration/cutover.py` | The values an IP address or network variable cleans to, recorded as text the replacement's form field parses back. `netaddr` arrives with NetBox, which the plugin relies on without declaring. |
| `core.models.AutoSyncRecord` | `migration/cutover.py` | Removes built-in synchronization registrations. These use the **concrete** `ManagedFile` content type, unlike Job and Event Rule references to the proxy. |
| `extras.models.EventRule.action_type`, `.action_object_type`, `.action_object_id`, `.object_types` | `migration/references.py` | Repoints actions and source types to replacement Scripts. Calls `full_clean()` first because a rule may already be invalid. |
| `users.models.ObjectPermission` creation, `.actions`, `.object_types`, `.users`, `.groups` | `migration/references.py` | Maps grants to plugin models and splits grants that also cover unrelated types. |
| `users.models.Group` | `migration/references.py` | Resolves captured groups before assigning them to the replacement permission. Groups deleted since capture are reported rather than written as raw keys. |
| `core.models.Job.object_type` / `.object_id` update | `migration/references.py` | Repoints Script Job history in batches before deletion, which would otherwise cascade to those Jobs. |
| `extras.models.ScriptModule.delete` | `migration/cleanup.py` | Deletes eligible modules and their stored source per instance. `QuerySet.delete()` would skip the model's `delete()` method that removes the file. |

Dependencies are grouped by responsibility. Execution integration lives in
`execution/context.py`. API dependencies cover run dispatch, declaration authorization
and write-lock ordering. The permission helper uses the same refusal exception
as NetBox's object-edit views.

**Keep the table and canary in sync.** Each row has a probe in
`scripts/check_netbox_internals.py`, in the same order. A test checks that they
match. The canary resolves symbols after `django.setup()` without querying the
database. It also fails if NetBox skips loading the plugin because the host is
outside its supported version range.

CI runs the canary against NetBox's `feature` branch as a blocking check. The
full test leg on that branch is advisory. **The canary checks symbol presence,
not signatures, relation types or behavior.** Those contracts need the full
suite against the pinned NetBox ref.

Run it locally from the plugin repository root:

```bash
PYTHONPATH=$PWD/testing NETBOX_CONFIGURATION=configuration \
  python scripts/check_netbox_internals.py --netbox /path/to/netbox/netbox
```

**Migration lookups.** `migration/source.py` owns discovery of built-in module
and Script rows. The write passes act on those results, keeping knowledge of the
legacy source layout in one place.

Keep these path and content-type distinctions intact:

- Open stored source with `file_path`, not `full_path`. The latter adds a
  filesystem root, while the built-in loader uses the relative storage key.
- Resolve built-in Script and ScriptModule content types with
  `for_concrete_model=False`. Jobs and Event Rules record the proxy types.
  Synchronization registrations use the concrete `ManagedFile` type instead.

**Bulk import.** The source-field gate in `views/projects.py` checks the instance
NetBox is about to save, not the form's `cleaned_data`. It relies on two
undocumented behaviors: a blank CSV cell preserves the stored value, and NetBox
removes fields absent from the record before constructing the instance. A change
to either could cause unchanged imports to require `activate`, refusing updates
rather than bypassing authorization.

**Grouped Scripts list.** In the grouped view, `netboxscript_list.html` replaces
the `content` block of NetBox's `generic/object_list.html`. Its two panes reuse
the `object-list` and `filters-form` ids that the inherited `tabs` block
targets, which NetBox does not document. After a NetBox upgrade, check that
both tabs of the grouped view still switch.

**Script Log pagination.** `netboxscript_result_log.html` wraps the Script Log
controls and table in an `htmx-container` with the ID `script-log`.
Pagination and sorting rely on the internal htmx behavior of NetBox's
`inc/paginator.html` and `inc/table_htmx.html` templates, which use
`hx-target="closest .htmx-container"` and `hx-swap="outerHTML"`.

The templates build request URLs from `table.htmx_url` and the updated query
string. Since `NetBoxScriptLogTable` extends `BaseTable`, which does not define
`htmx_url`, `table.htmx_url` renders as an empty string and requests are sent
to the result page itself. `NetBoxScriptResultView` in `views/scripts.py`
returns only the Script Log fragment when it receives `HX-Target: script-log`.

The tests supply this header directly, so changes to NetBox's templates or
tables could break fragment updates without causing these tests to fail.
After upgrading NetBox, open a completed run with a Script log spanning
multiple pages and verify that changing the page, page size or sort order
updates only the Script Log controls and table.

**Revision table controls.** NetBox's child tabs apply Quick search through
the view's filterset. The Project's **Revisions** and **Revision Files** tabs
and a revision's **Files** tab have no filterset. They share
`revision_table.html`, which overrides the table controls in
`generic/object_children.html` and omits Quick search.

The template retains NetBox's Configure Table control, its Save link
(`#table_save_link`) and the `object-list-status` live region. NetBox's
table responses update the link and announce the result count.

`scriptproject_revision_files.html` adds the revision selector through the
`revision_selector` block. The selector reloads `#object_list`.
`ScriptProjectFilesView.get_extra_context()` relies on
`ObjectChildrenView.get()` calling `get_children()` first to determine the
selected revision. NetBox omits the clear button on required selects and
displays each option's `data-description` as a subtitle.

After upgrading NetBox, compare the shared controls with
`inc/table_controls_htmx.html`. Verify that Configure Table opens and Quick
search is absent on all three tabs. On the Project's **Revision Files** tab,
select another revision and verify that the URL reflects the selection and
that sorting preserves it.

## Why they are not avoidable

These dependencies are not optional. Without the request processors, a Script's
changes lose their user attribution and its events never reach webhooks or
Event Rules. Without the router probe, a Script running inside a branch writes
through a connection the run's transaction does not cover, so a dry run may not
revert and a failure may not roll back. Without a safe request copy, the run
cannot reach a worker.

The plugin does not depend on NetBox's `AbortTransaction`. It needs only an
exception to trigger dry-run rollback, so it defines its own equivalent.

## The advisory-lock namespaces

The plugin also depends on three PostgreSQL advisory-lock namespaces, which are
not symbols in the table:

- `(770100, .)` for Projects, keyed by `storage_key` in `storage/locks.py`.
- `(770101, 1)` for the migration run in `models/migration.py`.
- `(770102, 1)` for Project creates and Data Source path claims in
  `models/projects.py`.

The migration and allocation namespaces are derived from the Project namespace.
Changing the first changes all three.

Session-level locks use `django_pg_utils.advisory_lock` from `django-pgware`,
which NetBox supplies through its pinned requirements and uses in
`netbox/jobs.py`, `extras/jobs.py` and `ipam/api/views.py`. Database-only Project
and declaration writes use `project_write_lock()` on the same Project key via
`pg_advisory_xact_lock`. That lock lasts until the enclosing transaction ends.
Every Project create, and every save that moves a Data Source Project's source
or path, also takes the allocation lock after its Project lock and holds it
until the transaction ends. A path claim repeats the overlap check under it.
A single allocation key avoids lock ordering between Data Sources. A transaction
that writes several existing Projects must take their Project locks before its
first create or claim, as the REST lock-order mixin and both bulk views do.

**Separation from NetBox's locks depends on the numeric keys, not their arity.**
PostgreSQL separates one-bigint keys from two-integer keys, but NetBox uses both.
For example, `CustomField.data_lock_key()` returns
`(ADVISORY_LOCK_KEYS['custom-field-data'], pk)`. NetBox takes that pair at session
scope in `extras/jobs.py` and at transaction scope in
`extras/models/customfields.py`.

NetBox's keys are registered in `ADVISORY_LOCK_KEYS` in `netbox/constants.py` or
hashed per tree by `utilities/ltree.py` triggers. The registered range recorded
here is 100100 to 120100, separate from 770100 to 770102. The canary checks every
registered key against every plugin namespace and fails the `feature`-branch
check on a collision. Check the live constants when upgrading.

Like `django_rq` and `strawberry`, the advisory-lock helper is supplied by NetBox
rather than declared separately by this plugin.

## Proposed NetBox APIs

**A documented execution context.** The upstream request is for an API that
owns transactions on the default and routed aliases, applies request processors
according to commit intent, defines processor startup failures, rolls back dry
runs, clears pending events on a failure before the commit and restores request
context on every exit. It would replace the execution dependencies above except
`AbortScript`. These requirements also apply to other plugins executing
user-supplied code.

**Legacy abort compatibility.** `AbortScript` belongs to the built-in Custom
Scripts feature and is expected to leave with it at v5.0. Until then, unchanged
legacy Scripts can raise it. No separate import guard is used: on a host above
`max_version`, NetBox reads the plugin configuration and skips loading it. Only
`__init__.py` and `constants.py` load on that path, and neither imports the
legacy exception.

**Attribution without a synthetic request.** The context should accept an
attribution identity without requiring a synthetic HTTP request. The dependency
described here is `core.signals.handle_changed_object`: it reads
`current_request` and returns without recording an ObjectChange or queuing that
change's event when no request is set. This concerns collecting and attributing
changes, not flushing events already queued by a committed run. A supported
context should make both responsibilities explicit.

**Composable request processors.** `utilities.request.apply_request_processors()`
is close to the loop in `execution/context.py`, but cannot express two requirements:
skipping `event_tracking` for dry runs and treating its startup failure as fatal.
Parameters for those choices, or a documented composition interface, would
remove the local loop.

**Job data before execution.** Before NetBox v4.8, `Job.enqueue()` has no
argument for setting the new Job row's `data`. With `immediate=True`, it also
invokes the handler before returning. The plugin therefore creates the immediate
Job itself so revision provenance exists before execution. On NetBox v4.8 and
later, that Job also records the source and system classification
`JobRunner.enqueue()` would resolve. A row-data argument or a documented
post-save, pre-handler hook would remove that duplication. NetBox v4.8 adds such
an argument, `job_data`, but the plugin keeps the duplication while it supports
v4.7. `JobRunner.source` and the two Job fields stay out of the table until v4.8
is the minimum supported version, because the canary test checks every row on
each NetBox the suite runs against.

**A legacy export service.** Migration needs serializable module and class
records, content checksums, Data Source references, repository paths, source
streams and the Event Rules, permissions, Job history, schedules and recurrences
that refer to them. A supported service would replace the reads in
`migration/source.py` and reduce dependence on field names in a feature being
retired.

The write dependencies would remain. Migration validates, orders and records
changes that operators could also make through NetBox. Those writes still need
compatibility checks as the built-in models change.

**A write and execution fence.** This is a separate request for persistent,
NetBox-owned state enforced below the views. It should make the built-in UI,
REST API, Event Rule dispatch and `runscript` refuse new work through one shared
check.

A plugin can refuse ordinary row saves with a `pre_save` receiver that raises
`AbortRequest`, including without a request in scope. NetBox documents the
request-abort pattern, and `handle_deleted_object` also raises it for a
protection rule before checking for a request. Direct saves send the proxy as
sender, while automatic synchronization saves the concrete `ManagedFile`. A
receiver intended to cover both must connect to both senders.

That does not provide a complete fence. A row-save signal does not prevent
execution, and synchronization has two additional limits:

- **Storage writes happen separately.** `ManagedFile.sync_data()` writes through
  the storage backend without calling `save()`. `SyncedDataMixin.clean()` calls
  `sync()`, so validation can replace stored content before a save is refused.
- **A refusal still fails the synchronization.** From NetBox v4.7.2, the
  `auto_sync` receiver on `post_sync` isolates each record's error, carries on
  with the rest and then raises one summary error. The sync has already recorded
  `COMPLETED`, but the Job changes it to failed, so refusing one record reports
  the whole synchronization as failed.

**Current migration limits.** The plugin does not provide this complete fence.
Cutover disables captured Object Permissions and Event Rules, cancels reachable
waiting tasks and removes built-in synchronization registrations. Cleanup deletes
eligible mapped modules and their source, retaining modules with protected
history or references. It does not delete every built-in row. See
[cleanup](../administration/migration.md#clean-up-built-in-modules) for retained and blocked
modules.

Permission withdrawal does not restrict superusers, permissions supplied through
`DEFAULT_PERMISSIONS`, or plain Django grants honored by `RemoteUserBackend`
through `ModelBackend`. A privileged user can also grant
`extras.add_scriptmodule` again and upload new built-in Custom Scripts.

A failed Job keeps a cancelled run from executing, because `Job.start()`
starts only a waiting Job with no recorded start. The scheduler can still
enqueue a task fetched before deletion, even with one worker, and NetBox skips
it. Requeue and Enqueue return a Job to pending, clear its start and can run it
again. The reference pass holds back its replacement when the run has started,
or waits again, by the time the pass runs. The migration journal does not
provide exactly-once execution. Keep the
[cancellation and replay limits](../administration/migration.md#cancellation-and-replay-limits) in the
migration guide as the operational reference.

Inventory and staging are repeatable and content-addressed, but that is not an
execution fence. Cutover still requires a maintenance window and control of new
submissions. A supported fence must address both writes and execution before the
plugin can promise that the built-in feature is closed.
