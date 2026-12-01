import re
import uuid

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils.html import conditional_escape, escape

from core.models import Job, ObjectType
from core.tables import JobTable
from netbox_scripts.models import NetBoxScript, ScriptProject
from netbox_scripts.tables import NetBoxScriptLogTable, NetBoxScriptTable, ScriptFileTable
from netbox_scripts.tests.plugin_testing import recorded_inputs
from utilities.testing import TableTestCases


class NetBoxScriptTableTestCase(TableTestCases.StandardTableTestCase):
    table = NetBoxScriptTable


class NetBoxScriptLogTableTestCase(TestCase):
    """The run log links a logged object, and refuses a scheme a browser must not follow."""

    def row(self, url):
        return [{'index': 1, 'time': None, 'status': 'info', 'object': 'thing', 'url': url, 'message': 'ran'}]

    def rendered(self, url):
        table = NetBoxScriptLogTable(self.row(url))
        return ''.join(str(cell) for cell in table.rows[0].get_cell('object'))

    def test_a_relative_url_is_linked(self):
        self.assertIn('href="/dcim/sites/1/"', self.rendered('/dcim/sites/1/'))

    def test_a_non_string_url_does_not_crash_the_column(self):
        for url in (5, True, ['/x'], {'a': 1}):
            with self.subTest(url=url):
                self.assertNotIn('href=', self.rendered(url))

    def test_a_javascript_url_is_rendered_as_plain_text(self):
        # format_html escapes for HTML context but does not constrain the scheme.
        rendered = self.rendered('javascript:alert(1)')

        self.assertNotIn('href=', rendered)
        self.assertIn('thing', rendered)


class ScriptInputsColumnTestCase(TestCase):
    """The Script Inputs column on core's JobTable, from its page read to its export."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username='inputs-column')
        project = ScriptProject.objects.create(name='Column Project', key='column-project')
        cls.script = NetBoxScript.objects.create(project=project, module_path='deploy', class_name='Deploy')
        cls.jobs = [cls.script_job({'input_summary': recorded_inputs(f'DC {index}')}) for index in range(10)]

    @classmethod
    def script_job(cls, data):
        return Job.objects.create(
            name='Run Script',
            job_id=uuid.uuid4(),
            object_type=ObjectType.objects.get_for_model(NetBoxScript),
            object_id=cls.script.pk,
            data=data,
        )

    def table(self, *jobs, **params):
        """Return a JobTable of the given Jobs, newest first, configured with the column shown."""
        request = RequestFactory().get('/', {'include_columns': 'script_inputs', **params})
        request.user = self.user
        table = JobTable(Job.objects.filter(pk__in=[job.pk for job in jobs]).defer('data').order_by('-pk'))
        table.configure(request)
        return table

    def test_a_page_reads_its_summaries_in_one_query(self):
        table = self.table(*self.jobs, per_page=2, page=2)
        rows = list(table.page.object_list)
        self.assertEqual([row.record.pk for row in rows], [self.jobs[7].pk, self.jobs[6].pk])

        with CaptureQueriesContext(connection) as queries:
            cells = [row.get_cell('script_inputs') for row in rows]

        self.assertEqual(len(queries), 1)
        requested = re.search(r'"core_job"\."id" IN \(([^)]*)\)', queries[0]['sql'])
        self.assertIsNotNone(requested)
        self.assertEqual({int(pk) for pk in requested.group(1).split(',')}, {self.jobs[7].pk, self.jobs[6].pk})
        self.assertEqual(cells, ['Site: DC 7 (dcim.site:3)', 'Site: DC 6 (dcim.site:3)'])

    def test_jobs_without_recorded_inputs_show_the_placeholder(self):
        jobs = {
            'another-kind': Job.objects.create(
                name='Other', job_id=uuid.uuid4(), data={'input_summary': recorded_inputs('Elsewhere')}
            ),
            'before-the-upgrade': self.script_job({}),
            'event-rule': self.script_job({'input_summary': None}),
            'nothing-recorded': self.script_job(
                {
                    'input_summary': {
                        'version': 1,
                        'fields': [
                            {'name': 'token', 'label': 'Token', 'state': 'redacted'},
                            {'name': 'shape', 'label': 'Shape', 'state': 'omitted'},
                        ],
                    }
                }
            ),
        }
        table = self.table(*jobs.values())

        cells = {row.record.pk: row.get_cell('script_inputs') for row in table.page.object_list}

        for case, job in jobs.items():
            with self.subTest(case=case):
                self.assertEqual(cells[job.pk], table.default)

    def test_recorded_text_is_escaped_in_the_column(self):
        job = self.script_job({'input_summary': recorded_inputs('<b>DC 1</b>')})

        cell = conditional_escape(next(iter(self.table(job).page.object_list)).get_cell('script_inputs'))

        self.assertIn(escape('<b>DC 1</b>'), cell)
        self.assertNotIn('<b>DC 1</b>', cell)

    def test_a_long_summary_is_shortened(self):
        job = self.script_job({'input_summary': recorded_inputs('x' * 250)})

        cell = next(iter(self.table(job).page.object_list)).get_cell('script_inputs')

        self.assertEqual(len(cell), 200)
        self.assertTrue(cell.endswith('\N{HORIZONTAL ELLIPSIS}'))

    def test_the_column_is_left_out_of_exports(self):
        header = next(iter(self.table(*self.jobs).as_values()))

        self.assertIn('ID', header)
        self.assertNotIn('Script Inputs', header)


class ScriptFileTableTestCase(TableTestCases.StandardTableTestCase):
    table = ScriptFileTable
