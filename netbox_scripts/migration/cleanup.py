"""The last step: deleting the built-in rows once nothing an installation holds refers to them."""

from django.db import transaction
from django.utils.translation import gettext_lazy as _

from ..choices import MigrationStateChoices
from . import cutover, mapping
from . import references as legacy_references
from . import source as legacy_source
from .locking import serialized_migration_step

__all__ = (
    'STEP',
    'ready',
    'retire_legacy',
)

STEP = 'cleanup'

# A schedule is recreated through the built-in rows this pass deletes, not just its Job history.
_REQUIRED_STEPS = (
    legacy_references.EVENT_RULES_STEP,
    legacy_references.PERMISSIONS_STEP,
    legacy_references.HISTORY_STEP,
    legacy_references.SCHEDULES_STEP,
)


def ready(run):
    """Whether every step this pass depends on has completed, which is what the page offers it on."""
    return all(run.step_done(name) for name in _REQUIRED_STEPS)


@serialized_migration_step
def retire_legacy(run):
    """
    Delete the built-in modules this migration replaced, skipping any whose deletion would lose data.

    Records a warning for what it leaves behind, and returns the counts, or the recorded counts
    unchanged without touching anything once the step has completed. A refusal is either retained,
    which the state ignores, or blocked, which leaves the run open. Raises CutoverRefused unless
    every reference step has completed.
    """
    if run is None:
        raise cutover.CutoverRefused(_('No migration is open, so there is nothing left to retire.'))
    if run.step_done(STEP):
        return run.recorded_counts(STEP)
    cutover.require_staged(run)
    if not ready(run):
        outstanding = [name for name in _REQUIRED_STEPS if not run.step_done(name)]
        raise cutover.CutoverRefused(
            _(
                'The reference pass has not finished: {steps} still outstanding. Deleting a Script would take '
                'its Job history with it, and a schedule can only be recreated while the built-in rows are '
                'still here.'
            ).format(steps=', '.join(outstanding))
        )

    counts = _delete_modules(run)
    counts.update(legacy_source.reference_counts())
    if counts['blocked'] or counts['unserved']:
        # Left open on purpose: the operator clears what each warning names and runs this again.
        return counts
    # Retained does not hold the run open, because nothing an operator does would ever clear it.
    # Together, so a crash cannot leave a closed run without the record that closed it.
    with transaction.atomic():
        run.advance(MigrationStateChoices.MIGRATED)
        run.record_step(STEP, counts=counts)
    return counts


def _delete_modules(run):
    """Delete each of this migration's modules that nothing refers to, one row at a time."""
    plugin_map = mapping.recorded(run)
    mine = plugin_map['modules']
    waiting = set(cutover.projects_not_serving(run))
    keys = [entry['legacy_pk'] for entry in mine if entry['project_key'] not in waiting]
    counts = {'modules': 0, 'scripts': 0, 'blocked': 0, 'retained': 0, 'unserved': len(mine) - len(keys)}
    if counts['unserved']:
        run.record_warnings(
            [
                _(
                    'Built-in modules were left in place because these Projects are not serving a revision: '
                    '{keys}. Activate them, then run this again.'
                ).format(keys=', '.join(sorted(waiting)))
            ]
        )
    resolved, unresolved = mapping.resolve_scripts(plugin_map)
    # A deleted Project has no replacement. Its modules can be removed unless
    # they still hold history or references that cleanup must preserve.
    absent = {entry['project_key'] for entry in mine} - cutover.mapped_projects_present(run)
    stranded = {entry['legacy_module_pk']: 'unresolved' for entry in unresolved if entry['project_key'] not in absent}
    stranded.update({entry['legacy_pk']: 'deleted' for entry in mine if entry['project_key'] in absent})
    for entry in plugin_map['scripts']:
        if entry['project_key'] in absent:
            continue
        # A retired row names the identity but the plugin refuses to run it, so deleting the
        # built-in module would take the last runnable copy of that script with it.
        row = resolved.get(entry['legacy_pk'])
        if row is not None and row.is_retired:
            stranded.setdefault(entry['legacy_module_pk'], 'retired')
    # Instance by instance: QuerySet.delete() skips the delete() that removes the stored file.
    for module in legacy_source.legacy_modules_by_pk(keys):
        references = legacy_source.module_references(module)
        if refusal := _refusal_for(run, module, references, stranded.get(module.pk)):
            counts[refusal] += 1
            continue
        counts['scripts'] += references['scripts']
        counts['modules'] += 1
        module.delete()
    return counts


def _refusal_for(run, module, references, stranded):
    """
    Record why one module cannot be deleted, and return 'retained' or 'blocked', or None when it can be.

    stranded is 'deleted' if the mapped Project is gone, 'unresolved' if no replacement Script resolves, 'retired' if
    the replacement Script is retired, or None otherwise.
    """
    # Retained history must not hide a run that is still waiting or executing.
    if references['unfinished_jobs']:
        refusal = 'blocked'
        message = _(
            'Built-in script module {name} still has waiting or running Custom Script Jobs. '
            'See "Clean up built-in modules" in the migration guide to resolve them, then run Clean up again.'
        )
    # Retained means no operator action clears it, so the run closes with the module in place.
    elif references['module_jobs']:
        refusal = 'retained'
        message = _(
            'Built-in script module {name} holds Job history of its own, which no Script Project '
            'can hold, so it stays where it is.'
        )
    elif references['retired_script_jobs']:
        refusal = 'retained'
        message = _(
            'Built-in script module {name} holds Job history for a class that left the file, which no '
            'Script replaces, so it stays where it is.'
        )
    # Ahead of the reference refusals, so nobody deletes Jobs for a module that still cannot be deleted.
    elif stranded == 'unresolved':
        refusal = 'blocked'
        message = _(
            'Built-in script module {name} publishes a class no Script resolves to, so deleting it '
            'would leave that script unable to run at all. Fix the source and stage it again.'
        )
    elif stranded == 'retired':
        refusal = 'blocked'
        message = _(
            'Built-in script module {name} publishes a class whose Script is retired, so deleting it '
            'would leave that script unable to run at all. Activate a revision that publishes it, then run '
            'this again.'
        )
    elif references['live_script_jobs'] and stranded != 'deleted':
        refusal = 'blocked'
        message = _(
            'Built-in script module {name} still has Custom Script Jobs. The reference pass has completed and '
            'will not move them. Once you no longer need those Jobs, see "Clean up built-in modules" in the '
            'migration guide before deleting them, then run Clean up again.'
        )
    elif references['event_rules']:
        refusal = 'blocked'
        message = _(
            'Built-in script module {name} is still named by an Event Rule. The reference pass has completed '
            'and will not move it. Repoint the rule or delete it by hand, then run Clean up again.'
        )
    # After the rule refusal, because an operator can still repoint or delete the rule.
    elif stranded == 'deleted' and references['live_script_jobs']:
        refusal = 'retained'
        message = _(
            'Built-in script module {name} holds Job history for Scripts whose replacement Script Project was '
            'deleted, so it stays where it is.'
        )
    else:
        return None
    run.record_warnings([message.format(name=module.python_name)])
    return refusal
