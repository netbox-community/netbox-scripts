import logging
from contextlib import ExitStack, contextmanager
from datetime import datetime

from django.contrib import messages
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _

from core.choices import JobStatusChoices
from core.models import Job, ObjectType
from core.tables import JobLogEntryTable
from extras.ui.panels import CustomFieldsPanel, TagsPanel
from netbox.config import get_config
from netbox.object_actions import BulkEdit, BulkExport, EditObject
from netbox.ui import layout
from netbox.ui.panels import CommentsPanel
from netbox.views import generic
from utilities.forms import restrict_form_fields
from utilities.htmx import htmx_partial
from utilities.permissions import get_permission_for_model
from utilities.querydict import normalize_querydict
from utilities.request import copy_safe_request
from utilities.views import ViewTab, register_model_view

from ..choices import ScriptListViewChoices
from ..constants import LOG_LEVEL_RANK
from ..execution.context import LOAD_FAILURES, ScriptNotExecutableError, script_class_context
from ..execution.inputs import format_input_summary, summarize_inputs
from ..filtersets import NetBoxScriptFilterSet, ScriptFileFilterSet
from ..forms import (
    NetBoxScriptBulkEditForm,
    NetBoxScriptEditForm,
    NetBoxScriptFilterForm,
    ScriptFileEditForm,
    ScriptFileFilterForm,
)
from ..jobs import NetBoxScriptJob
from ..models import NetBoxScript, ScriptFile
from ..object_actions import RunScript
from ..preferences import SCRIPT_LIST_VIEW
from ..projects.validation import storage_failure_reason
from ..scripts.logging import LogLevelChoices
from ..tables import NetBoxScriptGroupedTable, NetBoxScriptLogTable, NetBoxScriptTable, ScriptFileTable
from ..ui import NetBoxScriptPanel, NetBoxScriptStatePanel, ScriptFileDiscoveryPanel, ScriptFilePanel

logger = logging.getLogger('netbox.plugins.netbox_scripts.views')

# A scheduled run can be days out, so it is not polled at the rate of one already moving.
DEFAULT_POLL_INTERVAL = '5s'
POLL_INTERVALS = {JobStatusChoices.STATUS_SCHEDULED: '60s'}


@register_model_view(NetBoxScript, 'list', path='', detail=False)
class NetBoxScriptListView(generic.ObjectListView):
    """List view for Scripts, retired ones included, as a table or grouped by Project."""

    # ObjectListView defaults to add, import, export, bulk edit, rename, and delete, and
    # ActionsMixin filters those by permission alone, never by whether the route exists. Rows
    # are derived, so only these two have one.
    actions = (BulkExport, BulkEdit)
    # select_related is load bearing: the table linkifies project, so without it the list
    # issues one query per row.
    queryset = NetBoxScript.objects.select_related('project', 'last_seen_revision')
    table = NetBoxScriptTable
    filterset = NetBoxScriptFilterSet
    filterset_form = NetBoxScriptFilterForm
    template_name = 'netbox_scripts/netboxscript_list.html'

    def get(self, request):
        """Select the list view and save explicit choices for signed-in users."""
        view = request.GET.get('view')
        if view in ScriptListViewChoices.values():
            if request.user.is_authenticated and request.user.config.get(SCRIPT_LIST_VIEW) != view:
                request.user.config.set(SCRIPT_LIST_VIEW, view, commit=not get_config().MAINTENANCE_MODE)
        else:
            view = request.user.config.get(SCRIPT_LIST_VIEW) if request.user.is_authenticated else None
        # Exports and partial updates keep the table.
        if view == ScriptListViewChoices.GROUPED and 'export' not in request.GET and not htmx_partial(request):
            self.table = NetBoxScriptGroupedTable
        return super().get(request)

    def get_extra_context(self, request):
        """Build view links, preserving filters and resetting page, sort and table configuration."""
        params = request.GET.copy()
        for name in ('page', 'sort', 'tableconfig_id'):
            params.pop(name, None)
        params['view'] = ScriptListViewChoices.TABLE
        table_view_url = f'?{params.urlencode()}'
        params['view'] = ScriptListViewChoices.GROUPED
        return {
            'grouped': self.table is NetBoxScriptGroupedTable,
            'table_view_url': table_view_url,
            'grouped_view_url': f'?{params.urlencode()}',
        }


@register_model_view(NetBoxScript)
class NetBoxScriptView(generic.ObjectView):
    """Detail view for a single Script."""

    queryset = NetBoxScript.objects.select_related('project', 'last_seen_revision')
    # No clone or delete: rows are derived from an activated revision, so the only authored
    # fields are the administrator's.
    actions = (RunScript, EditObject)
    layout = layout.SimpleLayout(
        left_panels=[
            NetBoxScriptPanel(),
            TagsPanel(),
            CommentsPanel(),
        ],
        right_panels=[
            NetBoxScriptStatePanel(),
            CustomFieldsPanel(),
        ],
    )


# No 'add' route is registered, which keeps the surface honest and also settles the
# add-versus-change permission question: an edit route always has a pk, so ObjectEditView
# requires the change permission.
@register_model_view(NetBoxScript, 'edit')
class NetBoxScriptEditView(generic.ObjectEditView):
    """Edit view for the administrator-owned fields of a Script."""

    queryset = NetBoxScript.objects.all()
    form = NetBoxScriptEditForm


@register_model_view(NetBoxScript, 'bulk_edit', path='edit', detail=False)
class NetBoxScriptBulkEditView(generic.BulkEditView):
    """Bulk edit view for Scripts, so enabled can be set across many rows."""

    queryset = NetBoxScript.objects.select_related('project')
    filterset = NetBoxScriptFilterSet
    table = NetBoxScriptTable
    form = NetBoxScriptBulkEditForm

    def get_queryset(self, request):
        """Return Scripts in primary-key order when a bulk edit is applied, to match synchronization."""
        queryset = super().get_queryset(request)
        return queryset.order_by('pk') if '_apply' in request.POST else queryset


@register_model_view(NetBoxScript, 'run', path='run')
class NetBoxScriptRunView(generic.ObjectView):
    """
    Collect one Script's inputs and enqueue a run of them.

    GET builds the script's own run form out of the revision its project is serving, so the
    fields are whatever that source declares. POST validates and enqueues, then sends the
    operator to the result. A script that cannot run renders its reason rather than a form.

    The permission is the model's own run action, granted separately from change, because
    running a script and editing its administrative fields are different privileges.
    """

    # The detail view's row, so the controls do not change between tabs.
    actions = (RunScript, EditObject)
    # script_class_context walks project.active_revision, so the run needs the object, not the id.
    queryset = NetBoxScript.objects.select_related('project', 'project__active_revision')
    template_name = 'netbox_scripts/netboxscript_run.html'
    # Visible for a script that cannot run, matching the button, which renders inert rather
    # than hidden so an operator sees the reason.
    tab = ViewTab(
        label=_('Run'),
        permission='netbox_scripts.run_netboxscript',
        weight=1000,
    )

    def get_required_permission(self):
        """Require the run action rather than view, which is what this page actually does."""
        return get_permission_for_model(NetBoxScript, 'run')

    def _build_form(self, script, instance, *args, **kwargs):
        """Build the run form with the Script's execution defaults, limited to objects the user can view."""
        form = instance.as_form(
            *args,
            commit_default=script.commit_default,
            notifications_default=script.notifications_default,
            **kwargs,
        )
        restrict_form_fields(form, self.request.user)
        return form

    def get(self, request, **kwargs):
        """Render the run form while its revision namespace remains loaded."""
        return self._run(request, self.get_object(**kwargs), initial=normalize_querydict(request.GET))

    def post(self, request, **kwargs):
        """Validate submitted inputs while their revision namespace remains loaded."""
        return self._run(request, self.get_object(**kwargs), request.POST, request.FILES)

    def _run(self, request, script, *args, **kwargs):
        with self._load(script) as (script_class, reason):
            if script_class is None:
                return self._render(request, script, None, None, reason)
            scheduling_permitted = request.user.has_perm(get_permission_for_model(NetBoxScript, 'schedule'), script)
            try:
                instance = script_class()
                instance.scheduling_permitted = scheduling_permitted
                form = self._build_form(script, instance, *args, **kwargs)
                if request.method != 'POST':
                    return self._render(request, script, form, instance, None)
                if not form.is_valid():
                    self._show_errors(request, instance, form)
                    return self._render(request, script, form, instance, None)
                input_summary = summarize_inputs(instance, form)
            except Exception:
                logger.exception('Could not prepare or validate the run form for Script %s.', script.pk)
                reason = _(
                    "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                    'server logs for details.'
                )
                return self._render(request, script, None, None, reason)
            return self._enqueue(request, script, instance, form, input_summary)

    def _show_errors(self, request, instance, form):
        """Surface errors the run page would not otherwise show."""
        # A variable the layout leaves out has no input to show its errors beside, so they become general ones.
        shown = {name for _label, names in instance.get_fieldsets() for name in names}
        for name, errors in list(form.errors.items()):
            if name != NON_FIELD_ERRORS and name not in shown:
                for error in errors:
                    form.add_error(None, _('{field}: {error}').format(field=form[name].label, error=error))
        # A variable named non_field_errors hides the form's method from NetBox's templates.
        if 'non_field_errors' in form.fields:
            for error in form.non_field_errors():
                messages.error(request, error)

    def _enqueue(self, request, script, instance, form, input_summary):
        """Enqueue a validated run while its revision namespace remains loaded."""
        data = dict(form.cleaned_data)
        # Popped, so the execution parameters never reach the script as variable values.
        commit = data.pop('_commit', True)
        schedule_at = data.pop('_schedule_at', None)
        interval = data.pop('_interval', None)
        notifications = data.pop('_notifications', None) or None
        try:
            job = NetBoxScriptJob.enqueue_run(
                script,
                data=data,
                commit=commit,
                schedule_at=schedule_at,
                interval=interval,
                notifications=notifications,
                input_summary=input_summary,
                # The worker is another process, so the request has to be picklable and
                # stripped of anything sensitive before it travels.
                request=copy_safe_request(request),
                user=request.user,
            )
        except ScriptNotExecutableError as error:
            # A race against an administrator, since the same condition was checked above.
            return self._render(request, script, form, instance, str(error))
        except ValidationError as error:
            return self._render(request, script, form, instance, ' '.join(error.messages))
        messages.success(request, _('{script} was queued to run.').format(script=script))
        return redirect('plugins:netbox_scripts:netboxscript_result', pk=script.pk, job_pk=job.pk)

    @contextmanager
    def _load(self, script):
        """Yield the script class or a load refusal while holding its import context."""
        if not script.is_executable:
            yield None, _('This Script cannot be run. {reason}').format(reason=script.run_refusal_reason)
            return
        with ExitStack() as stack:
            try:
                script_class = stack.enter_context(script_class_context(script))
            except LOAD_FAILURES as error:
                # script_class_context wraps what resolving the class raised, so the cause is what gets checked.
                if replacement := storage_failure_reason(error.__cause__):
                    logger.exception('Could not load Script %s from its source.', script.pk)
                yield (
                    None,
                    _('The Script could not be loaded from its source: {error}').format(error=replacement or error),
                )
                return
            yield script_class, None

    def _render(self, request, script, form, instance, reason):
        return render(
            request,
            self.template_name,
            {
                'object': script,
                'form': form,
                # The fieldset layout belongs to the class, not the form it built.
                'instance': instance,
                'reason': reason,
                # model_view_tabs marks a tab active by comparing it to this.
                'tab': self.tab,
            },
        )


@register_model_view(NetBoxScript, 'result', path='results/<int:job_pk>')
class NetBoxScriptResultView(generic.ObjectView):
    """
    Display the results of a Script run.

    The Script log is filtered by the requested threshold, while the Job log is displayed in its entirety.

    The result body is refreshed while the Job has not finished.
    """

    actions = (RunScript, EditObject)
    # The page polls itself while a run is live, and the button's refusal check reads the project.
    queryset = NetBoxScript.objects.select_related('project')
    template_name = 'netbox_scripts/netboxscript_result.html'
    partial_template_name = 'netbox_scripts/inc/netboxscript_result_body.html'
    log_template_name = 'netbox_scripts/inc/netboxscript_result_log.html'

    def get(self, request, pk, job_pk, **kwargs):
        """Render one run's logs, the body alone for the page's poll, or the Script log alone for its links."""
        script = self.get_object(pk=pk)
        job = get_object_or_404(
            Job.objects.restrict(request.user, 'view'),
            pk=job_pk,
            object_type=ObjectType.objects.get_for_model(NetBoxScript),
            object_id=script.pk,
        )
        threshold = request.GET.get('log_threshold')
        # Normalized here as well as in log_rows, so the dropdown can mark the level in force.
        if threshold not in LOG_LEVEL_RANK:
            threshold = LogLevelChoices.LOG_INFO
        table = NetBoxScriptLogTable(log_rows(job, threshold))
        table.configure(request)
        # A sort stays out, since configure() would save it again on every poll.
        poll_query = {'log_threshold': threshold}
        for name in ('page', 'per_page'):
            if name in request.GET:
                poll_query[name] = request.GET[name]
        context = {
            'object': script,
            'job': job,
            # Keep the Job log independent of Script log pagination and sorting.
            'job_log_table': JobLogEntryTable(job.log_entries, orderable=False),
            'table': table,
            'output': (job.data or {}).get('output') or '',
            'inputs': format_input_summary((job.data or {}).get('input_summary')),
            'log_threshold': threshold,
            # A mapping, so the template can look the current level up as well as iterate.
            'log_levels': dict(LogLevelChoices),
            'in_flight': job.status not in JobStatusChoices.TERMINAL_STATE_CHOICES,
            'poll_interval': POLL_INTERVALS.get(job.status, DEFAULT_POLL_INTERVAL),
            # Not reversed in the template, where djLint reads the url tag's kwargs as
            # repeated HTML attributes.
            'poll_url': f'{request.path}?{urlencode(poll_query)}',
        }
        # htmx swaps a history restore into the whole page, so it gets the whole page.
        if not request.htmx or request.htmx.history_restore_request:
            return render(request, self.template_name, context)
        if request.htmx.target == 'script-log':
            return render(request, self.log_template_name, context)
        return render(request, self.partial_template_name, context)


def log_rows(job, threshold):
    """
    Return one run's Script log entries as table rows, dropping anything below the given level.

    Unrecognised thresholds and log statuses are treated as Info when filtering.
    """
    ranks = LOG_LEVEL_RANK
    entries = (job.data or {}).get('log') or []
    info_rank = ranks[LogLevelChoices.LOG_INFO]
    minimum = ranks.get(threshold, info_rank)
    rows = []
    for entry in entries:
        if ranks.get(entry.get('status'), info_rank) < minimum:
            continue
        rows.append(
            {
                'index': len(rows) + 1,
                'time': datetime.fromisoformat(entry['time']) if entry.get('time') else None,
                'status': entry.get('status'),
                'object': entry.get('obj'),
                'url': entry.get('url'),
                'message': entry.get('message'),
            }
        )
    return rows


@register_model_view(ScriptFile, 'list', path='', detail=False)
class ScriptFileListView(generic.ObjectListView):
    """List view for Script Files."""

    # Declarations are made on the Project, so no create, delete or bulk delete route exists.
    actions = (BulkExport,)
    queryset = ScriptFile.objects.select_related('project', 'last_discovered_revision')
    table = ScriptFileTable
    filterset = ScriptFileFilterSet
    filterset_form = ScriptFileFilterForm


@register_model_view(ScriptFile)
class ScriptFileView(generic.ObjectView):
    """Detail view for a single Script File."""

    # The default's Clone and Delete have no route here, and buttons/delete.html renders its
    # href unguarded, so Delete would open an empty modal.
    actions = (EditObject,)
    queryset = ScriptFile.objects.select_related('project')
    template_name = 'generic/object.html'
    layout = layout.SimpleLayout(
        left_panels=[
            ScriptFilePanel(),
            TagsPanel(),
            CommentsPanel(),
        ],
        right_panels=[
            ScriptFileDiscoveryPanel(),
            CustomFieldsPanel(),
        ],
    )


@register_model_view(ScriptFile, 'edit')
class ScriptFileEditView(generic.ObjectEditView):
    """Edit view for a single Script File. Its project and source path are frozen."""

    queryset = ScriptFile.objects.select_related('project')
    form = ScriptFileEditForm
