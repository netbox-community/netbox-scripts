"""Background jobs that reconcile, refresh and validate Script Projects."""

import logging

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rq.exceptions import ShutDownImminentException
from rq.timeouts import JobTimeoutException

from core.exceptions import JobFailed
from netbox.jobs import JobRunner

from .. import branching
from ..choices import ActivationPolicyChoices, RevisionStatusChoices
from ..constants import ACTIVATABLE_REVISION_STATUSES, VALIDATION_JOB_TIMEOUT, VERDICT_REVISION_STATUSES
from ..models import ScriptProject, ScriptProjectRevision
from ..projects import activation
from ..projects.validation import (
    ValidationStateError,
    build_error_sanitizer,
    storage_failure_reason,
    validate_revision,
    validation_failure_reason,
)
from ..runtime.exceptions import ScriptFileImportError
from ..storage import service
from ..storage.exceptions import (
    ProjectVanishedError,
    RevisionVanishedError,
    StorageConfigurationError,
    StorageError,
)
from ..storage.locks import project_lock
from ..storage.service import require_default_database

logger = logging.getLogger('netbox.plugins.netbox_scripts.jobs')

# Storage operations raise typed deletion errors, and direct ORM reads raise DoesNotExist.
VANISHED_EXCEPTIONS = (
    ProjectVanishedError,
    RevisionVanishedError,
    ScriptProject.DoesNotExist,
    ScriptProjectRevision.DoesNotExist,
)


class ProjectReconciliationJob(JobRunner):
    """
    Rebuild one project's source from its Data Source directory and drive it to a verdict.

    The directory is read when this runs rather than when it was enqueued, and unchanged content
    resolves to the revision an earlier run created. Queueing is not deduplicated, so the revision
    can carry a second validation Job. The lease lets only one of them validate it. The run that
    loses the claim reports the verdict the other run recorded, or fails while none is recorded yet.

    Per project rather than per Data Source, so one project's failure leaves its siblings to
    reconcile on their own.

    Once the directory is staged, the Job's data names the revision as revision_id and the validation Job it queued,
    if any, as validation_job_id.
    """

    class Meta:
        name = 'Script Project source reconciliation'

    @classmethod
    def enqueue_reconciliation(cls, project):
        """
        Enqueue one project's reconciliation with its pk persisted on the Job row.

        The pk travels in the payload rather than as an instance link. The atomic block nests
        inside any caller transaction, so the Job and its payload commit together and the queue
        can never run a task whose payload is missing.
        """
        # In the payload: Job.clean() refuses an object type without the jobs feature.
        payload = {'project_id': project.pk}
        with transaction.atomic():
            job = cls.enqueue(**payload)
            job.data = payload
            job.save(update_fields=('data',))
        return job

    def run(self, project_id=None, **kwargs):
        """Recheck routing safety, then stage the project's current directory as a revision."""
        # Ingestion imports the validation job from this package, so the import is local.
        from ..projects import ingestion

        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            detail = _('Refusing Script Project reconciliation, because {reason}').format(reason=reason)
            self.logger.error(detail)
            raise JobFailed()
        try:
            project = ScriptProject.objects.get(pk=project_id)
            staged = ingestion.ingest_data_source(project)
            # _accept_source() moves the pointer and the intent flag with a queryset update, which
            # leaves this instance behind, and the branches below read both.
            project.refresh_from_db()
        except VANISHED_EXCEPTIONS:
            if ScriptProject.objects.filter(pk=project_id).exists():
                raise
            self.logger.info(
                _('Script Project {project_id} no longer exists, nothing to reconcile.').format(project_id=project_id)
            )
            return
        except (StorageError, StorageConfigurationError, OSError) as error:
            if replacement := storage_failure_reason(error):
                logger.exception('Could not reconcile the source of Script Project %s.', project.pk)
            detail = _('Reconciling the source of "{project}" failed and needs another run: {error}').format(
                project=project, error=replacement or error
            )
            self.logger.error(detail)
            raise JobFailed() from error

        revision = staged.revision
        self.job.data = {
            **(self.job.data or {}),
            'revision_id': revision.pk,
            'validation_job_id': staged.processing_job.pk if staged.processing_job else None,
        }
        # Only a rejected staging attempt lacks a digest, so any other INVALID revision failed validation.
        if revision.status == RevisionStatusChoices.INVALID and not revision.digest:
            self.logger.warning(
                _('The synchronized source cannot be stored, {count} problem(s) recorded.').format(
                    count=len(revision.validation_errors)
                )
            )
        elif revision.status == RevisionStatusChoices.INVALID:
            self.logger.warning(
                _('Revision {digest} already failed validation, {count} problem(s) recorded.').format(
                    digest=revision.digest[:12], count=len(revision.validation_errors)
                )
            )
        elif revision.status == RevisionStatusChoices.MATERIALIZED:
            self.logger.info(
                _('Revision {digest} is staged and queued for validation.').format(digest=revision.digest[:12])
            )
        elif revision.pk == project.active_revision_id:
            self.logger.info(_('The source has not changed, this project already serves it.'))
        elif revision.status in ACTIVATABLE_REVISION_STATUSES:
            if project.activation_policy == ActivationPolicyChoices.MANUAL and not project.source_activation_pending:
                self.logger.info(
                    _('Revision {digest} already holds a verdict and is waiting for an operator.').format(
                        digest=revision.digest[:12]
                    )
                )
            else:
                self.logger.info(
                    _('Revision {digest} already holds a verdict and is queued for activation.').format(
                        digest=revision.digest[:12]
                    )
                )
        else:
            template = (
                _('Revision {digest} is queued for validation again, because its validation lease expired.')
                if staged.processing_job is not None
                else _('Revision {digest} matches the source and another run owns it.')
            )
            self.logger.info(template.format(digest=revision.digest[:12]))


class ProjectScriptFileRefreshJob(JobRunner):
    """
    Restage one project's stored source under its current script file configuration.

    A revision freezes the project's enabled declarations into its script file snapshot at
    staging time, so changing the selection has no effect until something restages. A Data
    Source-backed project gets that from a reconciliation, and an uploaded one only from here.

    The content is read when this runs rather than when it was enqueued, so two saves in
    quick succession are not a correctness problem: the second resolves to the revision the
    first created. Queueing is not deduplicated, so the lease settles which run validates that
    revision. The run that loses the claim reports the verdict the other run recorded, or fails
    while none is recorded yet.
    """

    class Meta:
        name = 'Script Project script file refresh'

    @classmethod
    def enqueue_refresh(cls, project):
        """
        Enqueue one project's script file refresh with its pk persisted on the Job row.

        The pk travels in the payload rather than as an instance link. The atomic block nests
        inside any caller transaction, so the Job and its payload commit together and the queue
        can never run a task whose payload is missing.
        """
        # In the payload: Job.clean() refuses an object type without the jobs feature.
        payload = {'project_id': project.pk}
        with transaction.atomic():
            job = cls.enqueue(**payload)
            job.data = payload
            job.save(update_fields=('data',))
        return job

    def run(self, project_id=None, **kwargs):
        """Recheck routing safety, then restage the stored tree under the current selection."""
        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            detail = _('Refusing a Script Project script file refresh, because {reason}').format(reason=reason)
            self.logger.error(detail)
            raise JobFailed()
        from ..projects.ingestion import queue_revision_processing

        try:
            project = ScriptProject.objects.get(pk=project_id)
            with project_lock(project.storage_key, using=require_default_database(project)):
                # latest_stored_revision() reads a project deleted while this waited as one holding no source.
                project.refresh_from_db()
                source = project.latest_stored_revision()
                if source is None:
                    self.logger.info(
                        _(
                            '"{project}" holds no stored source yet, so its selection applies to its next revision.'
                        ).format(project=project)
                    )
                    return
                staged = service.refresh_revision_script_files(source)
                processing_job = queue_revision_processing(staged.revision)
        except VANISHED_EXCEPTIONS:
            if ScriptProject.objects.filter(pk=project_id).exists():
                raise
            self.logger.info(
                _('Script Project {project_id} no longer exists, nothing to refresh.').format(project_id=project_id)
            )
            return
        except (StorageError, StorageConfigurationError, OSError) as error:
            if replacement := storage_failure_reason(error):
                logger.exception('Could not refresh the Script Files of Script Project %s.', project.pk)
            detail = _('Refreshing the script files of "{project}" failed and needs another run: {error}').format(
                project=project, error=replacement or error
            )
            self.logger.error(detail)
            raise JobFailed() from error

        revision = staged.revision
        if revision.status == RevisionStatusChoices.MATERIALIZED:
            self.logger.info(
                _('Revision {digest} is staged and queued for validation.').format(digest=revision.digest[:12])
            )
        elif revision.status == RevisionStatusChoices.VALIDATING:
            template = (
                _('Revision {digest} is queued for validation again, because its validation lease expired.')
                if processing_job is not None
                else _('Revision {digest} matches this selection and another run owns it.')
            )
            self.logger.info(template.format(digest=revision.digest[:12]))
        elif revision.pk == project.active_revision_id:
            self.logger.info(_('The selection has not changed, this project already serves it.'))
        else:
            self.logger.info(
                _('Revision {digest} already holds a verdict for this selection.').format(digest=revision.digest[:12])
            )


class RevisionValidationJob(JobRunner):
    """
    Drive one revision to a validation verdict inside a worker.

    Imports run in this process, so the worker is the isolated execution environment, and
    the rq job timeout bounds a run while the longer lease in the revision row hands the
    claim on if this worker dies without a trace. Environment
    trouble fails the job and leaves the revision claimable again, a verdict is recorded
    by the validation service itself.
    """

    class Meta:
        name = 'Revision validation'

    @classmethod
    def enqueue_validation(cls, revision, **kwargs):
        """
        Enqueue one revision's validation with the revision pk persisted on the Job row.

        The atomic block nests inside any caller transaction, so the Job and its payload
        commit or roll back with whatever staged the revision, and the queue handoff in
        Job.enqueue()'s commit hook can never run a task whose payload is missing. The rq
        job timeout travels with the enqueue, it stays below the reclaim lease by the
        margin constants.py documents.
        """
        branching.require_safe_routing()
        require_default_database(revision)
        payload = {'revision_pk': revision.pk}
        with transaction.atomic():
            job = cls.enqueue(job_timeout=VALIDATION_JOB_TIMEOUT, **payload, **kwargs)
            job.data = payload
            job.save(update_fields=('data',))
        return job

    def run(self, revision_pk=None, **kwargs):
        """Recheck routing safety, then validate. Anything but a verdict or a deleted revision fails the job."""
        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            detail = _('Refusing revision validation, because {reason}').format(reason=reason)
            self.logger.error(detail)
            raise JobFailed()
        try:
            revision = ScriptProjectRevision.objects.select_related('project').get(pk=revision_pk)
            # Kept for the error handler, which must not re-read a project deleted in the meantime.
            storage_key = str(revision.project.storage_key)
            if revision.status not in VERDICT_REVISION_STATUSES:
                revision = validate_revision(
                    revision, job=self.job, passthrough=(JobTimeoutException, ShutDownImminentException)
                )
        except VANISHED_EXCEPTIONS:
            if ScriptProjectRevision.objects.filter(pk=revision_pk).exists():
                raise
            self.logger.info(
                _('Revision {revision_pk} no longer exists, nothing to validate.').format(revision_pk=revision_pk)
            )
            return
        except ValidationStateError as error:
            # A verdict another Job recorded since the read above refuses the claim, as a deletion does.
            revision = ScriptProjectRevision.objects.filter(pk=revision_pk).first()
            if revision is None:
                self.logger.info(
                    _('Revision {revision_pk} no longer exists, nothing to validate.').format(revision_pk=revision_pk)
                )
                return
            if revision.status not in VERDICT_REVISION_STATUSES:
                self.logger.error(str(error))
                raise JobFailed() from error
        except (ScriptFileImportError, ModuleNotFoundError, StorageError, OSError) as error:
            # A deleted project's cleanup job can reclaim the stored tree before this run reads it.
            if not ScriptProjectRevision.objects.filter(pk=revision_pk).exists():
                self.logger.info(
                    _('Revision {revision_pk} no longer exists, nothing to validate.').format(revision_pk=revision_pk)
                )
                return
            # An expected environment failure: the claim was rolled back, the revision is
            # claimable again, and the failed job carries the sanitized reason. The message
            # is rendered up front, because the job log records it verbatim.
            sanitize = build_error_sanitizer(storage_key, revision.digest)
            detail = sanitize(
                _('Revision validation could not complete and needs another run: {reason}').format(
                    reason=validation_failure_reason(error)
                )
            )
            self.logger.error(detail)
            raise JobFailed() from error
        except JobTimeoutException:
            logger.exception('Validation of revision %s timed out.', revision_pk)
            self.logger.error(_('Revision validation timed out and needs another run.'))
            # NetBox persists unhandled tracebacks, so raise a fresh timeout without private runtime details.
            raise JobTimeoutException('Revision validation timed out.') from None
        if revision.status == RevisionStatusChoices.INVALID:
            self.logger.warning(
                _('The revision is invalid, {count} problem(s) recorded.').format(count=len(revision.validation_errors))
            )
            return
        self.logger.info(_('The revision validated as {status}.').format(status=revision.status))
        self._activate_if_requested(revision)

    def _activate_if_requested(self, revision):
        """Activate only the currently accepted source under its current policy and declaration snapshot."""
        try:
            result = activation.activate_revision(revision, automatic=True)
        except VANISHED_EXCEPTIONS:
            if ScriptProjectRevision.objects.filter(pk=revision.pk).exists():
                raise
            self.logger.info(
                _('Revision {revision_pk} no longer exists, nothing to activate.').format(revision_pk=revision.pk)
            )
            return
        except (StorageError, OSError) as error:
            if replacement := storage_failure_reason(error):
                logger.exception(
                    'Could not activate revision %s of Script Project %s.', revision.pk, revision.project_id
                )
            # A deleted project's cleanup job can reclaim the stored tree before activation takes the project lock.
            if not ScriptProjectRevision.objects.filter(pk=revision.pk).exists():
                self.logger.info(
                    _('Revision {revision_pk} no longer exists, nothing to activate.').format(revision_pk=revision.pk)
                )
                return
            if replacement:
                detail = _('The revision validated but could not be activated: {reason}').format(reason=replacement)
            else:
                logger.warning(
                    'Revision %s of Script Project %s cannot be activated: %r', revision.pk, revision.project_id, error
                )
                detail = _('The revision validated but could not be activated. Check the server logs for details.')
            self.logger.error(detail)
            raise JobFailed() from error
        if result is None:
            self.logger.info(
                _('Leaving the active revision unchanged. This source is superseded or needs manual approval.')
            )
        else:
            self.logger.info(_('The revision is now the active revision of its project.'))
