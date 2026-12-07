"""Background jobs for Script Project storage cleanup."""

from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.choices import JobIntervalChoices, JobStatusChoices
from core.exceptions import JobFailed
from netbox.jobs import JobRunner, system_job

from .. import branching
from ..constants import STALLED_CLEANUP_GRACE_SECONDS
from ..models import ScriptProjectRevision
from ..storage import config, store
from ..storage.exceptions import StorageConfigurationError, StorageError
from ..storage.locks import project_lock


class ProjectStorageCleanupJob(JobRunner):
    """
    Remove one deleted revision's stored content.

    The database rows are gone by the time this runs, so the job carries everything deletion
    needs: the storage key, the digest, and the manifest's file paths. Deletion is by exact key
    and tolerates content that is already gone, so a run that failed partway finishes the
    remainder. A failure lands as a failed Job whose log names what was left behind. The
    reference recheck and the removal both happen under the project lock.
    """

    class Meta:
        name = 'Script Project storage cleanup'

    @classmethod
    def enqueue_cleanup(cls, *, storage_key, digest, paths):
        """
        Enqueue one revision's cleanup with its payload persisted on the Job row.

        The Job row keeps the durable copy of what has to be removed, so a lost queue task still
        leaves a pending Job carrying its own inventory. The atomic block nests inside any caller
        transaction, so the Job and its payload commit or roll back together.
        """
        payload = {'storage_key': str(storage_key), 'digest': digest, 'paths': list(paths)}
        # Not only in RQ kwargs: those live in the queue, and the naming rows go with the delete.
        with transaction.atomic():
            job = cls.enqueue(**payload)
            job.data = payload
            job.save(update_fields=('data',))
        return job

    def run(self, storage_key, digest, paths, **kwargs):
        """Recheck routing safety and references, then remove the named keys, failing on what is left."""
        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            detail = _(
                'Refusing storage cleanup and leaving source in the store, because {reason} '
                'Removing it could take away content another schema still serves: {storage_key} {digest}'
            ).format(reason=reason, storage_key=storage_key, digest=digest)
            self.logger.error(detail)
            raise JobFailed()
        # The recheck and the removal it authorizes have to be one indivisible step. A staging
        # call that creates a referencing row between them would otherwise have its content
        # deleted out from under it, which is why the project lock covers both and why staging
        # takes the same lock across its write.
        with project_lock(storage_key):
            # The digest can be re-staged under a new script file configuration between the
            # delete that recorded this job and this run. Content a current revision references
            # is left in place and the run succeeds, since there is nothing left to reclaim.
            if ScriptProjectRevision.objects.filter(project__storage_key=storage_key, digest=digest).exists():
                self.logger.info(
                    _(
                        'Leaving stored content in place, a current revision references it again: '
                        '{storage_key} {digest}'
                    ).format(storage_key=storage_key, digest=digest)
                )
                return
            try:
                storage = config.get_storage()
                store.delete_revision(storage, storage_key, digest, paths)
            except (OSError, StorageError, StorageConfigurationError) as error:
                # An unreachable backend or a missing storage entry is an expected operational
                # failure. The job log carries the detail, and the failed status plus the payload
                # persisted in data are what an operator retries from. The
                # message is rendered up front, because the job log records it verbatim rather
                # than interpolating lazy logging arguments.
                detail = _('Storage cleanup left content in the store: {storage_key} {digest}: {error}').format(
                    storage_key=storage_key, digest=digest, error=error
                )
                self.logger.error(detail)
                raise JobFailed() from error


@system_job(interval=JobIntervalChoices.INTERVAL_DAILY)
class ProjectStorageSweepJob(JobRunner):
    """
    Report revision content an unfinished cleanup left in the store, reclaiming nothing.

    Rechecks each stalled cleanup under the project lock and records four groups on its own
    Job row: stranded, reclaimed, referenced and unreadable. Scoped to content a cleanup Job
    names.
    """

    class Meta:
        name = 'Script Project storage sweep'

    def run(self, **kwargs):
        """Classify every stalled cleanup, record the report, and log what is stranded."""
        grouped, unreadable = self._candidates()
        report = {'stranded': [], 'reclaimed': [], 'referenced': [], 'unreadable': unreadable}
        # Bound to RQ_DEFAULT_TIMEOUT, which a system job cannot raise, so the row is given the
        # report before the loop and the dict is mutated in place. A pass killed partway is
        # terminated with a full save, which then persists whatever it had classified.
        self.job.data = report
        for (storage_key, digest), candidate in grouped.items():
            self._classify(storage_key, digest, candidate, report)
        for entry in report['stranded']:
            self.logger.warning(
                _(
                    'Stranded revision content, {paths_count} file(s) from cleanup Job(s) '
                    '{jobs}: {storage_key} {digest}'
                ).format(
                    paths_count=len(entry['paths']),
                    jobs=entry['jobs'],
                    storage_key=entry['storage_key'],
                    digest=entry['digest'],
                )
            )
        self.logger.info(
            _(
                '{stranded} stranded, {reclaimed} already reclaimed, '
                '{referenced} referenced again, {unreadable} unreadable.'
            ).format(
                stranded=len(report['stranded']),
                reclaimed=len(report['reclaimed']),
                referenced=len(report['referenced']),
                unreadable=len(report['unreadable']),
            )
        )

    @staticmethod
    def _stalled_cleanups():
        """Return every cleanup Job that has not finished reclaiming the content it names."""
        cutoff = timezone.now() - timedelta(seconds=STALLED_CLEANUP_GRACE_SECONDS)
        # An enqueued cleanup gets the grace period, since it may be waiting its turn or running
        # right now. One that errored or failed has already reported leaving content behind.
        waiting = Q(status__in=JobStatusChoices.ENQUEUED_STATE_CHOICES, created__lt=cutoff)
        gave_up = Q(status__in=(JobStatusChoices.STATUS_ERRORED, JobStatusChoices.STATUS_FAILED))
        # Oldest first, so a pass cut short by the timeout leaves the most stale content named.
        return ProjectStorageCleanupJob.get_jobs().filter(waiting | gave_up).order_by('created')

    def _candidates(self):
        """Group stalled cleanups by the content they name, and list those naming none."""
        grouped, unreadable = {}, []
        for job in self._stalled_cleanups():
            payload = job.data or {}
            storage_key, digest, paths = payload.get('storage_key'), payload.get('digest'), payload.get('paths')
            if not (storage_key and digest and paths):
                self.logger.warning(
                    _('Cleanup Job {job_pk} carries no payload naming content to reclaim.').format(job_pk=job.pk)
                )
                unreadable.append(job.pk)
                continue
            # A project cascade enqueues one cleanup per row and rows can share a tree, so
            # several Jobs reach here naming one digest. Grouping is what keeps the report
            # counting stored trees rather than Job rows.
            candidate = grouped.setdefault((storage_key, digest), {'jobs': [], 'paths': set()})
            candidate['jobs'].append(job.pk)
            candidate['paths'].update(paths)
        return grouped, unreadable

    def _classify(self, storage_key, digest, candidate, report):
        """Record one stored tree under the outcome its content is actually in."""
        entry = {'jobs': sorted(candidate['jobs']), 'storage_key': storage_key, 'digest': digest}
        try:
            # The recheck the cleanup job makes, needing the same lock for the same reason.
            with project_lock(storage_key):
                if ScriptProjectRevision.objects.filter(project__storage_key=storage_key, digest=digest).exists():
                    report['referenced'].append(entry)
                    return
                present = store.present_keys(config.get_storage(), storage_key, digest, candidate['paths'])
        except (OSError, StorageError) as error:
            # One unreachable project must not end the sweep.
            self.logger.warning(
                _('Could not inspect the content Job(s) {jobs} name: {error}').format(jobs=entry['jobs'], error=error)
            )
            report['unreadable'].extend(entry['jobs'])
            return
        if present:
            report['stranded'].append({**entry, 'paths': present})
        else:
            report['reclaimed'].append(entry)
