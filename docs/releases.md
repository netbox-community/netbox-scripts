# Change Log

## v0.4.0 (2026-12-22)

!!! warning "Beta release"

    NetBox Scripts v0.4.0 is a beta for testing and is not recommended for
    production use. Behavior, defaults and APIs can change before a stable
    release.

### Breaking Changes

* Migration inventory now reports Projects staged for uploaded modules by earlier plugin versions as `project_key_taken`. If cutover has not begun, follow the [staging instructions](administration/migration.md#staging) before continuing. These Projects can also block staging for subsequent migrations, with no supported recovery yet. ([#274](https://github.com/netbox-community/netbox-scripts/issues/274))
* Validation now refuses a Script variable named after a Script property, such as `name` or `scheduling_enabled`. Rename the variable and its key in `run()` before validating a new revision. ([#324](https://github.com/netbox-community/netbox-scripts/issues/324))
* `validate_inputs` is now a reserved name. Rename any Script variable or unrelated helper method with that name before upgrading. ([#355](https://github.com/netbox-community/netbox-scripts/issues/355))

### New Features

#### Script Input Validation ([#355](https://github.com/netbox-community/netbox-scripts/issues/355))

!!! warning "Experimental feature"

    The name or signature of `validate_inputs()` may change in a future release.
    We may also remove the hook if we encounter unexpected issues.

Scripts can now define `validate_inputs()` to validate related inputs before
a Job is queued. Raising `ValidationError` reports the error on the Run page,
through the REST API or in `runcustomscript` without creating a Job.

Event Rule runs bypass this hook. Scheduled and recurring runs are validated
only at submission. Keep checks required during execution in `run()`.

See [Validating inputs](user-guide/authoring.md#validating-inputs).

### Enhancements

* [#307](https://github.com/netbox-community/netbox-scripts/issues/307) - Default the Project's Revision Files tab to the active revision, without rows for Script Files that revision does not hold
* [#309](https://github.com/netbox-community/netbox-scripts/issues/309) - Allow users to browse files from other revisions using a revision selector
* [#329](https://github.com/netbox-community/netbox-scripts/issues/329) - Add support for NetBox v4.8, tested against v4.8.0-beta1

### Bug Fixes

* [#205](https://github.com/netbox-community/netbox-scripts/issues/205) - Order Scripts by `script_order` in the Scripts list and REST API, then by name, with retired Scripts last in each module
* [#213](https://github.com/netbox-community/netbox-scripts/issues/213) - Prevent concurrent requests from claiming overlapping directories on one Data Source
* [#222](https://github.com/netbox-community/netbox-scripts/issues/222) - End a Script schedule whose owner was deleted, with the reason on the Job, instead of leaving the Job Running
* [#249](https://github.com/netbox-community/netbox-scripts/issues/249) - Add pagination controls to the Script log on the result page
* [#258](https://github.com/netbox-community/netbox-scripts/issues/258) - Record fixed validation failure reasons on revisions and in the validation Job log, and log the original error on the server
* [#274](https://github.com/netbox-community/netbox-scripts/issues/274) - Stop migration staging from reusing an unrelated Script Project for an uploaded module
* [#275](https://github.com/netbox-community/netbox-scripts/issues/275) - Prevent migration staging from activating revisions with pending activation requests
* [#296](https://github.com/netbox-community/netbox-scripts/issues/296) - Stop Script discovery from calling a module's `__getattr__()` when `script_order` is absent
* [#297](https://github.com/netbox-community/netbox-scripts/issues/297) - Mark a revision invalid when a relative import climbs above the Project root, instead of leaving it without a verdict
* [#301](https://github.com/netbox-community/netbox-scripts/issues/301) - Keep a revision retryable when RQ's `HerokuWorker` shuts down during its validation
* [#306](https://github.com/netbox-community/netbox-scripts/issues/306) - Fix stored files incorrectly reported as missing in Script File selection and the REST API for uploaded Projects
* [#310](https://github.com/netbox-community/netbox-scripts/issues/310) - Use only the Script Projects recorded at cutover in later migration passes, so a Project recreated under a mapped key is reported, not activated
* [#311](https://github.com/netbox-community/netbox-scripts/issues/311) - Report a Script Project holding a Data Source module's proposed key but not its directory as blocking in migration inventory, and refuse it at cutover
* [#314](https://github.com/netbox-community/netbox-scripts/issues/314) - Record the Job source and system classification of synchronous Script runs on NetBox v4.8
* [#322](https://github.com/netbox-community/netbox-scripts/issues/322) - Mark a revision invalid when Project code raises a `ModuleNotFoundError` with a non-string name, instead of leaving it without a verdict
* [#323](https://github.com/netbox-community/netbox-scripts/issues/323) - Show fixed messages for activation, deactivation and Script repair failures, and log the original error on the server
* [#324](https://github.com/netbox-community/netbox-scripts/issues/324) - Reject Script variables that shadow Script properties during revision validation
* [#341](https://github.com/netbox-community/netbox-scripts/issues/341) - Show the Script Project the cutover recorded on the Migration page, not one created later under its key or in its directory
* [#342](https://github.com/netbox-community/netbox-scripts/issues/342) - Record the Script Projects the cutover checked, so a Project recreated under a mapped key after that check is not activated
* [#343](https://github.com/netbox-community/netbox-scripts/issues/343) - Allow migration to complete after a migrated Script Project is deleted, keeping the built-in Scripts' Job history and warning about skipped schedules
* [#351](https://github.com/netbox-community/netbox-scripts/issues/351) - Remove ineffective Quick search controls from the Revisions and Files tabs
* [#357](https://github.com/netbox-community/netbox-scripts/issues/357) - Report a fixed message instead of a server error or traceback when a Script's constructor, run form or input validation raises an unexpected exception

### Other Changes

* [#219](https://github.com/netbox-community/netbox-scripts/issues/219) - Add CI test coverage for PostgreSQL 15

### Upgrading from v0.3.0

Upgrading from v0.3.0 is supported. Follow the normal
[upgrade procedure](https://github.com/netbox-community/netbox-scripts/blob/main/COMPATIBILITY.md#upgrading).

### Known Issues

* Known bugs are listed as [open bug reports](https://github.com/netbox-community/netbox-scripts/issues?q=is%3Aissue+is%3Aopen+label%3A%22type%3A+bug%22) on GitHub.
* With NetBox Branching earlier than v1.2.3, a Script run requested over REST logs "Running without the request processor ActiveBranchContextManager, it could not start". Upgrade NetBox Branching to v1.2.3 or later.

Compared with NetBox's built-in Custom Scripts, some functions are not available
yet. See [Limitations](features.md#limitations).

---

## v0.3.0 (2026-12-08)

!!! warning "Beta release"

    NetBox Scripts v0.3.0 is a beta for testing and is not recommended for
    production use. Behavior, defaults and APIs can change before a stable
    release.

### Breaking Changes

* Revision and Script File pages moved beneath `projects/`, for example `/plugins/netbox-scripts/projects/revisions/<id>/`. The old addresses return 404, and the REST `display_url` changes to match. ([#225](https://github.com/netbox-community/netbox-scripts/issues/225))
* Project source can no longer hold native extension modules (`.so` and `.pyd`). Data Source staging skips them, and a stored revision holding one can no longer be validated, activated or run. ([#146](https://github.com/netbox-community/netbox-scripts/issues/146))
* A migration run's recorded warnings and queueing a migration verification now require the Script Project `migrate` permission. Users with `add` still see a run's state, versions and completed steps. ([#223](https://github.com/netbox-community/netbox-scripts/issues/223), [#287](https://github.com/netbox-community/netbox-scripts/issues/287))

### Enhancements

* [#26](https://github.com/netbox-community/netbox-scripts/issues/26) - Record Script run inputs on Jobs, with text and password inputs redacted by default
* [#91](https://github.com/netbox-community/netbox-scripts/issues/91) - Display recorded Script inputs on result and Job pages and add an optional Script Inputs column to Jobs tables
* [#200](https://github.com/netbox-community/netbox-scripts/issues/200) - Update snapshot guidance for Event Rules on NetBox v4.7.6
* [#230](https://github.com/netbox-community/netbox-scripts/issues/230) - Move Script File selection from a dedicated tab to a Project action
* [#233](https://github.com/netbox-community/netbox-scripts/issues/233) - Clarify how a Project's current revision is determined
* [#235](https://github.com/netbox-community/netbox-scripts/issues/235) - Document the permissions required to poll reconciliation and validation Jobs via REST
* [#236](https://github.com/netbox-community/netbox-scripts/issues/236) - Add validation polling timeouts to the REST pipeline examples
* [#238](https://github.com/netbox-community/netbox-scripts/issues/238) - Handle failed reconciliation Jobs in the Data Source pipeline example
* [#256](https://github.com/netbox-community/netbox-scripts/issues/256) - Document REST upload storage failures and recovery steps
* [#257](https://github.com/netbox-community/netbox-scripts/issues/257) - Clarify the conditions under which revision validation can time out
* [#280](https://github.com/netbox-community/netbox-scripts/issues/280) - Document revision validation retry behavior when an import raises an `OSError`

### Bug Fixes

* [#139](https://github.com/netbox-community/netbox-scripts/issues/139) - Keep server installation paths out of revision import errors and their tracebacks
* [#146](https://github.com/netbox-community/netbox-scripts/issues/146) - Exclude native extension modules from Data Source staging and reject revisions containing them
* [#153](https://github.com/netbox-community/netbox-scripts/issues/153) - Display Job logs alongside Script logs on the result page
* [#203](https://github.com/netbox-community/netbox-scripts/issues/203) - Correct the staging status of reused Projects on the Migration page
* [#204](https://github.com/netbox-community/netbox-scripts/issues/204) - Display the reason for disabled Run buttons in the Scripts list
* [#210](https://github.com/netbox-community/netbox-scripts/issues/210) - Keep runtime cache paths out of the Job log when revision validation times out
* [#211](https://github.com/netbox-community/netbox-scripts/issues/211) - Prevent unexpected Script form errors from exposing runtime cache paths and interrupting schedule replay during migration
* [#216](https://github.com/netbox-community/netbox-scripts/issues/216) - Prevent concurrent activation requests from succeeding for an already active revision
* [#223](https://github.com/netbox-community/netbox-scripts/issues/223) - Show a migration run's recorded warnings only to users with the Script Project migrate permission
* [#225](https://github.com/netbox-community/netbox-scripts/issues/225) - Correct navigation menu highlighting on revision and Script File pages
* [#227](https://github.com/netbox-community/netbox-scripts/issues/227) - Add missing links to related objects on detail pages
* [#237](https://github.com/netbox-community/netbox-scripts/issues/237) - Record a failure reason for a revision whose stored Script File snapshot or manifest fails verification
* [#241](https://github.com/netbox-community/netbox-scripts/issues/241) - Preserve pre-change data in change log entries for activation, deactivation, Script File selection and uploads that re-enable Script Files
* [#243](https://github.com/netbox-community/netbox-scripts/issues/243) - Run the inventory's existing-Project checks before migration staging, so an overlapping Project, or a reused one on an automatic activation policy, fails the pass before anything is created or staged
* [#248](https://github.com/netbox-community/netbox-scripts/issues/248) - Show a run's revision on its result page only when its Job records one
* [#259](https://github.com/netbox-community/netbox-scripts/issues/259) - Report malformed revision digests as validation failures rather than Job errors
* [#262](https://github.com/netbox-community/netbox-scripts/issues/262) - Exclude Info log entries when using the Success log threshold
* [#276](https://github.com/netbox-community/netbox-scripts/issues/276) - Show the refusal reasons of the disabled Repair Scripts and Add Script buttons on hover and keyboard focus
* [#278](https://github.com/netbox-community/netbox-scripts/issues/278) - Mark revisions invalid on unexpected Script discovery or inspection errors without exposing runtime cache paths
* [#282](https://github.com/netbox-community/netbox-scripts/issues/282) - Treat unrecognized log statuses as Info when filtering log entries
* [#286](https://github.com/netbox-community/netbox-scripts/issues/286) - Show only stored revisions on the Migration page for a Project that serves no revision
* [#287](https://github.com/netbox-community/netbox-scripts/issues/287) - Require the Script Project migrate permission to queue a migration verification
* [#292](https://github.com/netbox-community/netbox-scripts/issues/292) - Prevent migration from recreating captured runs whose Jobs were deleted before cancellation was confirmed

### Other Changes

* [#231](https://github.com/netbox-community/netbox-scripts/issues/231) - Render the Script Project and Script File detail views with NetBox's generic object template
* [#239](https://github.com/netbox-community/netbox-scripts/issues/239) - Test the log level of refused REST activations
* [#245](https://github.com/netbox-community/netbox-scripts/issues/245) - Organize Project lifecycle, Script execution and Job modules into dedicated packages
* [#263](https://github.com/netbox-community/netbox-scripts/issues/263) - Test that REST activation storage failures log their exception
* [#281](https://github.com/netbox-community/netbox-scripts/issues/281) - Check unstored revision statuses in the revision status grouping test
* [#300](https://github.com/netbox-community/netbox-scripts/issues/300) - Snapshot the stale Script File in the discovery-result PATCH test

### Upgrading from v0.2.0

Upgrading from v0.2.0 is supported. Follow the normal
[upgrade procedure](https://github.com/netbox-community/netbox-scripts/blob/main/COMPATIBILITY.md#upgrading).

### Known Issues

* Known bugs are listed as [open bug reports](https://github.com/netbox-community/netbox-scripts/issues?q=is%3Aissue+is%3Aopen+label%3A%22type%3A+bug%22) on GitHub.
* With NetBox Branching earlier than v1.2.3, a Script run requested over REST logs "Running without the request processor ActiveBranchContextManager, it could not start". Upgrade NetBox Branching to v1.2.3 or later.

Compared with NetBox's built-in Custom Scripts, some functions are not available
yet. See [Limitations](features.md#limitations).

---

## v0.2.0 (2026-11-25)

!!! warning "Beta release"

    NetBox Scripts v0.2.0 is a beta for testing and is not recommended for
    production use. Behavior, defaults and APIs can change before a stable
    release. It requires NetBox v4.7.5 or a later v4.7 release. Read the
    Upgrading from v0.1.0 section below before upgrading. Known bugs are
    tracked as
    [open bug reports](https://github.com/netbox-community/netbox-scripts/issues?q=is%3Aissue+is%3Aopen+label%3A%22type%3A+bug%22).

### Enhancements

* [#24](https://github.com/netbox-community/netbox-scripts/issues/24) - Add a read-only page for each stored revision file, with a preview of its source
* [#31](https://github.com/netbox-community/netbox-scripts/issues/31) - Add REST actions to reconcile a Project and to validate and activate its revisions
* [#33](https://github.com/netbox-community/netbox-scripts/issues/33) - Allow a Data Source Project to use the whole Data Source as its root, and migrate built-in Custom Scripts at a source's root into one such Project
* [#80](https://github.com/netbox-community/netbox-scripts/issues/80) - Document when NetBox records object changes and queues object-change events for committed Script runs
* [#81](https://github.com/netbox-community/netbox-scripts/issues/81) - Add an optional Scripts list view grouped by Project, saved for each user
* [#84](https://github.com/netbox-community/netbox-scripts/issues/84) - Explain the migration steps and their results on the migration pages, and show a completed verification's result apart from its Job status

### Bug Fixes

* [#130](https://github.com/netbox-community/netbox-scripts/issues/130) - Prevent Project bulk imports from overwriting changes made while waiting for a lock
* [#135](https://github.com/netbox-community/netbox-scripts/issues/135) - Distinguish source rejected before storage from failed validation in Source state
* [#136](https://github.com/netbox-community/netbox-scripts/issues/136) - Correct the Source state shown for reused source awaiting activation, and offer its revision first under Activate
* [#147](https://github.com/netbox-community/netbox-scripts/issues/147) - Stop a Job that times out during a stored-file read and report the timeout, rather than a storage failure
* [#151](https://github.com/netbox-community/netbox-scripts/issues/151) - Prevent unnecessary Job failures when a Project or revision is deleted during reconciliation, Script File refresh or validation
* [#159](https://github.com/netbox-community/netbox-scripts/issues/159) - Fail a run whose transaction can no longer commit, rather than completing it and queuing its events
* [#164](https://github.com/netbox-community/netbox-scripts/issues/164) - Remove duplicate periods from Project outcomes in the activation Job log
* [#165](https://github.com/netbox-community/netbox-scripts/issues/165) - Keep runtime cache and storage paths out of Repoint references warnings for schedules it cannot recreate
* [#177](https://github.com/netbox-community/netbox-scripts/issues/177) - Show a migration pass's Job, inventory findings and verification result only to users who can view that Job
* [#178](https://github.com/netbox-community/netbox-scripts/issues/178) - Show Not staged on the Migration page only for keys no Project uses
* [#179](https://github.com/netbox-community/netbox-scripts/issues/179) - Identify revisions by digest and ID, with their Script File count, on activation confirmations
* [#183](https://github.com/netbox-community/netbox-scripts/issues/183) - Stop the Repoint references pass when a Script import times out, rather than continuing schedule replay
* [#187](https://github.com/netbox-community/netbox-scripts/issues/187) - Stop reporting invalid module paths as storage failures on the Run page and in Repoint references
* [#189](https://github.com/netbox-community/netbox-scripts/issues/189) - Show and link the most recent closed migration run on the Migration page once cleanup closes the migration
* [#190](https://github.com/netbox-community/netbox-scripts/issues/190) - Report a Project deleted during Activate Projects as no longer existing rather than as a storage error
* [#191](https://github.com/netbox-community/netbox-scripts/issues/191) - Prevent a Project deletion from failing when a revision is staged while it waits for the Project lock
* [#201](https://github.com/netbox-community/netbox-scripts/issues/201) - Restore change logging and object-change events for migrated schedules that have an owner, including those recreated by v0.1.0

### Other Changes

* [#63](https://github.com/netbox-community/netbox-scripts/issues/63) - Preserve migration warnings when a migration pass later fails
* [#192](https://github.com/netbox-community/netbox-scripts/issues/192) - Align commit, pull request title and branch conventions with NetBox

### Upgrading from v0.1.0

Upgrading from v0.1.0 is supported. Follow the normal
[upgrade procedure](https://github.com/netbox-community/netbox-scripts/blob/main/COMPATIBILITY.md#upgrading).

### Known Issues

* Known bugs are listed as [open bug reports](https://github.com/netbox-community/netbox-scripts/issues?q=is%3Aissue+is%3Aopen+label%3A%22type%3A+bug%22) on GitHub.
* With NetBox Branching earlier than v1.2.3, a Script run requested over REST logs "Running without the request processor ActiveBranchContextManager, it could not start". Upgrade NetBox Branching to v1.2.3 or later.
* The migration workflow has not yet been run on a live installation whose workers share queues with other work. Rehearse it on a copy first.

Compared with NetBox's built-in Custom Scripts, some functions are not available
yet. See [Limitations](features.md#limitations).

---

## v0.1.0 (2026-11-12)

!!! warning "Beta release"

    NetBox Scripts v0.1.0 is a beta for testing and is not recommended for
    production use. Behavior, defaults and APIs can change before a stable
    release. It requires NetBox v4.7.5 or a later v4.7 release. Read the
    Upgrading from v0.0.1 section below before upgrading. Known bugs are
    tracked as
    [open bug reports](https://github.com/netbox-community/netbox-scripts/issues?q=is%3Aissue+is%3Aopen+label%3A%22type%3A+bug%22).

### Enhancements

* [#38](https://github.com/netbox-community/netbox-scripts/issues/38) - Add worked examples of event-driven Scripts to the Event Rules guide
* [#39](https://github.com/netbox-community/netbox-scripts/issues/39) - Add examples of object-selection fields to the authoring guide
* [#40](https://github.com/netbox-community/netbox-scripts/issues/40) - Document caching an external lookup between Script runs
* [#137](https://github.com/netbox-community/netbox-scripts/issues/137) - Document that Project revisions do not preserve symbolic links or device files

### Bug Fixes

* [#1](https://github.com/netbox-community/netbox-scripts/issues/1) - Recreate the schedule of a built-in run cancelled by migration cutover when its stale task reappears, since NetBox v4.7.5 no longer runs it
* [#2](https://github.com/netbox-community/netbox-scripts/issues/2) - Keep migration cutover open while built-in Custom Script Jobs are waiting or running, so with NetBox v4.7.5 a recurring successor queued as it completes is not missed
* [#3](https://github.com/netbox-community/netbox-scripts/issues/3) - Prevent a cancelled run from ending as Errored after committing its changes, fixed by NetBox v4.7.5
* [#4](https://github.com/netbox-community/netbox-scripts/issues/4) - Report waiting or running built-in runs as blocking in migration verification rather than as historical Jobs
* [#5](https://github.com/netbox-community/netbox-scripts/issues/5) - Prevent Repair Scripts from reactivating an older revision during a concurrent activation or deactivation
* [#6](https://github.com/netbox-community/netbox-scripts/issues/6) - Read each Data Source directory in one query, so with NetBox v4.7.5 each reconciled revision holds one complete synchronization
* [#7](https://github.com/netbox-community/netbox-scripts/issues/7) - Give each occurrence of a recurring run its own copy of its inputs
* [#8](https://github.com/netbox-community/netbox-scripts/issues/8) - Restage the Project when a Script File is enabled or disabled on its edit page or through REST
* [#9](https://github.com/netbox-community/netbox-scripts/issues/9) - Prevent deadlocks between activation and Script bulk edits
* [#10](https://github.com/netbox-community/netbox-scripts/issues/10) - Fix recovery from a stale Running Job that blocks migration cutover after its worker stops
* [#11](https://github.com/netbox-community/netbox-scripts/issues/11) - Name the Running Job that holds back an interrupted migration pass, on the Migration page and in its refusal
* [#12](https://github.com/netbox-community/netbox-scripts/issues/12) - Fix an unhandled error when a waiting Job is deleted during migration cutover
* [#13](https://github.com/netbox-community/netbox-scripts/issues/13) - Accept and validate a reused revision left in Staging or Storage failed once its source verifies as stored
* [#14](https://github.com/netbox-community/netbox-scripts/issues/14) - Stop cleanup from asking to repeat the completed reference step, and name the manual step that releases a module
* [#15](https://github.com/netbox-community/netbox-scripts/issues/15) - Send the notification for a Job cancelled by an interrupted cutover once the pass resumes
* [#16](https://github.com/netbox-community/netbox-scripts/issues/16) - Describe FileVar multipart uploads in the REST run action's schema
* [#17](https://github.com/netbox-community/netbox-scripts/issues/17) - Stop reporting exceptions from a Script's own constructor or run form as source-loading failures
* [#18](https://github.com/netbox-community/netbox-scripts/issues/18) - Report a runtime cache root that cannot be inspected with the plugin's error rather than a raw permission error
* [#19](https://github.com/netbox-community/netbox-scripts/issues/19) - Identify each affected schedule by its Job ID in migration verification
* [#20](https://github.com/netbox-community/netbox-scripts/issues/20) - Report in Job logs when a validation is queued again after its lease expired
* [#21](https://github.com/netbox-community/netbox-scripts/issues/21) - Keep the synchronization registration count when a cutover pass resumes
* [#22](https://github.com/netbox-community/netbox-scripts/issues/22) - Prevent a directory named "(root)" from sharing the top-level heading on the Script Files tab
* [#62](https://github.com/netbox-community/netbox-scripts/issues/62) - Report failed validation in reconciliation logs rather than as a storage failure
* [#64](https://github.com/netbox-community/netbox-scripts/issues/64) - Fix cutover failing on waiting built-in Jobs with an empty queue name
* [#65](https://github.com/netbox-community/netbox-scripts/issues/65) - Keep the migration open while a retained module still has an unfinished built-in run
* [#66](https://github.com/netbox-community/netbox-scripts/issues/66) - Prevent REST updates from deadlocking with activation or uploads on NetBox v4.7.4 and later
* [#67](https://github.com/netbox-community/netbox-scripts/issues/67) - Report the active revision as the newest source after reusing earlier source, rather than a retired revision
* [#73](https://github.com/netbox-community/netbox-scripts/issues/73) - Allow FileVar uploads to share names with REST run parameters
* [#74](https://github.com/netbox-community/netbox-scripts/issues/74) - Apply the Script's commit default to multipart REST runs that omit `commit`
* [#75](https://github.com/netbox-community/netbox-scripts/issues/75) - Report network and file errors raised by a running Script as execution failures rather than source access failures
* [#76](https://github.com/netbox-community/netbox-scripts/issues/76) - Advertise only the media types the upload and Script File selection actions accept in the REST schema
* [#77](https://github.com/netbox-community/netbox-scripts/issues/77) - Prevent failed REST uploads from exposing internal error details
* [#79](https://github.com/netbox-community/netbox-scripts/issues/79) - Stop the cleanup confirmation from treating retained Job history as a blocker
* [#82](https://github.com/netbox-community/netbox-scripts/issues/82) - Restrict object variables on the run form and REST run action to objects the user can view
* [#83](https://github.com/netbox-community/netbox-scripts/issues/83) - Preserve every value of a repeated query parameter in Script run links
* [#85](https://github.com/netbox-community/netbox-scripts/issues/85) - Restore the object selector and Quick add dialogs on the Script Run page
* [#88](https://github.com/netbox-community/netbox-scripts/issues/88) - Prevent the Script Run page from showing storage backend error text
* [#96](https://github.com/netbox-community/netbox-scripts/issues/96) - Reject runtime cache paths reached through untrusted symbolic links
* [#99](https://github.com/netbox-community/netbox-scripts/issues/99) - Prevent migration from recreating a recurring run whose deleted Job returns
* [#100](https://github.com/netbox-community/netbox-scripts/issues/100) - Repoint only finished Job history, so unfinished built-in runs stay visible to migration checks
* [#112](https://github.com/netbox-community/netbox-scripts/issues/112) - Prevent Project bulk edits from overwriting changes made while waiting for a lock
* [#114](https://github.com/netbox-community/netbox-scripts/issues/114) - Enforce permissions and ownership of runtime cache Project directories
* [#118](https://github.com/netbox-community/netbox-scripts/issues/118) - Prevent failed activation, repair and deactivation from showing internal storage error details
* [#119](https://github.com/netbox-community/netbox-scripts/issues/119) - Prevent revision validation failures from exposing storage backend paths
* [#120](https://github.com/netbox-community/netbox-scripts/issues/120) - Identify permissions by ID in migration warnings and verification
* [#121](https://github.com/netbox-community/netbox-scripts/issues/121) - Report a run's changes as committed and queue its events when a post-commit callback fails
* [#122](https://github.com/netbox-community/netbox-scripts/issues/122) - Report a run whose processing fails after its changes commit as committed rather than unfinished
* [#131](https://github.com/netbox-community/netbox-scripts/issues/131) - Prevent migration activation outcomes from including internal storage error details
* [#132](https://github.com/netbox-community/netbox-scripts/issues/132) - Stop marking a removed source path as awaiting activation on the Revision Files tab
* [#133](https://github.com/netbox-community/netbox-scripts/issues/133) - Prevent readable runtime cache lock files from blocking Script loading
* [#134](https://github.com/netbox-community/netbox-scripts/issues/134) - Identify Scripts by Project and module in migration verification
* [#138](https://github.com/netbox-community/netbox-scripts/issues/138) - Prevent revision imports from running bytecode outside the verified cache tree when `PYTHONPYCACHEPREFIX` is set
* [#140](https://github.com/netbox-community/netbox-scripts/issues/140) - Keep storage backend paths out of reconciliation, Script File refresh and Script run Job logs
* [#148](https://github.com/netbox-community/netbox-scripts/issues/148) - Prevent concurrent Script imports from failing with "dictionary changed size during iteration"
* [#150](https://github.com/netbox-community/netbox-scripts/issues/150) - Keep storage keys and full revision digests out of errors for missing or damaged stored revisions
* [#152](https://github.com/netbox-community/netbox-scripts/issues/152) - Deliver Event Rule actions for changes committed by `runcustomscript` runs
* [#161](https://github.com/netbox-community/netbox-scripts/issues/161) - Limit the object inputs of schedules recreated by migration to objects their owners can view

### Other Changes

* [#45](https://github.com/netbox-community/netbox-scripts/issues/45) - Isolate Redis-dependent tests when the suite runs in parallel
* [#49](https://github.com/netbox-community/netbox-scripts/issues/49) - Align UI test sessions across the NetBox version matrix
* [#58](https://github.com/netbox-community/netbox-scripts/issues/58) - Fix the stale-copy Script File API test on NetBox v4.7.4
* [#68](https://github.com/netbox-community/netbox-scripts/issues/68) - Correct the release checklist's tagging and publishing steps
* [#123](https://github.com/netbox-community/netbox-scripts/issues/123) - Raise the minimum NetBox version to v4.7.5

### Upgrading from v0.0.1

Installations of v0.0.1 upgrade in place, which replaces the v0.0.1 notes'
statement that the beta has no upgrade path. The database schema is unchanged,
so `migrate` has nothing to apply, and stored source, configuration and the
runtime cache layout are unchanged too. Back up the database, configuration and
source storage before upgrading.

- **Upgrade NetBox to v4.7.5 or a later v4.7 release first** ([#123](https://github.com/netbox-community/netbox-scripts/issues/123)).
  NetBox v4.7.4 and earlier refuse to load this release.
- **Runtime cache** ([#96](https://github.com/netbox-community/netbox-scripts/issues/96), [#114](https://github.com/netbox-community/netbox-scripts/issues/114), [#133](https://github.com/netbox-community/netbox-scripts/issues/133)). A Project directory that other
  users can write, for example one created under a group-writable umask, is
  now refused, and so is a directory or symbolic link on the cache path that
  belongs to an account other than NetBox's or root. Lock files become private
  on their next use, and one this process cannot open or make private stops
  its revision from loading. If other local accounts can traverse the cache,
  stop NetBox's processes, remove the existing `.<digest>.lock` files and
  start them again, since a changed mode cannot revoke a descriptor already
  open. See [Runtime cache](administration/configuration.md#runtime-cache) for
  each remedy.
- **`PYTHONPYCACHEPREFIX`** ([#138](https://github.com/netbox-community/netbox-scripts/issues/138)). If it was set, remove its mirror of
  `runtime_cache_root`, which holds compiled copies of revision code.
- **Recurring schedules** ([#7](https://github.com/netbox-community/netbox-scripts/issues/7)). A recurring run queued before the upgrade
  keeps any changes its earlier occurrences made to its inputs. Recreate such
  schedules.
- **A migration in progress** ([#2](https://github.com/netbox-community/netbox-scripts/issues/2), [#65](https://github.com/netbox-community/netbox-scripts/issues/65), [#100](https://github.com/netbox-community/netbox-scripts/issues/100), [#161](https://github.com/netbox-community/netbox-scripts/issues/161)). Steps it has not
  completed resume under stricter checks, and completed steps are not
  reopened. While a built-in Job is waiting or running, an unfinished cutover
  or Job history step stays open and cleanup keeps its module, and Verify
  reports such a Job as blocking. An unfinished cutover retries a schedule
  whose queue task could not be read while that Job still waits, and one
  still missing its task keeps the step open, see
  [Missing queue tasks](administration/migration.md#missing-queue-tasks).
  A run v0.0.1 already cancelled because its input could not be read still
  needs to be recreated by hand. Repoint references skips, with a warning, a
  schedule with an object input its owner cannot view, rather than recreating
  it. A waiting or running Job that v0.0.1's Job history step already moved is
  outside these checks, so look for one on each migrated Script's Jobs tab
  before cleanup.
- **Text recorded by v0.0.1** ([#77](https://github.com/netbox-community/netbox-scripts/issues/77), [#119](https://github.com/netbox-community/netbox-scripts/issues/119), [#131](https://github.com/netbox-community/netbox-scripts/issues/131), [#140](https://github.com/netbox-community/netbox-scripts/issues/140), [#150](https://github.com/netbox-community/netbox-scripts/issues/150)). Job logs
  and Job data, revision failure reasons and migration journals can name
  storage backend paths, and for a missing or damaged revision its storage key
  and digest. NetBox removes old Jobs per `JOB_RETENTION`, never when it is 0.
  A revision's failure reason keeps the text until the revision is validated
  again. Migration journals keep it.
- **Changed behavior** ([#8](https://github.com/netbox-community/netbox-scripts/issues/8), [#74](https://github.com/netbox-community/netbox-scripts/issues/74), [#82](https://github.com/netbox-community/netbox-scripts/issues/82)). Enabling or disabling a Script
  File also needs the Project's change permission, and REST answers 403
  without it. A multipart REST run that omits `commit` follows the Script's
  default instead of running dry. Object fields on the run form and the REST
  run action accept only objects the user can view.

### Known Issues

* Known bugs are listed as [open bug reports](https://github.com/netbox-community/netbox-scripts/issues?q=is%3Aissue+is%3Aopen+label%3A%22type%3A+bug%22) on GitHub.
* With NetBox Branching earlier than v1.2.3, a Script run requested over REST logs "Running without the request processor ActiveBranchContextManager, it could not start". Upgrade NetBox Branching to v1.2.3 or later.
* The migration workflow has not yet been run on a live installation whose workers share queues with other work. Rehearse it on a copy first.

Compared with NetBox's built-in Custom Scripts, some functions are not available
yet. See [Limitations](features.md#limitations).

---

## v0.0.1 (2026-09-25)

* Initial release.

!!! warning "Alpha release"

    NetBox Scripts v0.0.1 is an alpha for testing and is not recommended for
    production use. Behavior, defaults and APIs can change before the beta.

    - **There is no upgrade path from this alpha to the beta.** The beta
      replaces the alpha's database schema, so plan to remove the alpha before
      installing it. Projects, revisions and run history created with the alpha
      do not carry over.
    - **Rehearse the migration from NetBox's built-in Custom Scripts on a
      copy.** The migration is one-way, and removing the plugin restores
      nothing. Once you run the alpha's cutover, restoring the backup taken
      before it is the only clean way to migrate again with the beta.
    - **Known bugs** are tracked as
      [open bug reports](https://github.com/netbox-community/netbox-scripts/issues?q=is%3Aissue+is%3Aopen+label%3A%22type%3A+bug%22).

See [Features](features.md) for supported features and limitations, and
[Installation](administration/installation.md) for setup. Read [Migration](administration/migration.md)
before moving from NetBox's built-in Custom Scripts.
