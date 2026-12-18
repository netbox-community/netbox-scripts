"""The irreversible step: capture what the later steps replay, then close what a plugin can."""

import contextlib
import datetime
import decimal
import logging

import django_rq
import netaddr
from django.db import models, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rq.exceptions import NoSuchJobError
from rq.job import Job as RQJob

from core.choices import JobNotificationChoices, JobStatusChoices
from core.events import JOB_FAILED
from core.models import Job, ObjectType
from extras.models import EventRule, Notification
from users.models import ObjectPermission
from utilities.rqworker import get_all_workers, get_queue_for_model

from ..choices import MigrationStateChoices, RevisionStatusChoices
from ..constants import PENDING_VERDICT_REVISION_STATUSES
from ..models import ScriptProject, ScriptProjectRevision
from ..projects import activation
from ..storage.exceptions import ActivationError, RevisionCorruptError, StorageError
from . import mapping, plan
from . import source as legacy_source
from .locking import serialized_migration_step

__all__ = (
    'ACTIVATE_STEP',
    'STEP',
    'CutoverRefused',
    'activate_staged',
    'enter_cutover',
    'mapped_projects_present',
    'projects_not_serving',
    'require_staged',
    'unservable_projects',
)

logger = logging.getLogger('netbox.plugins.netbox_scripts.migration')

STEP = 'cutover'
ACTIVATE_STEP = 'activate'

# Marks an input value that cannot be written to the journal, so it is reported rather than
# silently replayed as absent.
_UNRENDERABLE = object()


class CutoverRefused(Exception):
    """The cutover cannot begin in the state the installation is in."""


@serialized_migration_step
def enter_cutover(run, *, accept_concurrent_workers=False):
    """
    Capture every reference the later steps replay, record the cutover state, then close what closes.

    Captures what is not captured yet, extending the schedules an earlier pass recorded. Closing is
    idempotent. Returns the counts recorded on the run, and returns them unchanged without touching
    anything when the step has already completed. Leaves the step incomplete while a built-in Custom
    Script job is still waiting or running after the closures, for a later pass to close.
    Raises CutoverRefused when the run is not in a state that may cross, while a built-in Custom
    Script job is still running, when a worker other than this pass could take a built-in run and
    accept_concurrent_workers is not set, or when a Project this migration mapped could serve
    nothing on the far side. Before refusing, records any captured job that is still running.
    """
    if run is None:
        raise CutoverRefused(_('Nothing has been staged yet, so there is nothing to cut over to.'))
    if run.state not in (MigrationStateChoices.STAGING, MigrationStateChoices.CUTOVER):
        raise CutoverRefused(_('A migration in the {state} state cannot enter the cutover.').format(state=run.state))
    if run.step_done(STEP):
        return run.recorded_counts(STEP)
    if running := list(legacy_source.running_script_jobs().values_list('pk', flat=True)):
        # Recorded before refusing, because clearing a stale run means deleting its Job.
        if seen := [entry for entry in run.journal.get('schedules', []) if entry['job_pk'] in running]:
            for entry in seen:
                entry['cancellation'] = 'running'
            run.record_journal(schedules=run.journal['schedules'])
        raise CutoverRefused(
            _(
                '{count} built-in Custom Script job(s) are still running: {keys}. Wait for them to finish. '
                'If a stopped worker left one running, see "Stale running Jobs" in the migration guide.'
            ).format(count=len(running), keys=', '.join(str(key) for key in running))
        )
    # Every worker by name: per-queue counts cannot tell one worker on two queues from two workers on one each.
    competing = sorted(get_all_workers())
    if len(competing) > 1 and not accept_concurrent_workers:
        raise CutoverRefused(
            _(
                '{count} workers are running: {names}. A second worker can take a built-in Custom Script '
                'run while this pass works, where one worker covering every queue involved runs them one '
                'at a time. Reduce to one for the cutover, or enter it again accepting the risk.'
            ).format(count=len(competing), names=', '.join(competing))
        )
    project_map, blocked = _check_projects(run)
    if blocked:
        raise CutoverRefused(
            _(
                '{count} Script Project(s) could serve nothing after the cutover: {detail}. '
                'Wait for a verdict or fix the source and stage again, because nothing comes back '
                'across this fence.'
            ).format(
                count=len(blocked),
                detail=', '.join(f'{entry["project_key"]} {entry["reason"]}' for entry in blocked),
            )
        )

    if len(competing) > 1:
        # A flag would not say which workers the risk was accepted against.
        run.record_journal(concurrent_workers_accepted=competing)
    _capture(run, project_map)
    # After the capture and before the closures. Before the capture too, a crash here would leave
    # a run that unservable_projects() can still refuse and staging will not take back.
    if run.state == MigrationStateChoices.STAGING:
        run.advance(MigrationStateChoices.CUTOVER)
    counts = _close(run)
    # After every closure, so a successor queued while closing still holds the step.
    if unfinished := list(legacy_source.unfinished_script_jobs().order_by('pk').values_list('pk', flat=True)):
        # Left incomplete the way the reference passes leave theirs, for a later pass to close.
        run.record_warnings(
            [
                _(
                    '{count} built-in Custom Script job(s) are still waiting or running: {keys}. Enter the cutover '
                    'again to capture and cancel the waiting ones. While one is still running, the cutover refuses '
                    'and names it.'
                ).format(count=len(unfinished), keys=', '.join(str(key) for key in unfinished))
            ]
        )
        return counts
    run.record_step(STEP, counts=counts)
    return counts


def unservable_projects(run):
    """
    Return one entry per mapped Project that could not be put into service, empty when every one can.

    Each entry is {'project_key', 'reason'}. Reads only, and covers the modules the map names rather
    than the ones it could not map. A key counts as staged only when its Project is the one migration
    staging uses for every module mapped to it. Checks revision state rather than stored content, and
    returns empty once the fence has captured.
    """
    return _check_projects(run)[1]


def _check_projects(run):
    """Return the migration map and the Projects blocking cutover."""
    # The capture commits the map before anything closes, so a run holding one is already past
    # the point where refusing could do anything but strand it.
    if (recorded := mapping.recorded(run)) is not None:
        return recorded, []
    modules = legacy_source.legacy_modules()
    project_map = mapping.build_map(modules, resolve_existing=True)
    keys = mapping.project_keys(project_map)
    proposal_by_pk = {pk: proposal for proposal in plan.group(modules) for pk in proposal.module_pks}
    # By resolved key, since a reused Project keeps its own key and truncated digests let two proposals share one.
    proposals = {}
    for entry in project_map['modules']:
        proposals.setdefault(entry['project_key'], []).append(proposal_by_pk[entry['legacy_pk']])
    records = plan.created_upload_projects()
    projects = {project.key: project for project in ScriptProject.objects.filter(key__in=keys)}
    by_project = {}
    columns = ScriptProjectRevision.objects.only('pk', 'project_id', 'status', 'created', 'last_validation_failure')
    for revision in columns.filter(project__key__in=keys).order_by('-created', '-pk'):
        by_project.setdefault(revision.project_id, []).append(revision)
    blocked = []
    for key in keys:
        project = projects.get(key)
        if project is None:
            blocked.append({'project_key': key, 'reason': str(_('has not been staged'))})
            continue
        if project_map['storage_keys'].get(key) != str(project.storage_key) or any(
            not plan.matches_project(proposal, project, records) for proposal in proposals[key]
        ):
            blocked.append(
                {'project_key': key, 'reason': str(_('has not been staged, because another Project holds its key'))}
            )
            continue
        revisions = by_project.get(project.pk, [])
        if not revisions:
            blocked.append({'project_key': key, 'reason': str(_('holds no revision'))})
            continue
        # Serving anything is enough: an older revision keeps serving across the fence, whatever
        # activation would later do with the pointer.
        if project.active_revision_id is not None:
            continue
        if not any(revision.status == RevisionStatusChoices.VALID for revision in revisions):
            blocked.append({'project_key': key, 'reason': _reason_for(revisions[0])})
    return project_map, blocked


def mapped_projects_present(run):
    """Return the mapped Project keys whose row still exists."""
    return set(mapping.mapped_projects(mapping.recorded(run)).values_list('key', flat=True))


def projects_not_serving(run):
    """Return the mapped Project keys whose row still exists and serves no revision."""
    # A module deleted since the fence must not change which Projects this covers.
    rows = mapping.mapped_projects(mapping.recorded(run)).values_list('key', 'active_revision_id')
    # Absent is the operator's call, not outstanding work, so only a row that exists holds the gate.
    return sorted(key for key, active_revision_id in rows if active_revision_id is None)


def _reason_for(newest):
    """Say why a project cannot serve, separating a verdict still coming from one that cannot come."""
    status = dict(RevisionStatusChoices)[newest.status]
    if newest.status in PENDING_VERDICT_REVISION_STATUSES:
        # An environment failure gives the lease fields back, so the recorded reason is the only
        # thing left saying a retry would land in exactly the same place.
        if reason := (newest.last_validation_failure or '').strip():
            return _('cannot be validated at all: {error}').format(error=reason)
        return _('is still awaiting a verdict on its newest revision, which is {status}').format(status=status)
    return _('has no valid revision to activate and its newest is {status}').format(status=status)


def require_staged(run):
    """Return the run, raising CutoverRefused unless the fence and the map it froze are recorded."""
    if run is None or not run.step_done(STEP):
        raise CutoverRefused(_('The cutover has not been entered yet, so this step cannot run.'))
    if mapping.recorded(run) is None:
        # Every later pass replays this rather than deriving one, so a fence without it is unusable.
        raise CutoverRefused(_('The cutover recorded no plugin map, so no later step can replay it.'))
    return run


@serialized_migration_step
def activate_staged(run):
    """
    Put every Project this migration staged into service, and return one outcome each.

    Safe to run again: a serving project whose accepted source is not `valid` keeps what it serves, with its rows
    repaired, and nothing is written where nothing is wrong. Any other Project holding a mapped key is reported, not
    activated. Raises CutoverRefused before the fence.
    """
    require_staged(run)
    recorded = mapping.recorded(run)
    mapped = set(mapping.mapped_projects(recorded).values_list('pk', flat=True))
    results = [
        _activate_project(project)
        if project.pk in mapped
        else _outcome(project, None, 'is not the Project the cutover recorded, so it was not activated')
        for project in ScriptProject.objects.filter(key__in=mapping.project_keys(recorded)).order_by('key')
    ]
    run.record_step(ACTIVATE_STEP, projects=_merged_outcomes(run, results))
    return results


def _merged_outcomes(run, results):
    """Return the recorded activation outcomes with this run's results merged in, by project key."""
    # Verification scopes itself by this record, and a re-run can cover fewer Projects.
    recorded = run.journal.get('steps', {}).get(ACTIVATE_STEP, {}).get('projects') or []
    merged = {entry['project_key']: entry for entry in recorded if entry.get('project_key')}
    merged.update({result['project_key']: result for result in results})
    return [merged[key] for key in sorted(merged)]


def _activate_project(project):
    """Activate the revision a project should serve, reporting a refusal, storage failure or deletion as its outcome."""
    # The outcomes below are journal identifiers, not prose: they are persisted, the tests match
    # them literally, and jobs/migration.py substitutes one into a translated sentence. Translating them
    # would both freeze a stored value's language and compose two translated strings.
    newest = project.revisions.order_by('-created').first()
    if newest is None:
        # A Project deleted after the pass read it has lost its revisions too.
        if not ScriptProject.objects.filter(pk=project.pk).exists():
            return _outcome(project, None, 'no longer exists, nothing to activate')
        return _outcome(project, None, 'holds no revision')
    # Accepted order, not creation order: staging identical content reuses an older revision.
    source = project.latest_stored_revision()
    accepted = source if source is not None and source.status == RevisionStatusChoices.VALID else None
    # The pointer field, not the current_revision property, which falls back to a stored revision
    # and would report an unactivated project as though it were serving.
    if project.active_revision_id is not None:
        if accepted is not None:
            revision, outcome = accepted, 'activated'
        else:
            # Never back to an older valid revision: the one serving stays, with its rows repaired.
            revision = project.active_revision
            if source is None or source.pk == project.active_revision_id:
                outcome = 'was already serving this revision'
            else:
                outcome = f'kept serving its active revision, its latest source is {source.status}'
    else:
        # Serving nothing, any valid revision beats none, the accepted source first.
        candidate = (
            accepted or project.revisions.filter(status=RevisionStatusChoices.VALID).order_by('-created').first()
        )
        if candidate is None:
            # Retired is deliberately not accepted here: preferring it over an older valid revision
            # would serve a revision the project had already stood down from.
            outcome = f'has no valid revision to activate, its newest is {newest.status}'
            return _outcome(project, newest.pk, outcome)
        revision, outcome = candidate, 'activated'
    try:
        activation.activate_revision(revision, repair=revision.pk == project.active_revision_id)
    except (StorageError, OSError) as error:
        # A deletion shows as a vanished row, or as a missing tree once its cleanup has run.
        if not ScriptProject.objects.filter(pk=project.pk).exists():
            return _outcome(project, revision.pk, 'no longer exists, nothing to activate')
        if isinstance(error, (ActivationError, RevisionCorruptError)):
            logger.warning('Revision %s of Script Project %s cannot be activated: %r', revision.pk, project.pk, error)
            return _outcome(project, revision.pk, 'could not be activated: check the server logs for details')
        logger.exception('Could not activate revision %s of Script Project %s.', revision.pk, project.pk)
        return _outcome(project, revision.pk, 'could not be activated: a storage error occurred')
    return _outcome(project, revision.pk, outcome)


def _outcome(project, revision_pk, outcome):
    """Return one project's activation result in the shape the Job records."""
    return {'project_key': project.key, 'revision_pk': revision_pk, 'outcome': outcome}


def _capture(run, project_map):
    """Journal every reference the later steps replay, extending the schedules and skipping the rest."""
    # Skipped rather than refreshed: a second capture would read the closed state back as the original.
    journal = run.journal
    entries = {}
    if 'permissions' not in journal:
        entries['permissions'] = _capture_permissions()
    if 'event_rules' not in journal:
        entries['event_rules'] = _capture_event_rules()
    if 'mapping' not in journal:
        entries['mapping'] = project_map
    seen = [entry['job_pk'] for entry in journal.get('schedules', [])]
    # Extended rather than skipped: a second capture adds only the waiting jobs it has not recorded,
    # a recurring run's successor among them.
    fresh = _capture_schedules(run, exclude=seen)
    if fresh or 'schedules' not in journal:
        entries['schedules'] = journal.get('schedules', []) + fresh
    run.record_journal(**entries)


def _capture_permissions():
    """Record every permission granting an action on the built-in feature, with who holds it."""
    legacy = {object_type.pk for object_type in legacy_source.legacy_object_types()}
    captured = []
    for permission in legacy_source.legacy_permissions().prefetch_related('object_types', 'users', 'groups'):
        types = list(permission.object_types.all())
        captured.append(
            {
                'pk': permission.pk,
                'name': permission.name,
                'description': permission.description,
                'enabled': permission.enabled,
                'actions': list(permission.actions),
                'constraints': permission.constraints,
                'users': sorted(user.pk for user in permission.users.all()),
                'groups': sorted(group.pk for group in permission.groups.all()),
                'legacy_object_types': sorted(_label(item) for item in types if item.pk in legacy),
                'other_object_types': sorted(_label(item) for item in types if item.pk not in legacy),
            }
        )
    return captured


def _capture_event_rules():
    """Record every Event Rule naming the built-in feature, as an action or as a source."""
    legacy = {object_type.pk: _label(object_type) for object_type in legacy_source.legacy_object_types()}
    captured = []
    for rule in legacy_source.legacy_event_rules().prefetch_related('object_types'):
        sources = [_label(item) for item in rule.object_types.all() if item.pk in legacy]
        captured.append(
            {
                'pk': rule.pk,
                'name': str(rule),
                'enabled': rule.enabled,
                'action_type': rule.action_type,
                # Set only where the action names the built-in feature, which is independent of
                # whether the rule also uses it as an event source.
                'action_object_id': rule.action_object_id if rule.action_object_type_id in legacy else None,
                # Script and ScriptModule are separate tables, so an id alone cannot say which.
                'action_object_type': legacy.get(rule.action_object_type_id),
                'legacy_source_types': sorted(sources),
            }
        )
    return captured


def _capture_schedules(run, exclude=()):
    """Record every waiting built-in Custom Script job with what a replay needs, warning about any it cannot read."""
    captured = []
    for job in legacy_source.enqueued_script_jobs().exclude(pk__in=exclude).select_related('object_type'):
        entry, dropped = _capture_schedule(job)
        if entry is None:
            # NetBox saves the row before it queues the task, so a later pass may still read it.
            run.record_warnings(
                [
                    _(
                        'Job {pk} ("{name}") is waiting but its task is not in the queue, so its input '
                        'could not be read. Enter the cutover again to retry. If the Job still shows Pending '
                        'or Scheduled after that, see "Missing queue tasks" in the migration guide.'
                    ).format(pk=job.pk, name=job.name)
                ]
            )
            continue
        if dropped:
            run.record_warnings(
                [
                    _(
                        'Job {pk} ("{name}") has input that cannot be recorded ({dropped}), so it will not '
                        'be recreated. Schedule it again by hand after the migration.'
                    ).format(pk=job.pk, name=job.name, dropped=', '.join(dropped))
                ]
            )
        captured.append(entry)
    return captured


def _capture_schedule(job):
    """Return one waiting job's replay parameters and the input names dropped, or (None, []) if its task is missing."""
    # A Job saved before NetBox v4.5.2 has no queue name.
    queue_name = job.queue_name or get_queue_for_model(job.object_type.model)
    queue = django_rq.get_queue(queue_name)
    try:
        task = RQJob.fetch(str(job.job_id), connection=queue.connection)
    except NoSuchJobError:
        return None, []
    # Input lives only here. Job.enqueue() hands data and commit to the RQ task and keeps them off
    # the row, so the row alone cannot say what a scheduled run was going to do.
    kwargs = task.kwargs or {}
    data, dropped = _json_safe(kwargs.get('data') or {})
    entry = {
        'job_pk': job.pk,
        'legacy_script_pk': job.object_id,
        'legacy_object_type': _label(job.object_type),
        'name': job.name,
        'data': data,
        'dropped': dropped,
        'commit': bool(kwargs.get('commit', True)),
        'scheduled': job.scheduled.isoformat() if job.scheduled else None,
        'interval': job.interval,
        'queue_name': queue_name,
        'job_timeout': task.timeout,
        'notifications': job.notifications,
        'user_pk': job.user_id,
    }
    return entry, dropped


def _json_safe(data):
    """Return script input as JSON, replacing a model instance with its key, and what was dropped."""
    safe, dropped = {}, []
    for name, value in data.items():
        rendered = _render(value)
        if rendered is _UNRENDERABLE:
            dropped.append(name)
        else:
            safe[name] = rendered
    return safe, dropped


def _render(value):
    """Return one input value in a form the journal can hold, or _UNRENDERABLE."""
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, datetime.datetime | datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal | netaddr.IPAddress | netaddr.IPNetwork):
        # The form field each comes from parses this text straight back.
        return str(value)
    if isinstance(value, models.Model):
        # A form rebuilt from the key resolves it back to this instance, which is what ObjectVar does.
        return value.pk
    if isinstance(value, models.QuerySet | list | tuple):
        rendered = [_render(item) for item in value]
        return _UNRENDERABLE if any(item is _UNRENDERABLE for item in rendered) else rendered
    # An uploaded file is the case this exists for: it is gone once the request ended.
    return _UNRENDERABLE


def _close(run):
    """
    Disable the captured grants and rules, cancel the captured runs and deregister synchronization.

    Records the warnings on the run and returns how many of each it closed.
    """
    journal = run.journal
    # First, so a run that slips past the cancellations below meets no captured grant or rule.
    permissions = _disable_permissions(journal['permissions'])
    event_rules = _disable_event_rules(journal['event_rules'])
    cancelled = _cancel_schedules(run, journal['schedules'])
    # The outcomes it resolved from a job's own state, which it does not record as it goes.
    run.record_journal(schedules=journal['schedules'])
    return {
        'permissions': permissions,
        'event_rules': event_rules,
        'schedules': cancelled,
        'auto_sync': _drop_auto_sync(run),
    }


def _disable_permissions(captured):
    """Withdraw every captured grant on the built-in feature, and report how many are withdrawn."""
    keys = [entry['pk'] for entry in captured]
    # This is the closest a plugin has to the write and execution fence. It withdraws every grant
    # NetBox's own permissions UI can make and nothing more: a superuser still passes, and so does
    # anything DEFAULT_PERMISSIONS or a plain Django permission grants.
    ObjectPermission.objects.filter(pk__in=keys, enabled=True).update(enabled=False)
    # The state rather than the rows this attempt changed, so a resumed pass reports the same total.
    return ObjectPermission.objects.filter(pk__in=keys, enabled=False).count()


def _disable_event_rules(captured):
    """Take every captured Event Rule out of service, and report how many are out of service."""
    keys = [entry['pk'] for entry in captured]
    EventRule.objects.filter(pk__in=keys, enabled=True).update(enabled=False)
    return EventRule.objects.filter(pk__in=keys, enabled=False).count()


def _cancel_schedules(run, captured):
    """Cancel captured waiting jobs and record each job's outcome.

    Annotates every entry with a 'cancellation' of 'cancelled', 'executed', 'running' or 'vanished',
    recording 'cancelling' before it touches a row so an interrupted pass can resolve it.
    Records a warning for each job a worker reached first, and returns the number cancelled.
    """
    cancelled = 0
    for entry in captured:
        if entry.get('cancellation') == 'cancelled':
            # This cutover failed its row, which reads as executed below, so this stays the first check.
            cancelled += 1
            continue
        job = Job.objects.filter(pk=entry['job_pk']).first()
        if job is None:
            # An outcome an earlier pass recorded for a worker's run survives the row's deletion.
            entry['cancellation'] = 'executed' if entry.get('cancellation') in ('executed', 'running') else 'vanished'
            continue
        if entry.get('cancellation') == 'cancelling' and job.status not in legacy_source.cancellable_statuses():
            # Only a worker sets started, so it separates this cutover's own failure from a run that went ahead.
            if job.started is None:
                entry['cancellation'] = 'cancelled'
                cancelled += 1
            else:
                entry['cancellation'] = 'executed'
                run.record_warnings(
                    [
                        _(
                            'Job {pk} ("{name}") was taken by a worker while the cutover was cancelling it, '
                            'so it ran and will not be recreated. If it recurs, see "Recurring successors" in '
                            'the migration guide before scheduling it again, since its next run may already exist.'
                        ).format(pk=entry['job_pk'], name=entry['name'])
                    ]
                )
            run.record_journal(schedules=captured)
            continue
        if job.status in legacy_source.cancellable_statuses():
            # Without this, an interruption leaves a failed row a retry reads as one a worker ran.
            entry['cancellation'] = 'cancelling'
            run.record_journal(schedules=captured)
            if _fail_closed(
                job,
                _(
                    'Cancelled by the Custom Scripts migration cutover. The reference pass reports '
                    'whether this run is recreated.'
                ),
            ):
                entry['cancellation'] = 'cancelled'
                run.record_journal(schedules=captured)
                cancelled += 1
                continue
            # A worker started it after the read above, or its row was deleted.
            try:
                job.refresh_from_db()
            except Job.DoesNotExist:
                # The outcome a retry reaches through the read at the top.
                entry['cancellation'] = 'vanished'
                continue
        # Never terminated underneath the worker that owns it, so the outcome is recorded instead.
        if job.status == JobStatusChoices.STATUS_RUNNING:
            entry['cancellation'] = 'running'
            run.record_warnings(
                [
                    _(
                        'Job {pk} ("{name}") started before the cutover could cancel it, so it was left '
                        'to finish rather than terminated. Wait for it, then enter the cutover again. If it still '
                        'shows Running after its execution stops, see "Stale running Jobs" in the migration guide.'
                    ).format(pk=entry['job_pk'], name=entry['name'])
                ]
            )
        else:
            entry['cancellation'] = 'executed'
            run.record_warnings(
                [
                    _(
                        'Job {pk} ("{name}") had already run by the time the cutover reached it, so it '
                        'was not cancelled and will not be recreated. If it recurs, see "Recurring successors" '
                        'in the migration guide before scheduling it again, since its next run may already exist.'
                    ).format(pk=entry['job_pk'], name=entry['name'])
                ]
            )
    return cancelled


def _fail_closed(job, error):
    """Remove the queued task and fail a waiting, unstarted Job. Return whether the Job was updated."""
    queue = django_rq.get_queue(job.queue_name or get_queue_for_model(job.object_type.model))
    with contextlib.suppress(NoSuchJobError):
        RQJob.fetch(str(job.job_id), connection=queue.connection).delete()
    # Commit the failure and notification together so a resumed pass cannot skip the notice.
    with transaction.atomic():
        completed = timezone.now()
        # Use a conditional update to avoid overwriting a Job that a worker has started.
        failed = Job.objects.filter(
            pk=job.pk, status__in=legacy_source.cancellable_statuses(), started__isnull=True
        ).update(status=JobStatusChoices.STATUS_FAILED, error=str(error), completed=completed)
        if failed and job.user_id and job.notifications != JobNotificationChoices.NOTIFICATION_NEVER:
            # The notice terminate() would have sent. A retried Job can retain its previous one.
            Notification.objects.update_or_create(
                object_type=ObjectType.objects.get_for_model(job),
                object_id=job.pk,
                user_id=job.user_id,
                defaults={
                    'event_type': JOB_FAILED,
                    'object_repr': Notification.get_object_repr(job),
                    'created': completed,
                    'read': None,
                },
            )
    return bool(failed)


def _drop_auto_sync(run):
    """Deregister built-in script source from synchronization, record what it deregistered, and report how many."""
    # Scoped to script modules: a report is not this migration's, so its source keeps syncing.
    keys = legacy_source.legacy_script_module_keys()
    records = legacy_source.legacy_auto_sync_records(module_pks=keys)
    if 'auto_sync' not in run.journal:
        # Committed before the delete rather than with the step record, because a pod killed in
        # between would otherwise leave the rows gone and nothing naming them. A replay then
        # skips this, since it would read the deregistered state back as the original.
        run.record_journal(auto_sync=sorted(records.values_list('object_id', flat=True)))
    records.delete()
    # The journal rather than the rows this attempt deleted, so a resumed pass reports the same total.
    return len(run.journal['auto_sync'])


def _label(object_type):
    """Return one content type as the app-qualified label the journal records."""
    return f'{object_type.app_label}.{object_type.model}'
