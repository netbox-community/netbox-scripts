"""Moving the references an installation holds off the built-in Custom Scripts onto plugin rows."""

import logging

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.translation import gettext_lazy as _
from rq.timeouts import JobTimeoutException

from core.choices import JobStatusChoices
from core.models import Job
from utilities.forms import restrict_form_fields

from ..execution.context import LOAD_FAILURES, ScriptNotExecutableError, script_class_context
from ..execution.inputs import summarize_inputs
from ..projects.validation import storage_failure_reason
from ..runtime.exceptions import ScriptResolutionError
from . import cutover, mapping
from .locking import serialized_migration_step

__all__ = (
    'ACTION_SLUG',
    'EVENT_RULES_STEP',
    'HISTORY_STEP',
    'PERMISSIONS_STEP',
    'SCHEDULES_STEP',
    'recreate_schedules',
    'repoint_event_rules',
    'repoint_job_history',
    'repoint_permissions',
)

logger = logging.getLogger('netbox.plugins.netbox_scripts.migration')

# Declared here rather than imported from event_rules.py, so this tier does not become a second
# loader of a module PluginConfig is meant to resolve on its own.
ACTION_SLUG = 'netbox_scripts.run'

# The one object type a rule's action may name and still resolve to a Script.
LEGACY_SCRIPT_TYPE = 'extras.script'

EVENT_RULES_STEP = 'repoint_event_rules'
PERMISSIONS_STEP = 'repoint_permissions'
HISTORY_STEP = 'repoint_job_history'
SCHEDULES_STEP = 'recreate_schedules'

# Which plugin model each built-in one's references move to.
_TYPE_MAP = {
    'extras.script': 'netboxscript',
    'extras.scriptmodule': 'scriptproject',
}

# Which granted actions have a counterpart, per built-in type. The plugin's codenames were chosen to
# match, so there is nothing to rename. An action absent here is reported rather than approximated.
_ACTIONS = {
    'extras.script': frozenset({'view', 'change', 'run'}),
    'extras.scriptmodule': frozenset({'view', 'add', 'change', 'delete'}),
}

# Appended to the name of the permission created when a mixed one is split.
_SIBLING_SUFFIX = ' (Scripts)'

# Marks a captured schedule whose time has passed and which must not simply be run instead.
_UNSCHEDULABLE = object()

# Warned and skipped rather than ending the pass: the script cannot run or load, or its own code raised an OSError.
_REPLAY_FAILURES = LOAD_FAILURES + (ScriptNotExecutableError,)


class _RunFormError(Exception):
    """A recoverable error while preparing or validating a Script's run form."""


@serialized_migration_step
def repoint_event_rules(run):
    """
    Point every captured Event Rule at the plugin, and re-enable the ones fully moved.

    Records each warning on the run as it arises, and returns the counts, or the recorded counts
    unchanged once the step has completed. A rule that cannot be moved is left disabled, named in a
    warning, and leaves the step incomplete so a later run covers it. Raises CutoverRefused until
    every remaining migrated Project is serving a revision.
    """
    from extras.models import EventRule

    _require_serving(run)
    if run.step_done(EVENT_RULES_STEP):
        return run.recorded_counts(EVENT_RULES_STEP)

    resolved, _unresolved = mapping.resolve_scripts(mapping.recorded(run))
    plugin_types = _plugin_types()
    mapped = _mapped_script_keys(run)
    counts = {'actions': 0, 'sources': 0, 'restored': 0, 'unresolved': 0, 'withdrawn': 0}
    for entry in run.journal.get('event_rules', []):
        rule = EventRule.objects.filter(pk=entry['pk']).first()
        if rule is None:
            continue
        with transaction.atomic():
            moved, counted = _repoint_action(run, rule, entry, resolved, plugin_types, mapped)
            if counted:
                counts[counted] += 1
            _repoint_sources(rule, entry, plugin_types, counts)
            # Only a fully moved rule: re-enabling one pointing at nothing would fail at dispatch.
            if moved and entry['enabled'] and not rule.enabled:
                rule.enabled = True
                rule.save(update_fields=('enabled',))
                counts['restored'] += 1
    if counts['unresolved']:
        # Left open on purpose: the operator repairs what each warning names and runs this again.
        return counts
    run.record_step(EVENT_RULES_STEP, counts=counts)
    return counts


@serialized_migration_step
def repoint_permissions(run):
    """
    Move every captured grant on the built-in feature onto the plugin's own object types.

    Records each warning on the run as it arises, and returns the counts, or the recorded counts
    unchanged once the step has completed. A permission naming only the built-in feature is swapped in
    place, one that also names unrelated types keeps those and gains a sibling for the plugin, and one
    carrying constraints is reported and left alone. Raises CutoverRefused before activation.
    """
    from users.models import ObjectPermission

    _require_activated(run)
    if run.step_done(PERMISSIONS_STEP):
        return run.recorded_counts(PERMISSIONS_STEP)

    plugin_types = _plugin_types()
    counts = {'swapped': 0, 'split': 0, 'constrained': 0, 'unmappable': 0}
    for entry in run.journal.get('permissions', []):
        permission = ObjectPermission.objects.filter(pk=entry['pk']).first()
        if permission is None:
            continue
        if entry['constraints']:
            # Its filters name fields the plugin models do not have, so copying it would make
            # restrict() raise on every page that uses it and dropping them would widen access.
            counts['constrained'] += 1
            run.record_warnings(
                [
                    _(
                        'Permission "{name}" (ID {pk}) carries constraints on the built-in Custom Scripts, so it was '
                        'left withdrawn and untranslated. Recreate it by hand against the plugin models.'
                    ).format(name=entry['name'], pk=entry['pk'])
                ]
            )
            continue
        actions, unmappable = _map_actions(entry)
        if not actions:
            # Moving it would leave an enabled permission granting nothing, so it is treated like a
            # constrained one: left withdrawn, and named.
            counts['unmappable'] += 1
            run.record_warnings(
                [
                    _(
                        'Permission "{name}" (ID {pk}) granted only {actions} on the built-in Custom Scripts, none of '
                        'which the plugin separates, so it was left withdrawn.'
                    ).format(name=entry['name'], pk=entry['pk'], actions=', '.join(sorted(unmappable)))
                ]
            )
            continue
        if unmappable:
            run.record_warnings(
                [
                    _(
                        'Permission "{name}" (ID {pk}) granted {actions} on the built-in Custom Scripts, which the '
                        'plugin does not separate, so that grant was not preserved.'
                    ).format(name=entry['name'], pk=entry['pk'], actions=', '.join(sorted(unmappable)))
                ]
            )
        targets = [plugin_types[label].pk for label in entry['legacy_object_types'] if label in plugin_types]
        with transaction.atomic():
            if entry['other_object_types']:
                _split_permission(run, permission, entry, targets, actions)
                counts['split'] += 1
            else:
                _swap_permission(permission, entry, targets, actions)
                counts['swapped'] += 1
    # Recorded whatever it left behind, unlike the other three: a constrained or unmappable
    # permission is withdrawn for a person to recreate, and no re-run of this pass changes that.
    run.record_step(PERMISSIONS_STEP, counts=counts)
    return counts


@serialized_migration_step
def repoint_job_history(run):
    """
    Move finished built-in Custom Script Jobs to their replacement Scripts.

    Waiting or running Jobs with a replacement and unresolved Scripts whose
    Projects still exist keep the step open. History for modules, departed
    classes and deleted Projects stays in place without blocking completion.

    Record warnings as they arise and return the recorded counts on subsequent
    calls. Raise CutoverRefused until every remaining migrated Project serves
    a revision.
    """
    _require_serving(run)
    if run.step_done(HISTORY_STEP):
        return run.recorded_counts(HISTORY_STEP)

    resolved, unresolved = mapping.resolve_scripts(mapping.recorded(run))
    legacy = _legacy_type('extras.script')
    target = _plugin_types()['extras.script']
    counts = {'moved': 0, 'unresolved': 0, 'modules': 0, 'outstanding': 0, 'unfinished': 0}
    for legacy_pk, script in resolved.items():
        # One statement per script rather than one per job. update() fires no signals and skips
        # clean(), which is what this needs: the row is being corrected, not authored.
        # Finished only: a waiting or running Job's queued task still runs the built-in Script.
        counts['moved'] += Job.objects.filter(
            object_type=legacy, object_id=legacy_pk, status__in=JobStatusChoices.TERMINAL_STATE_CHOICES
        ).update(object_type_id=target.pk, object_id=script.pk)
    # Whatever still names the built-in Custom Script type did not resolve or has not finished, because
    # the updates above moved the rest. Scoped by object type rather than by key, since a job on a
    # built-in module can hold a key equal to a Script's and would otherwise be repointed at it.
    # Ordered by key, or Job's default ordering joins the DISTINCT and repeats a key.
    stranded = (
        Job.objects.filter(object_type=legacy).order_by('object_id').values_list('object_id', flat=True).distinct()
    )
    mapped = _mapped_script_keys(run)
    deleted = _deleted_project_scripts(run, unresolved)
    for legacy_pk in stranded:
        if legacy_pk in resolved:
            counts['unfinished'] += 1
            run.record_warnings(
                [
                    _(
                        'Waiting or running Jobs of built-in Custom Script {key} were left where they are, because '
                        'they still run the built-in Script. Verify lists them. See "Repoint references" in the '
                        'migration guide to resolve them, then run this again.'
                    ).format(key=legacy_pk)
                ]
            )
            continue
        counts['unresolved'] += 1
        if legacy_pk not in mapped:
            run.record_warnings(
                [
                    _(
                        'Job history for built-in Custom Script {key} was left where it is, because that class '
                        'left its file and no Script replaces it.'
                    ).format(key=legacy_pk)
                ]
            )
            continue
        if project_key := deleted.get(legacy_pk):
            run.record_warnings(
                [
                    _(
                        'Job history for built-in Custom Script {key} was left where it is, because its replacement '
                        'Script Project {project} was deleted.'
                    ).format(key=legacy_pk, project=project_key)
                ]
            )
            continue
        counts['outstanding'] += 1
        run.record_warnings(
            [
                _(
                    'Job history for built-in Custom Script {key} was left where it is, because no Script '
                    'resolves to it. Deleting that built-in row would take its jobs with it.'
                ).format(key=legacy_pk)
            ]
        )
    counts['modules'] = Job.objects.filter(object_type=_legacy_type('extras.scriptmodule')).count()
    if counts['modules']:
        run.record_warnings(
            [
                _(
                    '{count} Job(s) name a built-in script module rather than a Custom Script, and a Script '
                    'Project holds no jobs, so they were left where they are.'
                ).format(count=counts['modules'])
            ]
        )
    if counts['outstanding'] or counts['unfinished']:
        # A module Job and the history of a departed class or a deleted Project are excluded, because no
        # plugin row will ever hold them and the step could then never complete.
        return counts
    run.record_step(HISTORY_STEP, counts=counts)
    return counts


@serialized_migration_step
def recreate_schedules(run):
    """
    Put every schedule the fence cancelled back into service against the Script.

    Records each warning on the run as it arises, and returns the counts, or the recorded counts
    unchanged once the step has completed. Each recreated job is recorded against the captured one
    inside the transaction that creates it. Anything that cannot be replayed is reported and
    skipped, and the part of that a later pass is meant to pick up once the operator has fixed it
    counts as outstanding, which leaves the step incomplete. Raises CutoverRefused until every
    remaining migrated Project is serving a revision.
    """
    _require_serving(run)
    if run.step_done(SCHEDULES_STEP):
        return run.recorded_counts(SCHEDULES_STEP)

    resolved, unresolved = mapping.resolve_scripts(mapping.recorded(run))
    mapped = _mapped_script_keys(run)
    deleted = _deleted_project_scripts(run, unresolved)
    recreated = run.journal.setdefault('recreated_schedules', {})
    counts = {'recreated': 0, 'skipped': 0, 'shifted': 0, 'outstanding': 0}
    for entry in run.journal.get('schedules', []):
        if str(entry['job_pk']) in recreated:
            continue
        # Matched by outcome rather than inverted: a journal recording none at all can still replay.
        # Skipped rather than outstanding, or the step could never end.
        if entry.get('cancellation') in ('executed', 'running'):
            counts['skipped'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) was not cancelled by the cutover, because a worker had '
                        'already taken it, so it has not been recreated. Check whether it ran, and run it again '
                        'by hand if it did not. If it recurs, see "Recurring successors" in the migration guide '
                        'before scheduling it again, since its next run may already exist.'
                    ).format(pk=entry['job_pk'], name=entry['name'])
                ]
            )
            continue
        # Deleted before the cutover could confirm its cancellation, so nothing reliably shows whether it ran.
        if entry.get('cancellation') == 'vanished':
            counts['skipped'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) has not been recreated because its Job was deleted before the '
                        'cutover could confirm its cancellation. Check its execution outcome and any recurring '
                        'successor before running or scheduling it again.'
                    ).format(pk=entry['job_pk'], name=entry['name'])
                ]
            )
            continue
        if entry.get('cancellation') == 'cancelled':
            # By key alone: the history pass may already have moved this row to the Script.
            changed = Job.objects.filter(pk=entry['job_pk']).exclude(
                status=JobStatusChoices.STATUS_FAILED, started__isnull=True
            )
            # NetBox never starts the failed, unstarted row the cutover left, so any other state may mean a run.
            if changed.exists():
                counts['skipped'] += 1
                run.record_warnings(
                    [
                        _(
                            'Schedule "{name}" (Job {pk}) changed after cancellation and has not been recreated. '
                            'Check its execution history and any recurring successor before scheduling it again.'
                        ).format(pk=entry['job_pk'], name=entry['name'])
                    ]
                )
                continue
        # By type too: a module key can equal a Script's, so a bare lookup can hit the wrong row.
        if entry.get('legacy_object_type') != 'extras.script':
            counts['skipped'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) ran a built-in script module rather than a Custom Script, which '
                        'no Script corresponds to, so it was not recreated.'
                    ).format(pk=entry['job_pk'], name=entry['name'])
                ]
            )
            continue
        if entry.get('dropped'):
            counts['skipped'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) had input the cutover could not record ({dropped}), so it was '
                        'not recreated rather than run without it. Schedule it again by hand.'
                    ).format(pk=entry['job_pk'], name=entry['name'], dropped=', '.join(entry['dropped']))
                ]
            )
            continue
        script = resolved.get(entry['legacy_script_pk'])
        if script is None:
            counts['skipped'] += 1
            if project_key := deleted.get(entry['legacy_script_pk']):
                run.record_warnings(
                    [
                        _(
                            'Schedule "{name}" (Job {pk}) for built-in Custom Script {key} was not recreated because '
                            'Script Project {project} was deleted. Once the schedules step has completed, schedule '
                            'the run again by hand if it is still missing and needed.'
                        ).format(
                            pk=entry['job_pk'], name=entry['name'], key=entry['legacy_script_pk'], project=project_key
                        )
                    ]
                )
                continue
            if entry['legacy_script_pk'] in mapped:
                counts['outstanding'] += 1
                run.record_warnings(
                    [
                        _(
                            'Schedule "{name}" (Job {pk}) ran built-in Custom Script {key}, which no Script '
                            'resolves to, so it was not recreated.'
                        ).format(pk=entry['job_pk'], name=entry['name'], key=entry['legacy_script_pk'])
                    ]
                )
                continue
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) ran built-in Custom Script {key}, whose class left its file, so '
                        'no Script will ever replace it and it was not recreated. Schedule it again by '
                        'hand against whatever replaces it.'
                    ).format(pk=entry['job_pk'], name=entry['name'], key=entry['legacy_script_pk'])
                ]
            )
            continue
        schedule_at, shifted = _replay_schedule(entry)
        if schedule_at is _UNSCHEDULABLE:
            counts['skipped'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) was due at {due}, which has passed, so it was not recreated '
                        'rather than run at once. Schedule it again by hand.'
                    ).format(pk=entry['job_pk'], name=entry['name'], due=entry['scheduled'])
                ]
            )
            continue
        user = get_user_model().objects.filter(pk=entry['user_pk']).first() if entry['user_pk'] else None
        if entry['user_pk'] and user is None:
            counts['skipped'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) belonged to a user who no longer exists, so it was not '
                        'recreated. Schedule it again by hand against {script} under an account that should own it.'
                    ).format(pk=entry['job_pk'], name=entry['name'], script=script)
                ]
            )
            continue
        # Deactivated is treated like deleted: no grant lets this account run anything, and
        # reactivating a person for a migration's sake is not a remedy to hand an operator.
        if user is not None and not user.is_active:
            counts['skipped'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) belonged to {user}, whose account is deactivated, so it was not '
                        'recreated. Schedule it again by hand against {script} under an account that should own it.'
                    ).format(pk=entry['job_pk'], name=entry['name'], user=user, script=script)
                ]
            )
            continue
        # Against the script, because a grant can name particular ones and the run view honours
        # that. A schedule that never had an owner keeps the standing it had before the migration.
        if user is not None and not user.has_perm('netbox_scripts.run_netboxscript', script):
            counts['skipped'] += 1
            counts['outstanding'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) belonged to {user}, who can no longer run {script}, so it was '
                        'not recreated. Grant them the permission to run it and run this pass again.'
                    ).format(pk=entry['job_pk'], name=entry['name'], user=user, script=script)
                ]
            )
            continue
        try:
            _recreate(run, entry, script, schedule_at, user, recreated)
        except (*_REPLAY_FAILURES, _RunFormError) as error:
            counts['skipped'] += 1
            counts['outstanding'] += 1
            # script_class_context wraps load failures, and an OSError from the Script's own code arrives unwrapped.
            cause = error.__cause__ if isinstance(error, ScriptResolutionError) else error
            if replacement := storage_failure_reason(cause):
                logger.exception(
                    'Could not recreate schedule for built-in Job %s against Script %s.', entry['job_pk'], script.pk
                )
            run.record_warnings(
                [
                    _('Schedule "{name}" (Job {pk}) could not be recreated against {script}: {error}').format(
                        pk=entry['job_pk'], name=entry['name'], script=script, error=replacement or error
                    )
                ]
            )
            continue
        except ValidationError as invalid:
            counts['skipped'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) has invalid input for {script} or selects an object its owner '
                        'cannot view, so it was not recreated: {errors}'
                    ).format(pk=entry['job_pk'], name=entry['name'], script=script, errors=invalid.messages)
                ]
            )
            continue
        counts['recreated'] += 1
        if entry['scheduled'] is None:
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) was queued rather than scheduled, so it was recreated to run at '
                        'once against {script}, with the commit setting it was queued with.'
                    ).format(pk=entry['job_pk'], name=entry['name'], script=script)
                ]
            )
        if shifted:
            counts['shifted'] += 1
            run.record_warnings(
                [
                    _(
                        'Schedule "{name}" (Job {pk}) was due at {due}, which has passed, so its recurrence starts now '
                        'and keeps its {interval} minute interval.'
                    ).format(pk=entry['job_pk'], name=entry['name'], due=entry['scheduled'], interval=entry['interval'])
                ]
            )
    if counts['outstanding']:
        # A past-due one-shot, or a schedule whose owner is gone or deactivated or whose input names
        # something deleted, is skipped rather than outstanding, or the step could never complete.
        return counts
    run.record_step(SCHEDULES_STEP, counts=counts)
    return counts


def _replay_schedule(entry):
    """Return the start time one captured schedule is replayed with, and whether its phase moved."""
    if not entry['scheduled']:
        # It was pending rather than scheduled, so it was already due.
        return None, False
    scheduled = parse_datetime(entry['scheduled'])
    if scheduled and scheduled > timezone.now():
        return scheduled, False
    # A queue holds a past-due job for the next free worker, and a migration must not run an
    # operator's script unasked. A recurrence keeps its interval, a one-shot is refused.
    return (None, True) if entry['interval'] else (_UNSCHEDULABLE, False)


def _recreate(run, entry, script, schedule_at, user, recreated):
    """
    Validate one captured schedule's input and enqueue it, recording the new job with it.

    Raises ValidationError for rejected input or _RunFormError for unexpected form errors. The original unexpected
    exception is recorded in the server log.
    """
    # Locally, because jobs/migration.py imports this tier.
    from ..jobs import NetBoxScriptJob

    form_data = {**entry['data'], '_commit': entry['commit']}
    with script_class_context(script) as script_class:
        try:
            try:
                instance = script_class()
                # Through the form, because that is what turns the journal's keys back into the model instances
                # an ObjectVar resolves to.
                form = instance.as_form(form_data)
                if user is not None:
                    restrict_form_fields(form, user)
                # Formatting the Script's validation messages can itself raise an unexpected exception.
                if not form.is_valid():
                    raise ValidationError([f'{field}: {", ".join(errors)}' for field, errors in form.errors.items()])
                input_summary = summarize_inputs(instance, form)
            except ValidationError as invalid:
                # Formatted here, so a message that cannot be formatted is an unexpected error, not rejected input.
                raise ValidationError(invalid.messages) from None
        except (*_REPLAY_FAILURES, ValidationError, JobTimeoutException):
            raise
        except Exception:
            # NetBox persists unhandled tracebacks, which may expose internal runtime cache paths.
            logger.exception(
                'Could not recreate schedule for built-in Job %s against Script %s.', entry['job_pk'], script.pk
            )
            raise _RunFormError(
                _(
                    "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                    'server logs for details.'
                )
            ) from None
        data = dict(form.cleaned_data)
        # Popped exactly as the run view pops them, so no execution parameter reaches the script as a
        # variable value. The schedule itself comes from the captured Job row, not from these.
        commit = data.pop('_commit', True)
        for name in ('_schedule_at', '_interval', '_notifications'):
            data.pop(name, None)
    with transaction.atomic():
        job = NetBoxScriptJob.enqueue_run(
            script,
            data=data,
            commit=commit,
            user=user,
            schedule_at=schedule_at,
            interval=entry['interval'],
            notifications=entry['notifications'],
            input_summary=input_summary,
            queue_name=entry['queue_name'],
            job_timeout=entry['job_timeout'],
        )
        # Recorded with the job rather than after it, so the queue can never hold a task the journal
        # has not claimed. Job.enqueue() hands the task over in a commit hook.
        recreated[str(entry['job_pk'])] = job.pk
        run.record_mapping('recreated_schedules', {str(entry['job_pk']): job.pk})


def _mapped_script_keys(run):
    """Return the built-in Custom Script keys the frozen map covers, which is all any pass can resolve."""
    # Everything else is a class that left its file. build_map excludes it and the map is frozen,
    # so no repair and no re-run ever brings it back, and holding a step open for one would leave
    # a migration that can never close.
    return {entry['legacy_pk'] for entry in mapping.recorded(run)['scripts']}


def _deleted_project_scripts(run, unresolved):
    """Map unresolved built-in Script IDs to their deleted Project keys."""
    if not unresolved:
        return {}

    present = cutover.mapped_projects_present(run)
    return {entry['legacy_pk']: entry['project_key'] for entry in unresolved if entry['project_key'] not in present}


def _require_activated(run):
    """Return the run, raising CutoverRefused unless activation has recorded its step on it."""
    cutover.require_staged(run)
    if not run.step_done(cutover.ACTIVATE_STEP):
        raise cutover.CutoverRefused(
            _('The staged Projects have not been activated yet, so there are no Scripts to point at.')
        )
    return run


def _require_serving(run):
    """Return the run, raising CutoverRefused unless every migrated Project still here is serving."""
    _require_activated(run)
    # Not taken by the permission pass, which maps object types and names no Script. The
    # fence withdrew every grant on the built-in feature, so blocking that pass over an unrelated
    # Project would keep every non-superuser locked out of both sides until it was repaired.
    if outstanding := cutover.projects_not_serving(run):
        raise cutover.CutoverRefused(
            _(
                '{count} migrated Script Project(s) are serving nothing: {keys}. Put each one into '
                'service and run the activation again, because a reference can only name a Script '
                'that exists.'
            ).format(count=len(outstanding), keys=', '.join(outstanding))
        )
    return run


def _plugin_types():
    """Return the plugin object type each built-in type's references move to, by its label."""
    from core.models import ObjectType

    from ..models import NetBoxScript, ScriptProject

    models = {'netboxscript': NetBoxScript, 'scriptproject': ScriptProject}
    return {label: ObjectType.objects.get_for_model(models[name]) for label, name in _TYPE_MAP.items()}


def _repoint_action(run, rule, entry, resolved, plugin_types, mapped):
    """
    Point one rule's action at the plugin, writing nothing it cannot move.

    Records the refusal when it cannot, and returns whether the action needs nothing further and the
    count key to increment.
    """
    if entry['action_object_id'] is None or rule.action_type == ACTION_SLUG:
        return True, None
    # .get, because a run captured before this key existed must keep its old behaviour.
    if entry.get('action_object_type') not in (None, LEGACY_SCRIPT_TYPE):
        run.record_warnings(
            [
                _(
                    'Event rule "{name}" runs a built-in script module rather than a built-in Custom Script, which '
                    "NetBox's own conversion to those rows was meant to rewrite and did not. It was left withdrawn, so "
                    'repoint it or delete it by hand.'
                ).format(name=entry['name'])
            ]
        )
        return False, 'withdrawn'
    script = resolved.get(entry['action_object_id'])
    if script is None:
        if entry['action_object_id'] not in mapped:
            run.record_warnings(
                [
                    _(
                        'Event rule "{name}" runs built-in Custom Script {key}, whose class left its file, so no '
                        'Script will ever replace it and the rule was left withdrawn. Delete it, or point '
                        'it at a script yourself.'
                    ).format(name=entry['name'], key=entry['action_object_id'])
                ]
            )
            return False, 'withdrawn'
        run.record_warnings(
            [
                _(
                    'Event rule "{name}" runs built-in Custom Script {key}, which no Script resolves to, '
                    'so it was left withdrawn.'
                ).format(name=entry['name'], key=entry['action_object_id'])
            ]
        )
        return False, 'unresolved'
    if script.is_retired:
        # The action refuses a retired script at save time, so this would raise rather than write.
        run.record_warnings(
            [
                _(
                    'Event rule "{name}" resolves to {script}, which is retired and can never run again, so the '
                    'rule was left withdrawn.'
                ).format(name=entry['name'], script=script)
            ]
        )
        return False, 'unresolved'
    rule.action_type = ACTION_SLUG
    rule.action_object_type = plugin_types['extras.script']
    rule.action_object_id = script.pk
    try:
        rule.full_clean()
    except ValidationError as invalid:
        # A rule can be invalid for reasons that predate this migration, an event type its own
        # plugin stopped registering being the likely one. One rule must not end the pass.
        run.record_warnings(
            [
                _(
                    'Event rule "{name}" cannot be saved, so it was left withdrawn: {errors}. Correct or delete '
                    'the rule, then run this pass again.'
                ).format(name=entry['name'], errors=invalid.messages)
            ]
        )
        return False, 'unresolved'
    rule.save(update_fields=('action_type', 'action_object_type', 'action_object_id'))
    return True, 'actions'


def _repoint_sources(rule, entry, plugin_types, counts):
    """Replace the built-in types one rule watches with the plugin's."""
    labels = [label for label in entry['legacy_source_types'] if label in plugin_types]
    if not labels:
        return
    current = set(rule.object_types.values_list('pk', flat=True))
    legacy = {_legacy_type(label).pk for label in labels}
    if not legacy & current:
        # Already moved by an earlier attempt at this step.
        return
    wanted = {plugin_types[label].pk for label in labels}
    rule.object_types.remove(*sorted(legacy & current))
    rule.object_types.add(*sorted(wanted - current))
    counts['sources'] += 1


def _map_actions(entry):
    """Return the actions one captured permission keeps, and the ones with no counterpart."""
    permitted = set()
    for label in entry['legacy_object_types']:
        permitted |= _ACTIONS.get(label, frozenset())
    actions = [action for action in entry['actions'] if action in permitted]
    # A row's actions apply to every type it names, so the built-in row already granted each of
    # these on each of its types. Keeping the union mirrors it rather than inventing a distinction.
    return actions, set(entry['actions']) - permitted


def _swap_permission(permission, entry, targets, actions):
    """Move one permission that names nothing but the built-in feature onto the plugin types."""
    permission.object_types.set(targets)
    permission.actions = actions
    # The fence withdrew it. Nothing it grants names the built-in feature any more, so it goes back
    # into service in the state it was captured in.
    permission.enabled = entry['enabled']
    permission.save(update_fields=('actions', 'enabled'))


def _split_permission(run, permission, entry, targets, actions):
    """Strip the built-in types from one permission, give the plugin types a sibling, and warn."""
    from users.models import Group, ObjectPermission

    # Keyed on the captured permission rather than on the sibling's name, because ObjectPermission
    # names are not unique: two rows sharing one would otherwise adopt each other's sibling and
    # silently drop a set of users and groups.
    split = run.journal.setdefault('split_permissions', {})
    if str(entry['pk']) in split:
        return
    legacy = [_legacy_type(label).pk for label in entry['legacy_object_types']]
    permission.object_types.remove(*legacy)
    # Its remaining types were never part of this migration, so the fence's withdrawal is undone.
    permission.enabled = entry['enabled']
    permission.save(update_fields=('enabled',))
    name = f'{permission.name}{_SIBLING_SUFFIX}'
    sibling = ObjectPermission.objects.create(
        # Truncated because the field is bounded and a long original would otherwise raise.
        name=name[: ObjectPermission._meta.get_field('name').max_length],
        description=entry['description'],
        enabled=entry['enabled'],
        actions=actions,
    )
    sibling.object_types.set(targets)
    # Resolved first: set() inserts a raw key unchecked, and a deferred FK fails the pass at commit.
    users, lost_users = _live_keys(get_user_model(), entry['users'])
    groups, lost_groups = _live_keys(Group, entry['groups'])
    sibling.users.set(users)
    sibling.groups.set(groups)
    split[str(entry['pk'])] = sibling.pk
    run.record_mapping('split_permissions', {str(entry['pk']): sibling.pk})
    if lost_users or lost_groups:
        run.record_warnings(
            [
                _(
                    'Permission "{name}" (ID {pk}) was split, and {count} of the users and groups it was granted to no '
                    'longer exist, so the new "{sibling}" (ID {sibling_pk}) does not carry them.'
                ).format(
                    name=entry['name'],
                    pk=entry['pk'],
                    count=len(lost_users) + len(lost_groups),
                    sibling=sibling.name,
                    sibling_pk=sibling.pk,
                )
            ]
        )


def _live_keys(model, keys):
    """Return the keys of the given model that still exist, and the ones that do not."""
    live = set(model.objects.filter(pk__in=keys).values_list('pk', flat=True))
    return sorted(live), sorted(set(keys) - live)


def _legacy_type(label):
    """Return the content type one recorded label names."""
    from django.contrib.contenttypes.models import ContentType

    # get_by_natural_key: the manager caches per database alias, where our own cache would go stale.
    return ContentType.objects.get_by_natural_key(*label.split('.'))
