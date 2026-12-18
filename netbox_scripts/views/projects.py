import logging

from django.contrib import messages
from django.db import router
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from extras.ui.panels import CustomFieldsPanel, TagsPanel
from netbox.object_actions import (
    AddObject,
    BulkDelete,
    BulkEdit,
    BulkExport,
    BulkImport,
    CloneObject,
    DeleteObject,
    EditObject,
)
from netbox.ui import layout
from netbox.ui.panels import CommentsPanel, ObjectsTablePanel
from netbox.views import generic
from utilities.permissions import get_permission_for_model
from utilities.views import ViewTab, register_model_view

from ..choices import ProjectSourceTypeChoices
from ..filtersets import ScriptProjectFilterSet
from ..forms import (
    ScriptProjectActivationForm,
    ScriptProjectAddScriptForm,
    ScriptProjectBulkEditForm,
    ScriptProjectBulkImportForm,
    ScriptProjectEditForm,
    ScriptProjectFilterForm,
    ScriptProjectScriptFilesForm,
    ScriptProjectUploadForm,
)
from ..jobs import ProjectReconciliationJob
from ..models import ScriptProject, ScriptProjectRevision
from ..object_actions import ActivateRevision, AddScript, ReconcileSource, RepairScripts, SelectScriptFiles
from ..projects import activation
from ..projects.permissions import GATED_SOURCE_FIELDS, refuse_unpermitted_source_change
from ..storage.exceptions import ActivationError, RevisionCorruptError, StorageError
from ..storage.locks import project_lock, project_write_lock
from ..storage.service import require_default_database
from ..tables import ScriptProjectFileTable, ScriptProjectRevisionTable, ScriptProjectTable
from ..ui import ScriptProjectPanel, ScriptProjectSourcePanel, ScriptProjectStatePanel
from .revisions import activation_message

logger = logging.getLogger('netbox.plugins.netbox_scripts.views')


@register_model_view(ScriptProject, 'list', path='', detail=False)
class ScriptProjectListView(generic.ObjectListView):
    """List view for Script Projects."""

    # The default set also includes rename, which this model does not register, and
    # ActionsMixin filters by permission alone rather than by route.
    actions = (AddObject, BulkImport, BulkExport, BulkEdit, BulkDelete)
    queryset = ScriptProject.objects.select_related('data_source')
    table = ScriptProjectTable
    filterset = ScriptProjectFilterSet
    filterset_form = ScriptProjectFilterForm


@register_model_view(ScriptProject)
class ScriptProjectView(generic.ObjectView):
    """Detail view for a single Script Project."""

    # The state panel reads six fields off current_revision, which is active_revision first.
    queryset = ScriptProject.objects.select_related('data_source', 'active_revision')
    # Workflow order: add source, select its Script Files, then put it in service. Only one of the
    # first two ever renders, each for the source type it belongs to.
    actions = (
        AddScript,
        ReconcileSource,
        SelectScriptFiles,
        ActivateRevision,
        RepairScripts,
        CloneObject,
        EditObject,
        DeleteObject,
    )
    template_name = 'generic/object.html'
    layout = layout.SimpleLayout(
        left_panels=[
            ScriptProjectPanel(),
            TagsPanel(),
            CommentsPanel(),
        ],
        right_panels=[
            ScriptProjectSourcePanel(),
            ScriptProjectStatePanel(),
            CustomFieldsPanel(),
        ],
        bottom_panels=[
            ObjectsTablePanel(
                'netbox_scripts.scriptfile',
                filters={'project_id': lambda context: context['object'].pk},
            ),
            # Unfiltered by retirement on purpose: hiding a retired script would make one that
            # stopped being published look deleted while its row and Job history are still there.
            ObjectsTablePanel(
                'netbox_scripts.netboxscript',
                filters={'project_id': lambda context: context['object'].pk},
            ),
        ],
    )


@register_model_view(ScriptProject, 'activate', path='activate')
class ScriptProjectActivateView(generic.ObjectView):
    """
    Confirm and activate a particular validated revision of a Script Project.

    GET offers the accepted source when it is eligible, otherwise the newest eligible revision.
    POST uses only the revision identity submitted with that confirmation, and checks and activates
    it under one project lock, refusing a missing, foreign or no-longer-eligible revision.
    """

    queryset = ScriptProject.objects.select_related('data_source')
    template_name = 'netbox_scripts/scriptproject_activate.html'

    def get_required_permission(self):
        """Require the activate permission, granted separately from change."""
        return get_permission_for_model(self.queryset.model, 'activate')

    def get(self, request, **kwargs):
        """Show which revision would go live, or say that none can."""
        project = self.get_object(**kwargs)
        candidate = project.activatable_revision()
        form = ScriptProjectActivationForm(project=project, initial={'revision_id': candidate})
        return render(
            request,
            self.template_name,
            {
                'object': project,
                'candidate': candidate,
                'form': form,
                'return_url': project.get_absolute_url(),
            },
        )

    def post(self, request, **kwargs):
        """Activate the confirmed revision, reporting a refusal rather than raising at the user."""
        project = self.get_object(**kwargs)
        with project_lock(project.storage_key, using=require_default_database(project)):
            # Checked again under the lock, or a revision activated meanwhile takes the service's repair path.
            project = self.get_object(**kwargs)
            form = ScriptProjectActivationForm(request.POST, project=project)
            if not form.is_valid():
                if project.activatable_revision() is None:
                    messages.error(request, _('This Project has no validated revision to activate.'))
                else:
                    messages.error(request, _('The confirmed revision can no longer be activated.'))
                return redirect(project.get_absolute_url())
            candidate = form.cleaned_data['revision_id']
            try:
                result = activation.activate_revision(candidate)
            except (ActivationError, RevisionCorruptError) as error:
                # The project keeps serving whatever it served before.
                logger.warning(
                    'Revision %s of Script Project %s cannot be activated: %r', candidate.pk, project.pk, error
                )
                messages.error(request, _('The revision could not be activated. Check the server logs for details.'))
                return redirect(project.get_absolute_url())
            except (StorageError, OSError):
                logger.exception('Could not activate revision %s of Script Project %s.', candidate.pk, project.pk)
                messages.error(request, _('The revision could not be activated.'))
                return redirect(project.get_absolute_url())
        messages.success(request, activation_message(candidate, result.scripts))
        return redirect(project.get_absolute_url())


@register_model_view(ScriptProject, 'repair', path='repair')
class ScriptProjectRepairView(generic.ObjectView):
    """
    Republish a Project's Script rows from the revision it is already serving.

    A recovery action for rows that drifted from the snapshot they derive from, which the
    Activate routes cannot reach: both exclude the revision in force, so re-activating it has no
    operator route of its own. GET confirms and POST performs.

    Activation is the only path that derives rows under the project lock, so this re-activates
    rather than synchronizing rows directly. The queryset is narrowed to projects serving
    something, so the route does not apply to one that is not.
    """

    queryset = ScriptProject.objects.filter(active_revision__isnull=False).select_related('active_revision')
    template_name = 'netbox_scripts/scriptproject_repair.html'

    def get_required_permission(self):
        """Require the activate permission, granted separately from change."""
        return get_permission_for_model(self.queryset.model, 'activate')

    def get(self, request, **kwargs):
        """Confirm, naming the revision the rows would be rebuilt from."""
        project = self.get_object(**kwargs)
        return render(
            request,
            self.template_name,
            {'object': project, 'return_url': project.get_absolute_url()},
        )

    def post(self, request, **kwargs):
        """Republish, reporting how many rows moved rather than a bare success."""
        project = self.get_object(**kwargs)
        try:
            result = activation.activate_revision(project.active_revision, repair=True)
        except (ActivationError, RevisionCorruptError) as error:
            logger.warning(
                'Scripts for revision %s of Script Project %s cannot be repaired: %r',
                project.active_revision_id,
                project.pk,
                error,
            )
            messages.error(request, _('The Scripts could not be repaired. Check the server logs for details.'))
            return redirect(project.get_absolute_url())
        except (StorageError, OSError):
            logger.exception('Could not repair the Scripts of Script Project %s.', project.pk)
            messages.error(request, _('The Scripts could not be repaired.'))
            return redirect(project.get_absolute_url())
        if result.scripts.written:
            messages.success(
                request,
                ngettext(
                    'Repaired {count} Script of {project}.',
                    'Repaired {count} Scripts of {project}.',
                    result.scripts.written,
                ).format(count=result.scripts.written, project=project),
            )
        else:
            # The whole point of the action: a repair and a no-op must not look the same.
            messages.success(
                request,
                _('Every Script of {project} already matched its revision, so nothing was written.').format(
                    project=project
                ),
            )
        return redirect(project.get_absolute_url())


@register_model_view(ScriptProject, 'reconcile', path='reconcile')
class ScriptProjectReconcileView(generic.ObjectView):
    """
    Rebuild a Data Source-backed Project's source from its directory as it stands now.

    A project created today has no source until its Data Source next synchronizes, which could be
    hours away, so this reconciles against the current file inventory rather than waiting. It
    deliberately does not drive the Data Source's own synchronization: that inventory is what a
    project's source is built from, and refreshing it is the Data Source's own operation.

    The work itself is a job, because reconciliation reads a directory whose size is unknown
    until it is read and then writes content. Activation and repair verify an already staged
    tree, bounded at staging time, which is why those stay in the request. GET confirms
    and POST enqueues, and the queryset is narrowed to Data Source-backed projects, so the route
    does not apply to a project whose source is uploaded.
    """

    queryset = ScriptProject.objects.filter(source_type=ProjectSourceTypeChoices.DATA_SOURCE).select_related(
        'data_source'
    )
    template_name = 'netbox_scripts/scriptproject_reconcile.html'

    def get_required_permission(self):
        """Require the reconcile permission, granted separately from change."""
        return get_permission_for_model(self.queryset.model, 'reconcile')

    def get(self, request, **kwargs):
        """Confirm, naming the directory the source would be rebuilt from."""
        project = self.get_object(**kwargs)
        return render(
            request,
            self.template_name,
            {'object': project, 'return_url': project.get_absolute_url()},
        )

    def post(self, request, **kwargs):
        """Enqueue the reconciliation and say that it is under way."""
        project = self.get_object(**kwargs)
        ProjectReconciliationJob.enqueue_reconciliation(project)
        messages.success(
            request,
            _('Reconciling the source of {project} from {source}.').format(project=project, source=project.data_source),
        )
        return redirect(project.get_absolute_url())


@register_model_view(ScriptProject, 'revisions', path='revisions')
class ScriptProjectRevisionsView(generic.ObjectChildrenView):
    """
    A Script Project's revision history.

    Its own tab rather than a panel on the detail page: revisions are the project's history, so
    they are worth a page of their own and not worth the room on the page answering "what is
    this project serving now". No actions, because a revision is never edited or created by
    hand, and the ones that will act on it belong to the revision itself rather than the table.
    """

    queryset = ScriptProject.objects.select_related('data_source')
    child_model = ScriptProjectRevision
    table = ScriptProjectRevisionTable
    template_name = 'netbox_scripts/revision_table.html'
    actions = ()
    tab = ViewTab(
        label=_('Revisions'),
        badge=lambda obj: obj.revisions.count(),
        # The badge callable never receives the request, so the tab carries the permission and
        # core skips rendering it entirely rather than showing a count over an empty table.
        permission='netbox_scripts.view_scriptprojectrevision',
        weight=500,
    )

    def get_children(self, request, parent):
        """Return every revision of this project the caller may view, newest first."""
        return parent.revisions.restrict(request.user, 'view')


@register_model_view(ScriptProject, 'script_files', path='script-files')
class ScriptProjectScriptFilesView(generic.ObjectEditView):
    """Select a Script Project's executable script files from its own source."""

    queryset = ScriptProject.objects.select_related('data_source')
    form = ScriptProjectScriptFilesForm
    htmx_template_name = 'netbox_scripts/htmx/script_files_form.html'

    # The project's change permission is what restrict() needs, and the selection writes Script Files.
    additional_permissions = ('netbox_scripts.change_scriptfile',)

    def post(self, request, *args, **kwargs):
        """Save the selection, keeping an htmx refusal in the modal and reloading the page that opened it."""
        if not request.htmx:
            return super().post(request, *args, **kwargs)
        self.template_name = self.htmx_template_name
        response = super().post(request, *args, **kwargs)
        # A full reload, as NetBox's dashboard modals answer. htmx would act on HX-Location first.
        if location := response.headers.get('HX-Location'):
            response.headers['HX-Redirect'] = location
            del response.headers['HX-Location']
        return response


@register_model_view(ScriptProject, 'files', path='revision-files')
class ScriptProjectFilesView(generic.ObjectChildrenView):
    """
    List a Script Project's revision files, defaulting to the active revision.

    The active revision reflects the Project's current Script File selection.
    Other revisions reflect the selection recorded when they were staged.
    """

    # The badge reads only file_count, so the active revision's JSON stays unloaded.
    queryset = ScriptProject.objects.select_related('active_revision').defer(
        'active_revision__manifest',
        'active_revision__script_file_snapshot',
        'active_revision__validation_errors',
        'active_revision__discovered_scripts',
    )
    template_name = 'netbox_scripts/scriptproject_revision_files.html'
    table = ScriptProjectFileTable
    actions = (SelectScriptFiles,)
    tab = ViewTab(
        label=_('Revision Files'),
        badge=lambda obj: obj.active_revision.file_count if obj.active_revision else 0,
        permission='netbox_scripts.view_scriptprojectrevision',
        weight=550,
    )

    def get_children(self, request, parent):
        """Return the selected revision's files in path order."""
        # Manifest entries are dictionaries, so restrict access to the revision itself.
        revisions = parent.revisions.restrict(request.user, 'view')
        self.revisions = revisions.only('pk', 'digest', 'status', 'created')
        listed = revisions.only('digest', 'status', 'manifest', 'script_file_snapshot')
        if revision_id := request.GET.get('revision'):
            try:
                self.revision = get_object_or_404(listed, pk=revision_id)
            except ValueError as error:
                raise Http404 from error
        else:
            self.revision = listed.filter(pk=parent.active_revision_id).first()
        if self.revision is None:
            return []
        if self.revision.is_active:
            selected = set(parent.script_files.filter(enabled=True).values_list('source_path', flat=True))
        else:
            selected = {entry['source_path'] for entry in self.revision.script_file_snapshot}
        revision_id = self.revision.pk if self.revision.has_stored_source else None
        rows = [
            {**entry, 'script_file': entry['path'] in selected, 'revision_id': revision_id, 'file_index': index}
            for index, entry in enumerate(self.revision.manifest)
        ]
        return sorted(rows, key=lambda row: row['path'])

    def get_extra_context(self, request, instance):
        """Provide the selected revision and the available choices."""
        return {'revision': self.revision, 'revisions': self.revisions}

    def get(self, request, *args, **kwargs):
        """Reload the page when an HTMX request returns a 404."""
        try:
            return super().get(request, *args, **kwargs)
        except Http404:
            if not request.htmx:
                raise
            # HTMX would otherwise leave the previous revision's files visible.
            return HttpResponse(headers={'HX-Redirect': request.get_full_path()})


@register_model_view(ScriptProject, 'add', detail=False)
@register_model_view(ScriptProject, 'edit')
class ScriptProjectEditView(generic.ObjectEditView):
    """Create and edit view for a Script Project."""

    queryset = ScriptProject.objects.select_related('data_source')
    form = ScriptProjectEditForm


@register_model_view(ScriptProject, 'upload', path='upload', detail=False)
class ScriptProjectUploadView(generic.ObjectEditView):
    """Create a Script Project from one uploaded script."""

    queryset = ScriptProject.objects.select_related('data_source')
    form = ScriptProjectUploadForm

    # The upload declares its own script file, so it creates a Script File.
    additional_permissions = ('netbox_scripts.add_scriptfile',)


@register_model_view(ScriptProject, 'add_script', path='upload')
class ScriptProjectAddScriptView(generic.ObjectEditView):
    """
    Add one more script to an existing Script Project.

    Registered on the detail route, so the base view asks for the project's change permission
    rather than its add permission. That is the right side of the pair: the project exists and
    its source is being changed.
    """

    queryset = ScriptProject.objects.select_related('data_source')
    form = ScriptProjectAddScriptForm

    # The upload declares its own script file, so it creates a Script File.
    additional_permissions = ('netbox_scripts.add_scriptfile',)


@register_model_view(ScriptProject, 'delete')
class ScriptProjectDeleteView(generic.ObjectDeleteView):
    """Delete view for a single Script Project."""

    queryset = ScriptProject.objects.select_related('data_source')


@register_model_view(ScriptProject, 'bulk_edit', path='edit', detail=False)
class ScriptProjectBulkEditView(generic.BulkEditView):
    """Bulk edit view for Script Projects."""

    queryset = ScriptProject.objects.select_related('data_source')
    filterset = ScriptProjectFilterSet
    table = ScriptProjectTable
    form = ScriptProjectBulkEditForm

    def pre_save_operations(self, form, obj):
        """Refuse a source-field move by a user who may not activate this Project."""
        # Not the form's clean(): a "Set null" tick is _nullify on the request, unseen by a form.
        # Core honours a tick only for nullable_fields, so the gate reads it the same way.
        nullified = set(self.request.POST.getlist('_nullify')) & set(form.nullable_fields)
        touched = (set(form.changed_data) | nullified) & set(GATED_SOURCE_FIELDS)
        submitted = {field: None if field in nullified else form.cleaned_data[field] for field in touched}
        refuse_unpermitted_source_change(self.request.user, obj, submitted)

    def _update_objects(self, form, request):
        """Lock every selected Project for the rest of NetBox's transaction, before NetBox reads the rows."""
        using = router.db_for_write(self.queryset.model)
        storage_keys = (
            ScriptProject.objects.using(using)
            .filter(pk__in=[project.pk for project in form.cleaned_data['pk']])
            # The REST lock-order mixin's order, which a bulk edit has to share.
            .order_by('name', 'pk')
            .values_list('storage_key', flat=True)
        )
        for storage_key in storage_keys:
            with project_write_lock(storage_key, using=using):
                pass
        return super()._update_objects(form, request)


@register_model_view(ScriptProject, 'bulk_delete', path='delete', detail=False)
class ScriptProjectBulkDeleteView(generic.BulkDeleteView):
    """Bulk delete view for Script Projects."""

    # The REST lock-order mixin's order, which a bulk delete has to share.
    queryset = ScriptProject.objects.select_related('data_source').order_by('name', 'pk')
    filterset = ScriptProjectFilterSet
    table = ScriptProjectTable


@register_model_view(ScriptProject, 'bulk_import', path='import', detail=False)
class ScriptProjectBulkImportView(generic.BulkImportView):
    """Bulk import view for Script Projects."""

    queryset = ScriptProject.objects.select_related('data_source')
    model_form = ScriptProjectBulkImportForm

    def save_object(self, object_form, request):
        """Refuse a source-field move on a record that updates an existing Project, then save."""
        instance = object_form.instance
        # The pk test only saves a query: moved_source_fields finds no row for an unsaved instance.
        if instance.pk:
            fields = (instance._meta.get_field(name) for name in GATED_SOURCE_FIELDS)
            # Instance values, not cleaned_data: a blank CSV cell is omitted and keeps the stored value.
            # attname, so the FK id is read without fetching the row.
            submitted = {field.name: getattr(instance, field.attname) for field in fields}
            refuse_unpermitted_source_change(request.user, instance, submitted)
        return super().save_object(object_form, request)

    def create_and_update_objects(self, form, request):
        """Lock every Project the import updates for the rest of NetBox's transaction, before NetBox reads the rows."""
        using = router.db_for_write(self.queryset.model)
        storage_keys = (
            ScriptProject.objects.using(using)
            # Only what NetBox reads: the ids are unchecked input, and the view admits any user with add.
            .restrict(request.user, 'change')
            .filter(pk__in=[int(record['id']) for record in form.cleaned_data['data'] if record.get('id')])
            # The REST lock-order mixin's order, which a bulk import has to share.
            .order_by('name', 'pk')
            .values_list('storage_key', flat=True)
        )
        for storage_key in storage_keys:
            with project_write_lock(storage_key, using=using):
                pass
        return super().create_and_update_objects(form, request)
