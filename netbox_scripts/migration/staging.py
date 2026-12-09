"""Create the Projects a migration plan proposes and stage their content."""

from django.core.exceptions import SuspiciousOperation, ValidationError
from django.db import router, transaction
from django.utils.translation import gettext_lazy as _

from utilities.exceptions import AbortRequest

from ..choices import ActivationPolicyChoices, ProjectSourceTypeChoices
from ..models import ScriptProject
from ..projects import ingestion
from ..utils import data_source_relative_path
from . import dialects, plan
from . import source as legacy_source

__all__ = ('stage',)


def stage(proposed, modules, run):
    """
    Create or reuse each proposed Project, declare its script files, and stage its content.

    Idempotent by identity: a Data Source Project resolves on the pair its unique constraint
    already covers, an uploaded one on its deterministic key when migration staging created it for
    that module, and identical content resolves to the revision that already holds it. Each upload
    Project this creates is recorded on the run. Only a member that would publish a Script is
    declared, the rest are staged as helper files. Returns one result mapping per Project, carrying
    'refused' and its message in place of a revision where the Project is refused.
    """
    by_pk = {module.pk: module for module in modules}
    records = plan.created_upload_projects()
    results = []
    for project_plan in proposed:
        try:
            project, created = _project_for(project_plan, run, records)
            members = [by_pk[pk] for pk in project_plan.module_pks]
            _declare(project, members)
            staged = _stage_content(project, members)
        except (AbortRequest, ValidationError) as error:
            # One Project the model refuses must not cost an operator the rest of the pass.
            refusal = error.messages[0] if isinstance(error, ValidationError) else error.message
            results.append({'key': project_plan.key, 'created': False, 'refused': refusal})
            continue
        results.append(
            {
                'key': project.key,
                'created': created,
                'revision_pk': staged.revision.pk,
                'revision_created': staged.created,
                'revision_status': staged.revision.status,
                'processing_queued': staged.processing_job is not None,
            }
        )
    return results


def _project_for(project_plan, run, records):
    """Return the Project one plan entry resolves to, and whether this call created it."""
    upload = project_plan.source_type == ProjectSourceTypeChoices.UPLOAD
    existing = plan.existing_project(project_plan)
    if existing is not None:
        # The gate checks both, so reaching either means the Project appeared or changed after it.
        if upload and not plan.created_by_staging(project_plan, existing, records):
            raise ValidationError(
                _(
                    'Script Project "{name}" holds this key, but migration staging has no record of creating '
                    'it for this module. Review this conflict before staging again.'
                ).format(name=existing.name)
            )
        if existing.activation_policy != ActivationPolicyChoices.MANUAL:
            raise ValidationError(
                _(
                    'Script Project "{name}" is on the {policy} activation policy, so staging onto '
                    'it would put the built-in modules into service. Set it to Manual, then run this again.'
                ).format(name=existing.name, policy=dict(ActivationPolicyChoices)[existing.activation_policy])
            )
        return existing, False
    project = ScriptProject(
        name=project_plan.name,
        key=project_plan.key,
        source_type=project_plan.source_type,
        data_source_id=project_plan.data_source_id,
        data_path=project_plan.data_path,
        # Manual whatever an operator may later choose, because validation activates a valid
        # revision under any other policy and the cutover is what decides who serves.
        activation_policy=ActivationPolicyChoices.MANUAL,
    )
    # Validated rather than get_or_create'd, so a data path overlapping a project an operator
    # made by hand is refused instead of becoming a row the model forbids.
    project.full_clean()
    with transaction.atomic():
        project.save()
        if upload:
            # Recorded in the Project's transaction, so a crash cannot leave it unrecorded.
            run.record_mapping('created_upload_projects', {str(project.storage_key): project_plan.module_pks[0]})
    return project, True


def _publishes(module):
    """Whether anything would publish from this module, by its built-in rows or by its source."""
    # The rows are checked twice on purpose. Here it only decides whether the read is worth making,
    # and dialects.publishes is the rule itself, so the two cannot drift apart.
    if any(script.is_executable for script in module.scripts):
        return True
    try:
        return dialects.publishes(module.scripts, legacy_source.read_source(module))
    except (OSError, SuspiciousOperation):
        # Unreadable is the inventory's business and it blocks staging there, so the safe answer
        # here is to declare and let a verdict name the file.
        return True


def _declare(project, members):
    """Declare each member that would publish a Script as an enabled script file of the project."""
    # Staging freezes the project's enabled declarations into the revision, so these commit
    # first. An uploaded project needs none of this, ingest_upload declares the file it carries.
    if project.source_type == ProjectSourceTypeChoices.UPLOAD:
        return
    # Decided before the transaction opens, because _publishes can read stored bytes and a remote
    # backend would hold a write transaction open across every one of those round trips.
    publishing = [member for member in members if _publishes(member)]
    using = router.db_for_write(ScriptProject, instance=project)
    with transaction.atomic(using=using):
        for member in publishing:
            path = data_source_relative_path(member.data_path, project.data_path)
            ingestion.declare_script_file(project, path, using)


def _stage_content(project, members):
    """Stage the project's source and return the IngestedRevision."""
    if project.source_type == ProjectSourceTypeChoices.UPLOAD:
        member = members[0]
        source = legacy_source.read_source(member)
        return ingestion.ingest_upload(
            project,
            filename=member.file_path,
            content=source,
            declare=dialects.publishes(member.scripts, source),
        )
    # The whole directory is staged from the Data Source's own files, so a helper beside a
    # script arrives with it even though the built-in feature never synced one.
    return ingestion.ingest_data_source(project)
