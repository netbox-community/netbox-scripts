"""Which Script one built-in Custom Script becomes."""

from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from ..models import NetBoxScript, ScriptProject
from ..utils import source_path_to_dotted_name
from . import plan
from . import source as legacy_source

__all__ = (
    'build_map',
    'mapped_projects',
    'project_keys',
    'recorded',
    'resolve_scripts',
)


def build_map(modules=None, *, resolve_existing=None):
    """
    Return the plugin identity every built-in Custom Script would migrate to.

    Live mapping resolves existing Projects by the same identity as staging. Supplied modules
    remain a pure preview unless resolve_existing=True is requested. Unimportable module paths
    are reported under 'unmapped'. A map that resolves existing Projects records each one's
    storage key under 'storage_keys'.
    """
    if resolve_existing is None:
        resolve_existing = modules is None
    modules = legacy_source.legacy_modules() if modules is None else modules
    proposals = plan.group(modules)
    keys, storage_keys = {}, {}
    for proposal in proposals:
        existing = plan.existing_project(proposal) if resolve_existing else None
        keys[proposal.key] = existing.key if existing is not None else proposal.key
        if existing is not None:
            storage_keys[existing.key] = str(existing.storage_key)
    proposed = {pk: project_plan for project_plan in proposals for pk in project_plan.module_pks}
    mapped, scripts, unmapped = [], [], []
    for module in modules:
        project_plan = proposed[module.pk]
        try:
            source_path = project_plan.source_path_for(module)
            if source_path is None:
                raise ValidationError(_('The module sits outside the proposed project directory.'))
            # The dotted name, not the source path: a NetBoxScript records the module a class was
            # defined in, which discovery reads off cls.__module__.
            module_path = source_path_to_dotted_name(source_path)
        except ValidationError as error:
            unmapped.append(
                {'legacy_pk': module.pk, 'path': module.data_path or module.file_path, 'reason': error.messages[0]}
            )
            continue
        mapped.append({'legacy_pk': module.pk, 'project_key': keys[project_plan.key], 'source_path': source_path})
        scripts.extend(
            {
                'legacy_pk': script.pk,
                'legacy_module_pk': module.pk,
                'legacy_name': script.name,
                'project_key': keys[project_plan.key],
                'module_path': module_path,
                # The built-in feature records a Script by its Python class name, so the plugin's
                # class_name is the same string under a different column.
                'class_name': script.name,
            }
            # Only what still publishes: a soft-deleted class has no counterpart and never will.
            for script in module.scripts
            if script.is_executable
        )
    plugin_map = {'modules': mapped, 'scripts': scripts, 'unmapped': unmapped}
    if resolve_existing:
        plugin_map['storage_keys'] = storage_keys
    return plugin_map


def recorded(run):
    """Return the map the cutover froze on the run, or None before the fence."""
    return run.journal.get('mapping') if run else None


def project_keys(mapping):
    """Return the keys of every Project this migration covers, in order."""
    return sorted({entry['project_key'] for entry in mapping['modules']})


def mapped_projects(mapping):
    """Return the mapped Projects, matching their recorded storage keys when the map has them."""
    projects = ScriptProject.objects.filter(key__in=project_keys(mapping))
    # Older migration maps identify Projects by key only.
    if 'storage_keys' in mapping:
        projects = projects.filter(storage_key__in=mapping['storage_keys'].values())
    return projects


def resolve_scripts(mapping):
    """
    Resolve the mapped Scripts in one query, only within the mapped Projects.

    Return the matching rows keyed by legacy primary key, and the entries that resolve to nothing. A
    retired row still resolves, so callers check whether it can run.
    """
    rows = {
        (row.project.key, row.module_path, row.class_name): row
        for row in NetBoxScript.objects.filter(project__in=mapped_projects(mapping)).select_related('project')
    }
    resolved, unresolved = {}, []
    for entry in mapping['scripts']:
        row = rows.get((entry['project_key'], entry['module_path'], entry['class_name']))
        if row is None:
            unresolved.append(entry)
        else:
            resolved[entry['legacy_pk']] = row
    return resolved, unresolved
