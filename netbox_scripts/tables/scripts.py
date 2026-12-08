from itertools import groupby
from operator import attrgetter

import django_tables2 as tables
from django.utils.html import format_html
from django.utils.text import Truncator
from django.utils.translation import gettext_lazy as _

from core.models import Job
from netbox.tables import BaseTable, PrimaryModelTable, columns
from utilities.validators import url_scheme_is_allowed

from ..execution.inputs import format_input_summary
from ..models import NetBoxScript, ScriptFile, ScriptProject
from ..scripts.logging import LogLevelChoices


class NetBoxScriptTable(PrimaryModelTable):
    """Table for the Script list view. Retirement is a default column, not a filter."""

    display_name = tables.Column(
        linkify=True,
    )
    project = tables.Column(
        linkify=True,
    )
    enabled = columns.BooleanColumn()
    is_retired = columns.BooleanColumn()
    last_seen_revision = tables.Column(linkify=True)
    tags = columns.TagColumn(
        url_name='plugins:netbox_scripts:netboxscript_list',
    )
    # Drops the default 'delete' item, which reverses a route this model does not register.
    # ActionsColumn resolves a URL for every action the viewer holds the permission for, so
    # the default renders fine for a narrowly permissioned user and raises for a superuser.
    # Run is an extra button rather than a member of the set: the set is a fixed class-level
    # dict of edit, delete and changelog, so naming anything else raises KeyError.
    actions = columns.ActionsColumn(
        actions=('edit', 'changelog'),
        extra_buttons="{% include 'netbox_scripts/inc/script_actions.html' %}",
    )

    class Meta(PrimaryModelTable.Meta):
        model = NetBoxScript
        fields = (
            'pk',
            'id',
            'display_name',
            'project',
            'module_path',
            'class_name',
            'enabled',
            'is_retired',
            'last_seen_revision',
            'description',
            'comments',
            'owner',
            'owner_group',
            'tags',
            'created',
            'last_updated',
        )
        default_columns = ('display_name', 'project', 'module_path', 'class_name', 'enabled', 'is_retired')


class NetBoxScriptGroupedTable(NetBoxScriptTable):
    """Scripts grouped by Project in a fixed order."""

    class Meta(NetBoxScriptTable.Meta):
        orderable = False

    def configure(self, request):
        """Configure the table, then record which of the page's Projects the user can view."""
        super().configure(request)
        project_ids = {row.record.project_id for row in self.page.object_list}
        self.viewable_project_ids = set(
            ScriptProject.objects.restrict(request.user, 'view').filter(pk__in=project_ids).values_list('pk', flat=True)
        )

    @property
    def groups(self):
        """The current page's rows as (Project, [row, ...]) pairs, in page order."""
        groups = []
        for _project_id, project_rows in groupby(self.page.object_list, key=attrgetter('record.project_id')):
            rows = list(project_rows)
            groups.append((rows[0].record.project, rows))
        return groups


class NetBoxScriptLogTable(BaseTable):
    """
    The Script log one run recorded, read back out of the Job rather than out of a model.

    Rows are the plain dictionaries the authoring API's logging helpers build, so this table is
    fed a list and has no queryset behind it.
    """

    index = tables.Column(
        verbose_name=_('Line'),
    )
    time = columns.DateTimeColumn(
        verbose_name=_('Time'),
        timespec='seconds',
    )
    status = tables.Column(
        verbose_name=_('Level'),
    )
    object = tables.Column(
        verbose_name=_('Object'),
    )
    message = columns.MarkdownColumn(
        verbose_name=_('Message'),
    )

    class Meta(BaseTable.Meta):
        empty_text = _('No Script log entries to display.')
        fields = ('index', 'time', 'status', 'object', 'message')
        default_columns = ('index', 'time', 'status', 'object', 'message')

    def render_status(self, value):
        """Render one level as its badge, using the colour and label its ChoiceSet already carries."""
        return format_html(
            '<span class="badge text-bg-{}">{}</span>',
            LogLevelChoices.colors.get(value, 'secondary'),
            dict(LogLevelChoices).get(value, value),
        )

    def render_object(self, value, record):
        """Link the logged object when the run recorded a URL a browser may follow."""
        url = record.get('url')
        # A script author can log any object, and get_absolute_url() is whatever that class
        # returns, including a non-string, which urlparse raises AttributeError on.
        if not isinstance(url, str) or not url_scheme_is_allowed(url):
            return value
        return format_html('<a href="{}">{}</a>', url, value)


class ScriptInputsColumn(tables.Column):
    """The recorded inputs of each Script run on a page of Jobs."""

    def __init__(self):
        super().__init__(accessor='pk', verbose_name=_('Script Inputs'), orderable=False, exclude_from_export=True)
        self.summaries = None

    def render(self, value, table):
        """Render one Job's recorded values on one line, or the placeholder for a Job without any."""
        if self.summaries is None:
            # Both Jobs views defer data, so the page's summaries are read once, in one query.
            self.summaries = dict(
                Job.objects.filter(
                    pk__in=[job.pk for job in table.paginated_rows.data],
                    object_type__app_label=NetBoxScript._meta.app_label,
                    object_type__model=NetBoxScript._meta.model_name,
                ).values_list('pk', 'data__input_summary')
            )
        rows = [row for row in format_input_summary(self.summaries.get(value))['rows'] if row['recorded']]
        if not rows:
            return table.default
        return Truncator(', '.join(f'{row["label"]}: {row["text"]}' for row in rows)).chars(200)


class ScriptFileTable(PrimaryModelTable):
    """Table for the Script File list view. Rows offer edit and changelog."""

    source_path = tables.Column(
        linkify=True,
    )
    project = tables.Column(
        linkify=True,
    )
    enabled = columns.BooleanColumn()
    discovery_status = columns.ChoiceFieldColumn()
    last_discovered_revision = tables.Column(linkify=True)
    tags = columns.TagColumn(
        url_name='plugins:netbox_scripts:scriptfile_list',
    )
    # No delete route here, and the default raises for whoever holds the permission.
    actions = columns.ActionsColumn(
        actions=('edit', 'changelog'),
    )

    class Meta(PrimaryModelTable.Meta):
        model = ScriptFile
        fields = (
            'pk',
            'id',
            'source_path',
            'project',
            'enabled',
            'discovery_status',
            'discovery_error',
            'last_discovered_revision',
            'description',
            'comments',
            'owner',
            'owner_group',
            'tags',
            'created',
            'last_updated',
        )
        default_columns = ('source_path', 'project', 'enabled', 'discovery_status')
