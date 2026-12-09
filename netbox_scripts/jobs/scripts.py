"""Background job for Script runs."""

import logging
import pickle
import uuid

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import TemporaryUploadedFile, UploadedFile
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rq.timeouts import JobTimeoutException

from core.choices import JobStatusChoices
from core.exceptions import JobFailed
from core.models import Job, ObjectType
from netbox.jobs import JobRunner
from netbox.registry import registry
from utilities.rqworker import get_queue_for_model

from .. import branching
from ..execution.context import (
    RESOLUTION_FAILURES,
    PostCommitError,
    ScriptNotExecutableError,
    build_attribution_request,
    run_script,
)
from ..models import NetBoxScript, ScriptProjectRevision
from ..projects.validation import build_error_sanitizer, storage_failure_reason
from ..runtime.loader import revision_import_session, unload_revision
from ..runtime.resolution import resolve_script_class
from ..storage import config
from ..storage.exceptions import StorageError

logger = logging.getLogger('netbox.plugins.netbox_scripts.jobs')


class NetBoxScriptJob(JobRunner):
    """
    Run one Script against the revision its enqueue pinned.

    A one-shot run's revision is fixed when the run is requested, not when the worker picks it
    up, so a queued run executes the source the operator was looking at even if the project has
    moved on since. A recurring run pins nothing and resolves the active revision at each
    occurrence. A pin is recorded on the Job row as well as passed to the worker, which is what
    makes a finished Job say what it ran rather than only what it was called.

    Everything the run needs from the tree is read through the runtime tier, so the source is
    materialized and verified against its manifest before any of it is imported, and the
    revision is unloaded afterwards. Each run therefore imports fresh and module-level state
    cannot carry from one run into the next.

    Declared pip requirements are not checked, that is a later workstream.
    """

    class Meta:
        name = 'Run Script'

    @classmethod
    def enqueue_run(
        cls,
        script,
        *,
        data,
        commit,
        request=None,
        user=None,
        schedule_at=None,
        interval=None,
        notifications=None,
        event=None,
        input_summary=None,
        immediate=False,
        **kwargs,
    ):
        """
        Enqueue one run of a Script, immediately, at a given time, or on a recurrence.

        A one-shot run is pinned to the revision its project serves now, and the pinned identity
        is saved on the Job row inside the enqueueing transaction, so the queue can never run a
        task whose record of what it runs is missing. A recurring run is pinned to nothing and
        resolves the active revision at each occurrence. input_summary is recorded on the row
        and carried to each recurring successor. The script's own recorded metadata
        supplies the job timeout, and the notification policy unless one is given here. Raises
        ValidationError for a recorded or overridden setting a run cannot be queued with, for a
        disk-backed upload, which cannot travel to a worker, and for a recurrence carrying any
        upload, each before any row is written.
        An immediate run commits its Job row before executing, so the row is
        visible for the whole run and an interrupted run leaves it behind. Raises
        ScriptNotExecutableError when the script cannot run, which covers a disabled or retired
        script, a disabled project, and a project serving no revision, ValueError for an immediate
        run that also asks to be deferred or repeated, and RuntimeError for an immediate run
        started inside an open transaction.
        """
        if immediate and (schedule_at or interval):
            raise ValueError('An immediate run cannot also be deferred or repeated.')
        branching.require_safe_routing()
        if not script.is_executable:
            raise ScriptNotExecutableError(
                _('"{script}" cannot be run right now. {reason}').format(
                    script=script, reason=script.run_refusal_reason
                )
            )
        # JobRunner.handle() re-enqueues a periodic job with the same kwargs it received, so a
        # pin carried into a recurrence would execute one frozen revision forever, long after
        # the project moved on. A recurrence therefore resolves what is active at each run.
        revision = None if interval else script.project.active_revision
        payload = {
            'revision_id': revision.pk if revision else None,
            'revision_digest': revision.digest if revision else None,
            'module_path': script.module_path,
            'class_name': script.class_name,
            'commit': bool(commit),
            'event': event,
            'input_summary': input_summary,
        }
        job_timeout, policy = script.run_settings(notifications=notifications)
        if job_timeout:
            kwargs.setdefault('job_timeout', job_timeout)
        kwargs.setdefault('notifications', policy)
        if immediate:
            return cls._run_now(script, payload, data=data, request=request, user=user, **kwargs)
        return cls.enqueue(
            instance=script,
            user=user,
            data=data,
            request=request,
            schedule_at=schedule_at,
            interval=interval,
            # The resolution above collapses the two cases, so this is the only record of which.
            notifications_inherited=notifications is None,
            **payload,
            **kwargs,
        )

    @classmethod
    def enqueue(cls, *args, **kwargs):
        """
        Initialize both first occurrences and core-generated recurring successors.

        Raise ValidationError if the Script or its owner no longer exists, its execution settings are
        invalid, or its uploads are unsupported. NetBox records rescheduling failures on the preceding Job.
        """
        if kwargs.get('immediate'):
            raise ValueError('Use enqueue_run(immediate=True) for synchronous Script execution.')
        # Stop the recurrence if its original owner was deleted.
        if kwargs.pop('owner_deleted', False):
            raise ValidationError(
                _(
                    'The user who requested this schedule no longer exists. Recreate the schedule under an '
                    'appropriate account.'
                )
            )
        instance = kwargs.get('instance')
        script = NetBoxScript.objects.filter(pk=getattr(instance, 'pk', None)).select_related('project').first()
        if script is None:
            raise ValidationError(_('The Script no longer exists, so the run cannot be scheduled.'))
        kwargs['instance'] = script
        # Core rebuilds a successor with the row's own notifications, so setdefault cannot reach it.
        # A run queued before this flag carries none, and inherited is what it was.
        inherited = bool(kwargs.get('interval')) and kwargs.get('notifications_inherited', True)
        job_timeout, policy = script.run_settings(notifications=None if inherited else kwargs.get('notifications'))
        kwargs.setdefault('job_timeout', job_timeout)
        if inherited:
            kwargs['notifications'] = policy
        else:
            kwargs.setdefault('notifications', policy)
        if kwargs.get('interval'):
            kwargs['revision_id'] = None
            kwargs['revision_digest'] = None
        payload = {
            'revision_id': kwargs.get('revision_id'),
            'revision_digest': kwargs.get('revision_digest'),
            'module_path': kwargs.get('module_path', script.module_path),
            'class_name': kwargs.get('class_name', script.class_name),
            'commit': bool(kwargs.get('commit', script.commit_default)),
            'event': kwargs.get('event'),
            # Core queues each successor with the finished task's kwargs, which is how the summary reaches it.
            'input_summary': kwargs.get('input_summary'),
        }
        kwargs.update(payload)
        # Refused before the row exists, not from the commit callback, which would leave a Job nothing will ever run.
        uploads = list((kwargs.get('data') or {}).values())
        carried = getattr(kwargs.get('request'), 'FILES', None) or {}
        if hasattr(carried, 'lists'):
            # Not values(), which reports only the last file under a repeated name.
            uploads.extend(upload for _field, group in carried.lists() for upload in group)
        else:
            # runcustomscript builds its request with a plain dict, which has no lists().
            uploads.extend(carried.values())
        # Core queues each successor with these same file objects, after an occurrence may have read or closed them.
        if kwargs.get('interval') and any(isinstance(upload, UploadedFile) for upload in uploads):
            raise ValidationError(
                _(
                    'File uploads are not supported for recurring runs, so nothing was queued. Remove the '
                    'upload or run the Script once.'
                )
            )
        # rq pickles the task and cannot pickle a disk-backed upload.
        if any(isinstance(upload, TemporaryUploadedFile) for upload in uploads):
            raise ValidationError(
                _(
                    'This request carries an upload held in a temporary file. A background Script '
                    'run supports only an upload small enough to stay in memory, so nothing was '
                    'queued.'
                )
            )
        with transaction.atomic():
            job = super().enqueue(*args, **kwargs)
            job.data = cls._row_data(payload)
            job.save(update_fields=('data',))
        return job

    @classmethod
    def handle(cls, job, *args, **kwargs):
        """Refresh the queued Job's owner before delegating execution to NetBox."""
        if job.user_id is not None:
            # Refresh the queued owner before NetBox starts, reschedules or saves the Job.
            job.user = get_user_model().objects.filter(pk=job.user_id).first()
            if job.user is None:
                kwargs['owner_deleted'] = True
        super().handle(job, *args, **kwargs)

    @classmethod
    def _run_now(cls, script, payload, *, data, request, user, **kwargs):
        """
        Save a pinned Job row, then run the script in this process.

        The save is durable: the row is committed and visible for the whole run, and a caller
        holding an open transaction is refused with RuntimeError. A declared job timeout is
        dropped, since no worker exists to enforce one. Re-raises anything that tears the
        process down, after recording it on the row.
        """
        # Popped here rather than left to run()'s catch-all, where the discard would be invisible.
        kwargs.pop('job_timeout', None)
        # Core's enqueue() runs the handler before returning and accepts no data, so its row and
        # this pin could only be written in two steps with the script executing between them. The
        # row is built here instead, so one INSERT carries the pin, and job_id mirrors core's own
        # immediate call. This is the plugin's one copy of a core model's construction, so it is
        # recorded as an upstream ask in docs/development/netbox-internals.md.
        object_type = ObjectType.objects.get_for_model(script, for_concrete_model=False)
        job = Job(
            object_type=object_type,
            object_id=script.pk,
            name=kwargs.pop('name', None) or cls.name,
            status=JobStatusChoices.STATUS_PENDING,
            user=user,
            job_id=uuid.uuid4(),
            queue_name=kwargs.pop('queue_name', None) or get_queue_for_model(object_type.model),
            notifications=kwargs.pop('notifications'),
            data=cls._row_data(payload),
        )
        # Record the Job's source and system classification as JobRunner.enqueue() does.
        # TODO: Remove this check once NetBox v4.8 is the minimum supported version.
        if hasattr(Job, 'source'):
            job.source = kwargs.pop('source', None) or cls.source
            is_system = kwargs.pop('is_system', None)
            job.is_system = cls in registry['system_jobs'] if is_system is None else is_system
        job.full_clean()
        with transaction.atomic(durable=True):
            job.save()
        try:
            cls.handle(job_id=str(job.job_id), job=job, data=data, request=request, **payload, **kwargs)
        except BaseException:
            # handle() terminates the row itself for every Exception, so reaching here means the
            # process is going down and the row would otherwise read running for good.
            if job.status not in JobStatusChoices.TERMINAL_STATE_CHOICES:
                job.terminate(status=JobStatusChoices.STATUS_ERRORED, error=str(_('The run was interrupted.')))
            raise
        return job

    @staticmethod
    def _row_data(payload):
        """Return the payload for the Job row, with an Event Rule's context cut to its reference."""
        # The task keeps the whole event, but anyone holding core.view_job reads the row.
        event = payload.get('event')
        if not event:
            return dict(payload)
        reference = ('event_rule_id', 'event_rule', 'event_type', 'object_type', 'object_id')
        return {**payload, 'event': {key: value for key, value in event.items() if key in reference}}

    def run(
        self,
        *,
        revision_id=None,
        revision_digest=None,
        module_path,
        class_name,
        data,
        commit,
        request=None,
        event=None,
        owner_deleted=False,
        **kwargs,
    ):
        """Resolve the class out of its revision and run it, recording the result."""
        # Enqueue-time safety does not carry, the job may run much later on another pod.
        if reason := branching.unsafe_routing_reason():
            self.logger.error(_('Refusing to run a Script, because {reason}').format(reason=reason))
            raise JobFailed()
        if owner_deleted:
            self.logger.error(_('The user who requested this run no longer exists, so it was not run.'))
            raise JobFailed()
        # Enabled is the administrator's field, so turning it off has to stop a run that was
        # already queued. A pinned revision is deliberately not rechecked: the point of
        # pinning is that a run executes the source it was requested against.
        script = NetBoxScript.objects.filter(pk=self.job.object_id).first()
        if script is not None and not (script.enabled and script.project.enabled):
            self.logger.error(
                _('"{script}" was disabled after this run was requested, so it was not run.').format(script=script)
            )
            raise JobFailed()
        revision = self._revision_for(revision_id, script, module_path, class_name)
        if revision_id is None:
            # Saved before the import, so a running or failed occurrence names the revision it resolved.
            self.job.data = {**(self.job.data or {}), 'revision_id': revision.pk, 'revision_digest': revision.digest}
            self.job.save(update_fields=('data',))

        storage_key = str(revision.project.storage_key)
        sanitize = build_error_sanitizer(storage_key, revision.digest)
        self.logger.info(
            _('Running {module_path}.{class_name} from revision {digest}.').format(
                module_path=module_path, class_name=class_name, digest=revision.digest[:12]
            )
        )
        try:
            with revision_import_session(storage_key, revision.digest):
                try:
                    script_class = self._resolve(revision, storage_key, module_path, class_name, sanitize)
                    self._run_class(
                        script_class,
                        data=data,
                        commit=commit,
                        request=request,
                        revision=revision,
                        sanitize=sanitize,
                        event=event,
                    )
                finally:
                    unload_revision(storage_key, revision.digest)
        except JobFailed:
            raise
        except PostCommitError as error:
            self.logger.error(
                sanitize(
                    _(
                        'The Script finished and its database changes were committed, but post-commit processing '
                        'failed: {error}'
                    ).format(error=error)
                )
            )
            raise JobFailed() from error
        except Exception as error:
            # The run log already carries the detail, so this line only fails the Job.
            self.logger.error(sanitize(_('The Script run failed: {error}').format(error=error)))
            raise JobFailed() from error

    def _revision_for(self, revision_id, script, module_path, class_name):
        """Return the revision this run executes, failing the Job when there is not one."""
        if revision_id is None:
            # A recurrence carries no pin, so each occurrence runs what the project serves now.
            revision = script.project.active_revision if script is not None else None
            if revision is None:
                self.logger.error(
                    _(
                        'This recurring run has no active revision to resolve, so {module_path}.{class_name} '
                        'was not run. Its project is serving nothing, or the Script is gone.'
                    ).format(module_path=module_path, class_name=class_name)
                )
                raise JobFailed()
            return revision
        revision = ScriptProjectRevision.objects.filter(pk=revision_id).first()
        if revision is None:
            self.logger.error(
                _(
                    'The revision this run was pinned to no longer exists, so {module_path}.{class_name} '
                    'cannot be run as it was requested.'
                ).format(module_path=module_path, class_name=class_name)
            )
            raise JobFailed()
        return revision

    def _resolve(self, revision, storage_key, module_path, class_name, sanitize):
        """Return the pinned class, failing the Job when this revision cannot supply it."""
        try:
            return resolve_script_class(
                storage_key,
                revision.digest,
                discovered_scripts=revision.discovered_scripts,
                project_key=revision.project.key,
                module_path=module_path,
                class_name=class_name,
                storage=config.get_storage(),
                manifest=revision.manifest,
                passthrough=(JobTimeoutException,),
            )
        except RESOLUTION_FAILURES as error:
            detail = sanitize(
                _('Revision {digest} cannot supply {module_path}.{class_name}: {error}').format(
                    digest=revision.digest[:12], module_path=module_path, class_name=class_name, error=error
                )
            )
            self.logger.error(detail)
            raise JobFailed() from error
        except (StorageError, OSError) as error:
            logger.exception('Could not load Script %s from revision %s.', self.job.object_id, revision.pk)
            detail = _('The run could not reach the source it was pinned to: {error}').format(
                error=storage_failure_reason(error)
            )
            self.logger.error(detail)
            raise JobFailed() from error

    def _run_class(self, script_class, *, data, commit, request, revision, sanitize, event=None):
        """Run one resolved class, recording its log and output on the Job either way."""
        # Migrated schedules retain their owner but not the original request.
        # Leave the request context of Event Rule runs unchanged, as in NetBox.
        if request is None and event is None and self.job.user is not None:
            request = build_attribution_request(self.job.user)
        instance = script_class()
        instance.request = request  # cloud-compat: ok, the run's copy of the request, and a Script is never queued
        instance.event = event
        values = dict(data)
        # The next occurrence reuses this data. Pickling as rq does, unlike deepcopy, keeps QuerySet results.
        if self.job.interval:
            values = pickle.loads(pickle.dumps(values, protocol=pickle.HIGHEST_PROTOCOL))
        # Cleaned values win. A request file only fills a name the cleaned values do not carry.
        for name, uploaded in getattr(request, 'FILES', {}).items():
            values.setdefault(name, uploaded)
        try:
            run_script(instance, data=values, commit=commit, request=request)
        finally:
            # A traceback names the file it was raised in, and that file lives in the runtime
            # cache under the storage key and digest, so the run's own identities are stripped
            # from its log and output here, before the record leaves this context.
            record = instance.get_job_data()
            sanitized = {
                'log': [{**entry, 'message': sanitize(entry.get('message'))} for entry in record.get('log', [])],
                'output': sanitize(record['output']) if isinstance(record.get('output'), str) else record.get('output'),
            }
            # The result joins the pin rather than replacing it, so a finished Job still says
            # which revision and which class it ran, not only what came out.
            self.job.data = {
                **(self.job.data or {}),
                **sanitized,
                'revision_digest': revision.digest,
            }
