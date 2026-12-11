"""Background jobs for migrating built-in Custom Scripts."""

import logging
from contextlib import contextmanager

from django.db.models import Count
from django.utils.translation import gettext_lazy as _
from rq.timeouts import JobTimeoutException

from core.exceptions import JobFailed
from netbox.jobs import JobRunner

from .. import branching
from ..choices import MigrationStateChoices, RevisionStatusChoices
from ..constants import PENDING_VERDICT_REVISION_STATUSES
from ..models import MigrationRun, NetBoxScript, ScriptProject
from ..models.migration import migration_lock

logger = logging.getLogger('netbox.plugins.netbox_scripts.jobs')


class MigrationInventoryJob(JobRunner):
    """
    Report what migrating the built-in Custom Scripts would do, changing nothing.

    The report is recorded on the Job row, so it stays readable after the run.
    """

    class Meta:
        name = 'Custom Script migration inventory'

    def run(self, **kwargs):
        """Build the report, log its headline and findings, and record it on the Job."""
        # Staging reaches ingestion, which imports the jobs package, so the import is local.
        from ..migration import dialects, plan

        report = plan.build_report()
        self.job.data = report
        counts = report['dialects']
        self.logger.info(
            _(
                '{modules} module(s): {native} native, {legacy_import} on legacy imports, {report_style} report-style.'
            ).format(
                modules=len(report['modules']),
                native=counts[dialects.NATIVE],
                legacy_import=counts[dialects.LEGACY_IMPORT],
                report_style=counts[dialects.REPORT_STYLE],
            )
        )
        for finding in report['findings']:
            log = self.logger.error if finding['level'] == plan.BLOCKING else self.logger.warning
            log(finding['message'])
        self.logger.info(_('{count} Script Project(s) would be created.').format(count=len(report['projects'])))


class MigrationStagingJob(JobRunner):
    """
    Stage the built-in Custom Scripts as Projects, leaving the built-in feature authoritative.

    Every Project takes the manual activation policy, so nothing it stages serves anything. The
    result list is recorded on the Job row.
    """

    class Meta:
        name = 'Custom Script migration staging'

    @migration_lock()
    def run(self, **kwargs):
        """Refuse past the fence or on any blocking finding, then create and stage the Projects."""
        from ..migration import mapping, plan, source, staging

        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            detail = _('Refusing Custom Script migration staging, because {reason}').format(reason=reason)
            self.logger.error(detail)
            raise JobFailed()

        run = MigrationRun.current()
        if run and run.state not in (MigrationStateChoices.LEGACY, MigrationStateChoices.STAGING):
            self.logger.error(
                _(
                    'Refusing to stage anything. The migration is already in the {state} state, and '
                    'nothing may be staged once the cutover has begun.'
                ).format(state=run.state)
            )
            raise JobFailed()
        # State alone would take back a run an older build left reading staging with the fence
        # already closed. A frozen map says the capture happened whatever the state says.
        if run and mapping.recorded(run) is not None:
            self.logger.error(
                _(
                    'Refusing to stage anything. This migration has already captured the built-in feature, '
                    'so the cutover has begun even though the state does not say so.'
                )
            )
            raise JobFailed()

        modules = source.legacy_modules()
        # The report is the gate. Its reference sweep is the inventory's business, not staging's,
        # which is why the modules are supplied rather than read a second time.
        report = plan.build_report(modules=modules, check_existing_projects=True)
        if report['status'] == plan.BLOCKING:
            for finding in report['findings']:
                if finding['level'] == plan.BLOCKING:
                    self.logger.error(finding['message'])
            self.logger.error(
                _('Refusing to stage anything. Resolve every blocking finding above, then run this again.')
            )
            raise JobFailed()

        with migration_lock():
            # The schema refuses a second open run. The lock is what lets a concurrent job find the
            # first one and reuse it instead of being refused.
            run = MigrationRun.current() or MigrationRun.start(user=self.job.user)
        # The state moves before the work, not after, because a pass that fails partway has still
        # copied source into Projects, which is what the staging state means.
        if run.state == MigrationStateChoices.LEGACY:
            run.advance(MigrationStateChoices.STAGING)

        results = staging.stage(plan.group(modules), modules, run)
        self.job.data = {'projects': results}
        labels = dict(RevisionStatusChoices)
        staged = [result for result in results if not result.get('refused')]
        for result in results:
            if refusal := result.get('refused'):
                # The pass is not failed over this: the inventory is the gate on a whole run.
                self.logger.error(
                    _('Script Project {key} was not staged. {refusal}').format(key=result['key'], refusal=refusal)
                )
                continue
            status = result['revision_status']
            # Any status but materialized is one the revision already held when content addressing found it.
            # Whole sentences per branch: a translator cannot reorder a substituted fragment.
            if status == RevisionStatusChoices.MATERIALIZED or (
                status == RevisionStatusChoices.VALIDATING and result['processing_queued']
            ):
                template = (
                    _('Created project {key}, revision {revision_pk} is queued for validation.')
                    if result['created']
                    else _('Reused project {key}, revision {revision_pk} is queued for validation.')
                )
                message = template.format(key=result['key'], revision_pk=result['revision_pk'])
            else:
                template = (
                    _('Created project {key}, revision {revision_pk} is {label}.')
                    if result['created']
                    else _('Reused project {key}, revision {revision_pk} is {label}.')
                )
                message = template.format(key=result['key'], revision_pk=result['revision_pk'], label=labels[status])
            self.logger.info(message)
        pending = sum(1 for result in staged if result['revision_status'] in PENDING_VERDICT_REVISION_STATUSES)
        refused = len(results) - len(staged)
        self.logger.info(
            _(
                '{staged_count} Script Project(s) staged, none activated. '
                '{pending} awaiting a verdict, which each revision records. '
                '{refused} refused, each named above.'
            ).format(staged_count=len(staged), pending=pending, refused=refused)
        )


@contextmanager
def _logging_added_warnings(logger, run):
    """Log each warning the enclosed passes add to the run, also when one of them raises."""
    recorded = set(run.warnings) if run else set()
    try:
        yield
    finally:
        if run is not None:
            run.refresh_from_db(fields=('warnings',))
            for warning in run.warnings:
                if warning not in recorded:
                    logger.warning(warning)


class MigrationCutoverJob(JobRunner):
    """
    Cross the migration fence: capture every reference to replay, then close what a plugin can.

    Irreversible by policy rather than by mechanism. Nothing carrying history is deleted here, and
    re-running the job after a partial failure resumes rather than repeats.
    """

    class Meta:
        name = 'Custom Script migration cutover'

    @migration_lock()
    def run(self, **kwargs):
        """Refuse if the state or a running job forbids it, then capture and close."""
        from ..migration import cutover

        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            self.logger.error(_('Refusing the Custom Script migration cutover, because {reason}').format(reason=reason))
            raise JobFailed()

        run = MigrationRun.current()
        try:
            with _logging_added_warnings(self.logger, run):
                counts = cutover.enter_cutover(
                    run, accept_concurrent_workers=bool(kwargs.get('accept_concurrent_workers'))
                )
        except cutover.CutoverRefused as refusal:
            self.logger.error(str(refusal))
            raise JobFailed() from refusal

        run.refresh_from_db()
        self.logger.info(
            _(
                'Withdrew {permissions} permission(s) on the built-in feature, disabled '
                '{event_rules} Event Rule(s), cancelled {schedules} queued job(s), and deregistered '
                '{auto_sync} synchronization record(s).'
            ).format(
                permissions=counts['permissions'],
                event_rules=counts['event_rules'],
                schedules=counts['schedules'],
                auto_sync=counts['auto_sync'],
            )
        )
        if not run.step_done(cutover.STEP):
            # Everything but the queue is closed, so the honest report is what is still open.
            self.logger.warning(
                _(
                    "The cutover is incomplete. Review the warnings recorded on the migration run's page, resolve "
                    'any outstanding issues, then run this job again. Keep built-in Script submissions stopped in '
                    'the meantime.'
                )
            )
            return
        self.logger.info(
            _(
                'Captured permissions and Event Rules are withdrawn. Keep built-in Script submissions '
                'stopped while you activate the staged Projects and repoint references.'
            )
        )


class MigrationActivationJob(JobRunner):
    """
    Put the staged Projects into service, so the plugin serves and its Script rows exist.

    Runs after the fence and before the references move. Safe to run again: a serving project
    whose accepted source is not `valid` keeps what it serves, with its rows repaired.
    """

    class Meta:
        name = 'Custom Script migration activation'

    @migration_lock()
    def run(self, **kwargs):
        """Activate every staged Project, reporting each outcome rather than stopping at the first."""
        from ..migration import cutover

        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            self.logger.error(_('Refusing Custom Script migration activation, because {reason}').format(reason=reason))
            raise JobFailed()

        run = MigrationRun.current()
        try:
            results = cutover.activate_staged(run)
        except cutover.CutoverRefused as refusal:
            self.logger.error(str(refusal))
            raise JobFailed() from refusal

        self.job.data = {'projects': results}
        for result in results:
            self.logger.info(
                _('Project {project_key} {outcome}.').format(
                    project_key=result['project_key'], outcome=result['outcome'].rstrip('.')
                )
            )
        keys = [result['project_key'] for result in results]
        # One read of the rows that still exist, since a Project can be deleted while the pass runs.
        counts = ScriptProject.objects.filter(key__in=keys).aggregate(
            total=Count('pk'), serving=Count('active_revision_id')
        )
        published = NetBoxScript.objects.filter(project__key__in=keys).count()
        self.logger.info(
            _(
                '{serving} of {total} Script Project(s) are serving a revision, '
                'publishing {published} Script(s). Repoint the references next.'
            ).format(published=published, **counts)
        )


class MigrationReferencesJob(JobRunner):
    """
    Move every reference an installation holds onto the plugin's own rows.

    Runs after activation. Each part records its own completion, so a re-run continues rather
    than repeats, and a part that left work a later run could still do records none.
    """

    class Meta:
        name = 'Custom Script migration references'

    @migration_lock()
    def run(self, **kwargs):
        """Repoint the Event Rules and the permissions, reporting what could not move."""
        from ..migration import cutover, references

        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            self.logger.error(
                _('Refusing the Custom Script migration reference pass, because {reason}').format(reason=reason)
            )
            raise JobFailed()

        run = MigrationRun.current()
        try:
            with _logging_added_warnings(self.logger, run):
                rules = references.repoint_event_rules(run)
                permissions = references.repoint_permissions(run)
                # History before schedules, so preservation happens before anything new is created, and
                # both before the built-in rows are deleted, since a Script's jobs go with it.
                history = references.repoint_job_history(run)
                schedules = references.recreate_schedules(run)
        except cutover.CutoverRefused as refusal:
            self.logger.error(str(refusal))
            raise JobFailed() from refusal
        except JobTimeoutException:
            logger.exception('Custom Script migration reference pass timed out.')
            self.logger.error(_('The reference pass timed out. Run it again to complete the remaining work.'))
            # NetBox persists unhandled tracebacks, so raise a fresh timeout without private runtime details.
            raise JobTimeoutException('Migration reference pass timed out.') from None

        self.logger.info(
            _(
                'Repointed {actions} Event Rule action(s) and {sources} '
                'event source(s), putting {restored} rule(s) back into service, leaving '
                '{unresolved} withdrawn for a later run and {withdrawn} '
                'withdrawn for good.'
            ).format(
                actions=rules.get('actions', 0),
                sources=rules.get('sources', 0),
                restored=rules.get('restored', 0),
                unresolved=rules.get('unresolved', 0),
                withdrawn=rules.get('withdrawn', 0),
            )
        )
        left = permissions.get('constrained', 0) + permissions.get('unmappable', 0)
        self.logger.info(
            _(
                'Moved {swapped} permission(s) onto the plugin and split '
                '{split}, leaving {left} withdrawn for manual attention.'
            ).format(swapped=permissions.get('swapped', 0), split=permissions.get('split', 0), left=left)
        )
        self.logger.info(
            _(
                'Moved {moved} Job(s) of history onto the Scripts, leaving '
                '{unresolved} unresolved script(s), {outstanding} of them '
                'for a later run, {unfinished} script(s) with waiting or '
                'running Jobs, and {modules} module Job(s) where they are.'
            ).format(
                moved=history.get('moved', 0),
                unresolved=history.get('unresolved', 0),
                outstanding=history.get('outstanding', 0),
                unfinished=history.get('unfinished', 0),
                modules=history.get('modules', 0),
            )
        )
        self.logger.info(
            _(
                'Recreated {recreated} schedule(s), {shifted} of them '
                'starting now rather than when they were due, and skipped {skipped}, '
                '{outstanding} of which a later run could still recover.'
            ).format(
                recreated=schedules.get('recreated', 0),
                shifted=schedules.get('shifted', 0),
                skipped=schedules.get('skipped', 0),
                outstanding=schedules.get('outstanding', 0),
            )
        )
        if run.warnings:
            self.logger.info(
                _(
                    "See the migration run's page for the complete warning history, including warnings recorded by "
                    'earlier passes.'
                )
            )


class MigrationCleanupJob(JobRunner):
    """
    Delete the built-in Custom Scripts once every reference has moved onto the plugin's own rows.

    Runs last. A module something still refers to is left in place and named, and a refusal that no
    operator action would clear does not hold the run open.
    """

    class Meta:
        name = 'Custom Script migration cleanup'

    @migration_lock()
    def run(self, **kwargs):
        """Refuse until the history has moved, then retire every module that carries none."""
        from ..migration import cleanup, cutover

        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            self.logger.error(_('Refusing the Custom Script migration cleanup, because {reason}').format(reason=reason))
            raise JobFailed()

        run = MigrationRun.current()
        try:
            with _logging_added_warnings(self.logger, run):
                counts = cleanup.retire_legacy(run)
        except cutover.CutoverRefused as refusal:
            self.logger.error(str(refusal))
            raise JobFailed() from refusal

        self.job.data = counts
        self.logger.info(
            _(
                'Deleted {modules} built-in script module(s) and the '
                '{scripts} Script(s) under them, along with their stored source.'
            ).format(modules=counts.get('modules', 0), scripts=counts.get('scripts', 0))
        )
        if counts.get('retained'):
            self.logger.info(
                _(
                    '{retained} module(s) remain in place to preserve Job history that no replacement '
                    "Script can own. The migration run's page records the reasons."
                ).format(retained=counts['retained'])
            )
        if counts.get('blocked') or counts.get('unserved'):
            self.logger.info(
                _(
                    '{count} module(s) were left in place for now, and the migration remains open. Review the '
                    "warnings recorded on the migration run's page, resolve the outstanding issues, then run this "
                    'again.'
                ).format(count=counts.get('blocked', 0) + counts.get('unserved', 0))
            )
            return
        self.logger.info(
            _(
                'The migration is complete. {event_rules} Event Rule(s), '
                '{permissions} permission(s) and {jobs} Job(s) still '
                'name the built-in feature.'
            ).format(
                event_rules=counts.get('event_rules', 0),
                permissions=counts.get('permissions', 0),
                jobs=counts.get('jobs', 0),
            )
        )


class MigrationVerificationJob(JobRunner):
    """
    Report whether a migration landed, changing nothing.

    Safe to run at any state and as often as wanted. The report is recorded on the Job row, so it
    stays readable after the run.
    """

    class Meta:
        name = 'Custom Script migration verification'

    def run(self, **kwargs):
        """Build the report, log a line per check, and record it on the Job."""
        from ..migration import plan, verification

        report = verification.verify()
        self.job.data = report
        for check in report['checks']:
            log = {plan.BLOCKING: self.logger.error, plan.WARNING: self.logger.warning}.get(
                check['level'], self.logger.info
            )
            log(
                _('{name}: {message} (read from {source})').format(
                    name=check['name'], message=check['message'], source=check['source']
                )
            )
        self.logger.info(
            _('{count} check(s) ran and the migration reports {status}. This pass changed nothing.').format(
                count=len(report['checks']), status=report['status']
            )
        )
