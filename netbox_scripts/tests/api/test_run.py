import json
import pickle
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from rest_framework import status

from core.choices import JobNotificationChoices, JobStatusChoices
from core.models import Job, ObjectType
from netbox_scripts.jobs import NetBoxScriptJob
from netbox_scripts.models import NetBoxScript, ScriptFile, ScriptProject
from netbox_scripts.projects.activation import activate_revision
from netbox_scripts.projects.validation import validate_revision
from netbox_scripts.runtime.exceptions import LocalCacheError, ScriptFileImportError
from netbox_scripts.scripts import BaseScript
from netbox_scripts.storage import service
from netbox_scripts.tests.plugin_testing import PluginAPIViewTestCase
from netbox_scripts.tests.views.test_run import CHECKS_A_PATH, CHECKS_A_RANGE, TAKES_A_NAME, RunViewTestMixin
from users.models import ObjectPermission
from utilities.datetime import local_now
from utilities.testing import APITestCase

# Declared unsafe to run unattended, so this endpoint must refuse a schedule for it.
UNSCHEDULABLE = (
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class RunNow(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Run It Now'\n"
    b'        scheduling_enabled = False\n\n'
    b'    def run(self, data, commit):\n'
    b"        self.log_success('ran')\n"
)

# A required FileVar, which only a multipart request can supply a value for.
TAKES_A_FILE = (
    b'from netbox_scripts.scripts import FileVar, Script\n\n\n'
    b'class ReadFile(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Read One File'\n\n"
    b"    attachment = FileVar(label='Attachment')\n\n"
    b'    def run(self, data, commit):\n'
    b"        return data['attachment'].read().decode()\n"
)

# The same variable declared optional, so an omitted file is a valid request rather than a 400.
TAKES_AN_OPTIONAL_FILE = (
    b'from netbox_scripts.scripts import FileVar, Script\n\n\n'
    b'class ReadMaybe(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Read One File If Given'\n\n"
    b"    attachment = FileVar(label='Attachment', required=False)\n\n"
    b'    def run(self, data, commit):\n'
    b"        return 'got it' if data['attachment'] else 'nothing'\n"
)

# A checkbox reads the posted data and never the files, so an upload of the same name leaves it False.
TAKES_A_FLAG = (
    b'from netbox_scripts.scripts import BooleanVar, Script\n\n\n'
    b'class ReadFlag(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Read One Flag'\n\n"
    b"    apply = BooleanVar(label='Apply')\n\n"
    b'    def run(self, data, commit):\n'
    b"        return repr(data['apply'])\n"
)

# A variable whose own field cleans the upload into its lines, so the cleaned value is not the file.
CLEANS_A_FILE = (
    b'from django import forms\n\n'
    b'from netbox_scripts.scripts import FileVar, Script\n\n\n'
    b'class LinesField(forms.FileField):\n'
    b'    def clean(self, data, initial=None):\n'
    b'        return super().clean(data, initial).read().decode().splitlines()\n\n\n'
    b'class LinesVar(FileVar):\n'
    b'    form_field = LinesField\n\n\n'
    b'class CountLines(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Count Lines'\n\n"
    b"    rows = LinesVar(label='Rows')\n\n"
    b'    def run(self, data, commit):\n'
    b"        return repr(data['rows'])\n"
)

# A variable whose own field reads the upload's header line and returns the upload, so the run reads on from row one.
SKIPS_A_HEADER = (
    b'from django import forms\n\n'
    b'from netbox_scripts.scripts import FileVar, Script\n\n\n'
    b'class HeaderSkippingField(forms.FileField):\n'
    b'    def clean(self, data, initial=None):\n'
    b'        upload = super().clean(data, initial)\n'
    b'        upload.readline()\n'
    b'        return upload\n\n\n'
    b'class HeaderSkippingVar(FileVar):\n'
    b'    form_field = HeaderSkippingField\n\n\n'
    b'class ReadRows(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Read Rows'\n\n"
    b"    rows = HeaderSkippingVar(label='Rows')\n\n"
    b'    def run(self, data, commit):\n'
    b"        return data['rows'].read().decode()\n"
)

# Variables named after the five run parameters, told apart from them only by arriving as file parts.
NAMED_LIKE_PARAMETERS = (
    b'from netbox_scripts.scripts import FileVar, Script, StringVar\n\n\n'
    b'class TakeNamedFiles(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Take Named Files'\n\n"
    b"    label = StringVar(label='Label', required=False)\n"
    b"    data = FileVar(label='Data', required=False)\n"
    b"    commit = FileVar(label='Commit', required=False)\n"
    b"    schedule_at = FileVar(label='Schedule at', required=False)\n"
    b"    interval = FileVar(label='Interval', required=False)\n"
    b"    notifications = FileVar(label='Notifications', required=False)\n\n"
    b'    def run(self, data, commit):\n'
    b"        names = ('data', 'commit', 'schedule_at', 'interval', 'notifications')\n"
    b'        files = [data[name].read().decode() for name in names if data[name]]\n'
    b"        return ' '.join([data['label'], *files]).strip()\n"
)

# The same script under a different comment, so it stages to a different digest.
TAKES_A_NAME_AGAIN = b'# a second revision of the same script\n' + TAKES_A_NAME


class RunAPITestCase(RunViewTestMixin, PluginAPIViewTestCase, APITestCase):
    """The run action: what it enqueues, what it validates, and what it refuses."""

    model = NetBoxScript

    def setUp(self):
        super().setUp()
        # No queue worker runs under test, and the endpoint refuses a run nothing can pick up.
        self.enterContext(patch('netbox_scripts.api.views.any_workers_for_queue', return_value=True))

    def run_url(self, script=None):
        """Return the run route for one script, defaulting to the fixture's own."""
        viewname = f'{self._get_view_namespace()}:netboxscript-run'
        return reverse(viewname, kwargs={'pk': (script or self.script).pk})

    def post_run(self, body=None, script=None):
        """POST one run request, with the envelope body as given."""
        return self.client.post(self.run_url(script), body or {}, format='json', **self.header)

    def publish_elsewhere(self, source):
        """Serve one script from a second project, so the fixture's own script is undisturbed."""
        project = ScriptProject.objects.create(name='Other', key='other')
        ScriptFile.objects.create(project=project, source_path='now.py', enabled=True)
        revision, _ = service.stage_revision(project, {'now.py': source})
        revision = validate_revision(revision, job=Job.objects.create(name='validation', job_id=uuid.uuid4()))
        activate_revision(revision)
        return NetBoxScript.objects.get(project=project)

    def post_multipart(self, script, values=None, parameters=None, **files):
        """POST one run request as multipart, which can carry uploads, with no data part when values is None."""
        body = {} if values is None else {'data': json.dumps(values)}
        body.update(parameters or {})
        for name, upload in files.items():
            # A list sends both parts under one name, as a client repeating -F does.
            body[name] = [body[name], upload] if name in body else upload
        return self.client.post(self.run_url(script), body, format='multipart', **self.header)

    def queued_run(self, script, values=None, parameters=None, **files):
        """POST one multipart run and return its Job with the input a worker would unpickle."""
        queued = {}
        original = NetBoxScriptJob.enqueue_run

        def record(script, **kwargs):
            # Pickled while the request is open, the way the queue carries a run to its worker.
            queued.update(pickle.loads(pickle.dumps({'data': kwargs['data'], 'request': kwargs['request']})))
            return original(script, **kwargs)

        with patch.object(NetBoxScriptJob, 'enqueue_run', record):
            response = self.post_multipart(script, values, parameters, **files)
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        return Job.objects.get(pk=response.data['id']), queued

    def test_an_omitted_commit_falls_back_to_the_scripts_effective_default(self):
        # The fallback has to read the row, so an operator's override applies to a caller that
        # does not state an intent. The class declares commit_default True by omission.
        self.grant('view', 'run')
        NetBoxScript.objects.filter(pk=self.script.pk).update(commit_default_override=False)

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertIs(Job.objects.get(pk=response.data['id']).data['commit'], False)

    def test_a_run_is_enqueued_and_the_job_is_returned(self):
        self.grant('view', 'run')

        response = self.post_run({'data': {'label': 'made-over-rest'}, 'commit': True})

        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(Job.objects.get(pk=response.data['id']).object_id, self.script.pk)

    def test_the_response_is_the_job_rather_than_the_script(self):
        # A caller polls the Job identity rather than guessing which of the script's jobs it was.
        self.grant('view', 'run')

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertTrue(response.data['url'].endswith(f'/api/core/jobs/{response.data["id"]}/'))
        self.assertEqual(response.data['object_id'], self.script.pk)
        self.assertNotIn('class_name', response.data)

    def test_the_envelope_carries_the_variable_values_to_the_run(self):
        # Observed at the call, since the row keeps a summary rather than the values.
        self.grant('view', 'run')
        captured = {}
        original = NetBoxScriptJob.enqueue_run

        def record(script, **kwargs):
            captured.update(kwargs)
            return original(script, **kwargs)

        with patch.object(NetBoxScriptJob, 'enqueue_run', record):
            self.post_run({'data': {'label': 'made-over-rest'}, 'commit': False})

        self.assertEqual(captured['data'], {'label': 'made-over-rest'})
        self.assertIs(captured['commit'], False)

    def test_a_queued_run_records_its_input_summary(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)

        response = self.post_run({'data': {'label': 'made-over-rest'}})
        summary = Job.objects.get(pk=response.data['id']).data['input_summary']
        job_response = self.client.get(
            reverse('core-api:job-detail', kwargs={'pk': response.data['id']}), **self.header
        )

        self.assertEqual(summary['fields'], [{'name': 'label', 'label': 'Label', 'state': 'redacted'}])
        self.assertEqual(job_response.data['data']['input_summary'], summary)
        self.assertNotIn('made-over-rest', json.dumps(job_response.data['data']))

    def test_an_execution_parameter_never_reaches_the_script_as_a_variable(self):
        self.grant('view', 'run', 'schedule')
        captured = {}
        original = NetBoxScriptJob.enqueue_run

        def record(script, **kwargs):
            captured.update(kwargs)
            return original(script, **kwargs)

        with patch.object(NetBoxScriptJob, 'enqueue_run', record):
            self.post_run({'data': {'label': 'made-over-rest'}, 'interval': 60})

        self.assertEqual(set(captured['data']), {'label'})
        self.assertEqual(captured['interval'], 60)

    def test_a_flat_body_is_not_read_as_variable_values(self):
        # Values sent beside the execution parameters are not variables at all.
        self.grant('view', 'run')

        response = self.post_run({'label': 'made-over-rest', 'commit': True})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('label', response.data)

    def test_an_omitted_commit_takes_the_default_the_script_class_declares(self):
        self.grant('view', 'run')

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertIs(Job.objects.get(pk=response.data['id']).data['commit'], True)

    def test_an_invalid_variable_value_is_refused_by_the_class_form(self):
        # The class's own form validates the declared variables.
        self.grant('view', 'run')

        response = self.post_run({'data': {}})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('label', response.data)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_values_the_script_refuses_return_its_errors(self):
        self.grant('view', 'run')
        script = self.publish_elsewhere(CHECKS_A_RANGE)

        response = self.post_run({'data': {'first_vlan': 1, 'last_vlan': 0}}, script=script)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            {'last_vlan': ['The last VLAN must not precede the first.'], '__all__': ['VLAN 1 cannot start a range.']},
        )
        self.assertFalse(Job.objects.filter(object_id=script.pk).exists())

    def test_an_object_the_user_cannot_view_is_refused_like_a_missing_one(self):
        self.grant('view', 'run')
        self.publish_prefix_selection()

        refused = self.post_run({'data': {'prefix': self.hidden.pk}})
        missing = self.post_run({'data': {'prefix': 0}})

        self.assertHttpStatus(refused, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(refused.data, missing.data)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_selection_including_an_object_the_user_cannot_view_is_refused(self):
        self.grant('view', 'run')
        self.publish_prefix_selection()

        response = self.post_run({'data': {'prefixes': [self.viewable.pk, self.hidden.pk]}})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('prefixes', response.data)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_objects_the_user_can_view_reach_the_queued_run(self):
        self.grant('view', 'run')
        self.publish_prefix_selection()

        _job, queued = self.queued_run(self.script, {'prefix': self.viewable.pk, 'prefixes': [self.viewable.pk]})

        self.assertEqual(queued['data']['prefix'], self.viewable)
        self.assertEqual(list(queued['data']['prefixes']), [self.viewable])

    def test_a_file_variable_supplied_over_rest_reaches_the_run(self):
        # The built-in feature binds files on this path, so without it a migrating script loses an input.
        script = self.publish_elsewhere(TAKES_A_FILE)
        self.grant('view', 'run')

        job, queued = self.queued_run(script, {}, attachment=SimpleUploadedFile('notes.txt', b'hello'))
        NetBoxScriptJob.handle(job, **job.data, **queued)
        job.refresh_from_db()

        self.assertEqual(job.data['output'], 'hello')

    def test_an_upload_cannot_replace_a_validated_value_of_the_same_name(self):
        script = self.publish_elsewhere(TAKES_A_FLAG)
        self.grant('view', 'run')

        job, queued = self.queued_run(script, {}, apply=SimpleUploadedFile('apply.txt', b'yes'))
        NetBoxScriptJob.handle(job, **job.data, **queued)
        job.refresh_from_db()

        self.assertIn('apply', queued['request'].FILES)
        self.assertEqual(job.data['output'], 'False')

    def test_a_custom_file_field_reaches_the_run_as_it_cleaned(self):
        script = self.publish_elsewhere(CLEANS_A_FILE)
        self.grant('view', 'run')

        job, queued = self.queued_run(script, {}, rows=SimpleUploadedFile('rows.txt', b'leaf-01\nleaf-02\n'))
        NetBoxScriptJob.handle(job, **job.data, **queued)
        job.refresh_from_db()

        self.assertEqual(job.data['output'], "['leaf-01', 'leaf-02']")

    def test_an_upload_its_field_read_into_reaches_the_run_where_the_field_left_it(self):
        script = self.publish_elsewhere(SKIPS_A_HEADER)
        self.grant('view', 'run')

        job, queued = self.queued_run(script, {}, rows=SimpleUploadedFile('rows.csv', b'name\nedge-1\n'))
        NetBoxScriptJob.handle(job, **job.data, **queued)
        job.refresh_from_db()

        self.assertEqual(job.data['output'], 'edge-1\n')

    def test_an_optional_file_variable_is_bound_when_given_and_may_be_omitted(self):
        # Omitting it alone passes either way, so the supplied half is what gives this teeth.
        script = self.publish_elsewhere(TAKES_AN_OPTIONAL_FILE)
        self.grant('view', 'run')
        captured = {}
        original = NetBoxScriptJob.enqueue_run

        def record(script, **kwargs):
            attachment = kwargs['data']['attachment']
            captured['content'] = attachment.read() if attachment else None
            return original(script, **kwargs)

        with patch.object(NetBoxScriptJob, 'enqueue_run', record):
            given = self.post_multipart(script, {}, attachment=SimpleUploadedFile('notes.txt', b'given'))

        self.assertHttpStatus(given, status.HTTP_201_CREATED)
        self.assertEqual(captured['content'], b'given')
        self.assertHttpStatus(self.post_multipart(script, {}), status.HTTP_201_CREATED)

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=0)
    def test_a_disk_backed_upload_is_refused_before_any_job_exists(self):
        # Zero rather than a multi-megabyte body: this is about the file's representation.
        script = self.publish_elsewhere(TAKES_A_FILE)
        self.grant('view', 'run')
        before = Job.objects.count()

        response = self.post_multipart(script, {}, attachment=SimpleUploadedFile('notes.txt', b'hello'))

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('temporary file', str(response.data))
        self.assertEqual(Job.objects.count(), before)

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=0)
    def test_a_disk_backed_upload_the_form_never_declared_is_still_refused(self):
        # Travels only in the copied request, which a guard reading the declared values misses.
        script = self.publish_elsewhere(TAKES_AN_OPTIONAL_FILE)
        self.grant('view', 'run')
        before = Job.objects.count()

        response = self.post_multipart(script, {}, undeclared=SimpleUploadedFile('other.txt', b'hello'))

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('temporary file', str(response.data))
        self.assertEqual(Job.objects.count(), before)

    def test_a_recurring_run_carrying_an_upload_is_refused_before_any_job_exists(self):
        script = self.publish_elsewhere(TAKES_A_FILE)
        self.grant('view', 'run', 'schedule')
        before = Job.objects.count()

        response = self.post_multipart(
            script, {}, parameters={'interval': 60}, attachment=SimpleUploadedFile('notes.txt', b'hello')
        )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('not supported for recurring runs', str(response.data))
        self.assertEqual(Job.objects.count(), before)

    def test_a_recurring_run_carrying_an_undeclared_upload_is_still_refused(self):
        script = self.publish_elsewhere(TAKES_AN_OPTIONAL_FILE)
        self.grant('view', 'run', 'schedule')
        before = Job.objects.count()

        response = self.post_multipart(
            script, {}, parameters={'interval': 60}, undeclared=SimpleUploadedFile('other.txt', b'hello')
        )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('not supported for recurring runs', str(response.data))
        self.assertEqual(Job.objects.count(), before)

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=0)
    def test_a_recurring_run_carrying_a_disk_backed_upload_gets_the_recurring_refusal(self):
        # Recurring comes first, because that refusal stays true once the file is small enough for memory.
        script = self.publish_elsewhere(TAKES_A_FILE)
        self.grant('view', 'run', 'schedule')
        before = Job.objects.count()

        with patch.object(Job, 'enqueue') as core_enqueue:
            response = self.post_multipart(
                script, {}, parameters={'interval': 60}, attachment=SimpleUploadedFile('notes.txt', b'hello')
            )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('not supported for recurring runs', str(response.data))
        self.assertEqual(Job.objects.count(), before)
        core_enqueue.assert_not_called()

    def test_a_recurring_run_with_an_optional_file_left_empty_is_queued(self):
        script = self.publish_elsewhere(TAKES_AN_OPTIONAL_FILE)
        self.grant('view', 'run', 'schedule')

        response = self.post_multipart(script, {}, parameters={'interval': 60})

        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(Job.objects.get(pk=response.data['id']).interval, 60)

    def test_file_variables_named_like_run_parameters_reach_the_run(self):
        script = self.publish_elsewhere(NAMED_LIKE_PARAMETERS)
        self.grant('view', 'run')
        names = ('data', 'commit', 'schedule_at', 'interval', 'notifications')
        uploads = {name: SimpleUploadedFile(f'{name}.txt', name.encode()) for name in names}

        job, queued = self.queued_run(script, {'label': 'made-over-rest'}, **uploads)
        NetBoxScriptJob.handle(job, **job.data, **queued)
        job.refresh_from_db()

        self.assertEqual(job.data['output'], 'made-over-rest data commit schedule_at interval notifications')

    def test_a_file_named_data_can_be_the_only_part(self):
        script = self.publish_elsewhere(NAMED_LIKE_PARAMETERS)
        self.grant('view', 'run')

        job, queued = self.queued_run(script, data=SimpleUploadedFile('data.txt', b'data'))
        NetBoxScriptJob.handle(job, **job.data, **queued)
        job.refresh_from_db()

        self.assertEqual(job.data['output'], 'data')

    def test_a_multipart_run_without_a_commit_part_takes_the_scripts_effective_default(self):
        script = self.publish_elsewhere(NAMED_LIKE_PARAMETERS)
        self.grant('view', 'run')

        for override, expected in ((None, True), (False, False)):
            NetBoxScript.objects.filter(pk=script.pk).update(commit_default_override=override)
            for uploads in ({}, {'commit': SimpleUploadedFile('commit.txt', b'commit')}):
                with self.subTest(override=override, commit_upload=bool(uploads)):
                    response = self.post_multipart(script, {}, **uploads)

                    self.assertHttpStatus(response, status.HTTP_201_CREATED)
                    self.assertIs(Job.objects.get(pk=response.data['id']).data['commit'], expected)

    def test_a_commit_part_beside_a_same_named_upload_sets_the_runs_commit(self):
        # Both values, so neither an omitted part nor the Script's default could pass for the text part.
        script = self.publish_elsewhere(NAMED_LIKE_PARAMETERS)
        self.grant('view', 'run')

        for override in (None, False):
            NetBoxScript.objects.filter(pk=script.pk).update(commit_default_override=override)
            for text, expected in (('true', True), ('false', False)):
                with self.subTest(override=override, commit=text):
                    upload = SimpleUploadedFile('commit.txt', b'commit')
                    response = self.post_multipart(script, {}, parameters={'commit': text}, commit=upload)

                    self.assertHttpStatus(response, status.HTTP_201_CREATED)
                    self.assertIs(Job.objects.get(pk=response.data['id']).data['commit'], expected)

    def test_an_invalid_commit_part_beside_a_same_named_upload_is_refused(self):
        script = self.publish_elsewhere(NAMED_LIKE_PARAMETERS)
        self.grant('view', 'run')

        response = self.post_multipart(
            script, {}, parameters={'commit': 'maybe'}, commit=SimpleUploadedFile('commit.txt', b'commit')
        )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('commit', response.data)
        self.assertFalse(Job.objects.filter(object_id=script.pk).exists())

    def test_a_schedule_at_part_beside_a_same_named_upload_schedules_the_run(self):
        script = self.publish_elsewhere(NAMED_LIKE_PARAMETERS)
        self.grant('view', 'run')
        when = local_now() + timedelta(hours=1)
        parameters = {'schedule_at': when.isoformat()}

        refused = self.post_multipart(
            script, {}, parameters=parameters, schedule_at=SimpleUploadedFile('schedule_at.txt', b'schedule_at')
        )
        self.grant('schedule')
        job, queued = self.queued_run(
            script, {}, parameters=parameters, schedule_at=SimpleUploadedFile('schedule_at.txt', b'schedule_at')
        )

        self.assertHttpStatus(refused, status.HTTP_403_FORBIDDEN)
        self.assertEqual(job.status, JobStatusChoices.STATUS_SCHEDULED)
        self.assertEqual(job.scheduled, when)
        self.assertEqual(queued['data']['schedule_at'].read(), b'schedule_at')

    def test_a_notifications_upload_named_like_a_policy_never_sets_the_policy(self):
        # DRF's choice field reads an upload through str(), which is its filename.
        script = self.publish_elsewhere(NAMED_LIKE_PARAMETERS)
        self.grant('view', 'run')
        on_failure = JobNotificationChoices.NOTIFICATION_ON_FAILURE

        omitted = self.post_multipart(script, {}, notifications=SimpleUploadedFile('never', b'notifications'))
        given = self.post_multipart(
            script,
            {},
            parameters={'notifications': on_failure},
            notifications=SimpleUploadedFile('never', b'notifications'),
        )

        self.assertHttpStatus(omitted, status.HTTP_201_CREATED)
        self.assertHttpStatus(given, status.HTTP_201_CREATED)
        self.assertEqual(Job.objects.get(pk=omitted.data['id']).notifications, script.notifications_default)
        self.assertEqual(Job.objects.get(pk=given.data['id']).notifications, on_failure)

    def test_a_data_upload_without_a_file_variable_is_not_read_as_the_values(self):
        # An undeclared upload, so the run is validated with no values and its required label is missing.
        self.grant('view', 'run')

        response = self.post_multipart(self.script, data=SimpleUploadedFile('values.json', b'{"label": "x"}'))

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('label', response.data)

    def test_an_interval_part_beside_a_same_named_upload_reaches_the_recurring_refusal(self):
        script = self.publish_elsewhere(NAMED_LIKE_PARAMETERS)
        self.grant('view', 'run', 'schedule')
        before = Job.objects.count()

        response = self.post_multipart(
            script, {}, parameters={'interval': 60}, interval=SimpleUploadedFile('interval.txt', b'interval')
        )

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('not supported for recurring runs', str(response.data))
        self.assertEqual(Job.objects.count(), before)

    def test_the_list_route_still_refuses_post(self):
        # Routing a detail action must not reopen creation on a derived model.
        self.grant('view', 'run', 'add')

        response = self.client.post(self._get_list_url(), {}, format='json', **self.header)

        self.assertHttpStatus(response, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_a_disabled_script_is_refused_rather_than_queued(self):
        self.grant('view', 'run')
        self.script.enabled = False
        self.script.save()

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('It is disabled.', str(response.data))
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_the_refusal_names_a_project_serving_no_revision_rather_than_guessing(self):
        # This response used to read "It is disabled or retired, or its Project is", which is
        # false here. Reached by deleting the active revision, which SET_NULLs the pointer.
        self.grant('view', 'run')
        ScriptProject.objects.filter(pk=self.script.project_id).update(active_revision=None)

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Its Project is serving no revision.', str(response.data))
        self.assertNotIn('disabled or retired', str(response.data))

    def test_change_permission_alone_cannot_run(self):
        # Running a script and editing its administrative fields are different privileges.
        self.grant('view', 'change')

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_the_add_permission_is_not_what_this_route_asks_for(self):
        # Token permissions resolve a POST to add, and the base viewset narrows a POST's queryset
        # by add. Rows are derived, so either default would refuse every caller.
        self.grant('view', 'add')

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)

    def test_an_object_constraint_narrows_what_can_be_run(self):
        # Granted on the model, constrained to another project, so the override must still bite.
        permission = ObjectPermission(name='run elsewhere', actions=['run'], constraints={'project__key': 'other'})
        permission.save()
        permission.users.add(self.user)
        permission.object_types.add(ObjectType.objects.get_for_model(NetBoxScript))

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertHttpStatus(response, status.HTTP_404_NOT_FOUND)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_one_shot_run_pins_the_revision_it_was_requested_against(self):
        self.grant('view', 'run')

        response = self.post_run({'data': {'label': 'made-over-rest'}})
        activate_revision(self.publish(source=TAKES_A_NAME_AGAIN))

        job = Job.objects.get(pk=response.data['id'])
        self.assertEqual(job.data['revision_digest'], self.revision.digest)

    def test_a_scheduled_run_is_accepted_and_the_job_is_scheduled(self):
        self.grant('view', 'run', 'schedule')
        when = local_now() + timedelta(hours=1)

        response = self.post_run({'data': {'label': 'made-over-rest'}, 'schedule_at': when.isoformat()})

        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        job = Job.objects.get(pk=response.data['id'])
        self.assertEqual(job.status, JobStatusChoices.STATUS_SCHEDULED)
        self.assertEqual(job.scheduled, when)

    def test_a_recurring_run_records_its_interval_and_pins_nothing(self):
        # A pinned recurrence would execute one frozen revision forever.
        self.grant('view', 'run', 'schedule')

        response = self.post_run(
            {
                'data': {'label': 'made-over-rest'},
                'schedule_at': (local_now() + timedelta(minutes=5)).isoformat(),
                'interval': 60,
            }
        )

        job = Job.objects.get(pk=response.data['id'])
        self.assertEqual(job.interval, 60)
        self.assertIsNone(job.data['revision_id'])

    def test_a_past_schedule_is_refused(self):
        self.grant('view', 'run', 'schedule')
        when = local_now() - timedelta(hours=1)

        response = self.post_run({'data': {'label': 'made-over-rest'}, 'schedule_at': when.isoformat()})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('schedule_at', response.data)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_an_interval_with_no_start_schedules_from_now(self):
        # A recurrence alone means "from now", the only reading that does not discard it.
        self.grant('view', 'run', 'schedule')

        response = self.post_run({'data': {'label': 'made-over-rest'}, 'interval': 60})

        job = Job.objects.get(pk=response.data['id'])
        self.assertEqual(job.interval, 60)
        self.assertIsNotNone(job.scheduled)

    def test_scheduling_is_refused_when_the_script_class_forbids_it(self):
        # The run form omits the fields, which is presentation. REST has to refuse the value.
        self.grant('view', 'run', 'schedule')
        script = self.publish_elsewhere(UNSCHEDULABLE)

        response = self.post_run({'data': {}, 'interval': 60}, script=script)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('interval', response.data)
        self.assertFalse(Job.objects.filter(object_id=script.pk).exists())

    def test_an_unschedulable_script_still_runs_immediately(self):
        self.grant('view', 'run')
        script = self.publish_elsewhere(UNSCHEDULABLE)

        response = self.post_run({'data': {}}, script=script)

        self.assertHttpStatus(response, status.HTTP_201_CREATED)

    def test_a_scheduled_run_is_refused_without_the_schedule_permission(self):
        # The run form withholds the fields, which is presentation. Here the value is refused.
        self.grant('view', 'run')
        when = local_now() + timedelta(hours=1)

        response = self.post_run({'data': {'label': 'made-over-rest'}, 'schedule_at': when.isoformat()})

        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_schedule_is_refused_when_the_grant_excludes_this_script(self):
        # has_perm returns True on a bare codename, so the object is what applies the constraint.
        self.grant('view', 'run')
        self.grant('schedule', constraints={'project__key': 'somewhere-else'})

        response = self.post_run(
            {'data': {'label': 'never-runs'}, 'schedule_at': (local_now() + timedelta(hours=1)).isoformat()}
        )

        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_recurring_run_is_refused_without_the_schedule_permission(self):
        self.grant('view', 'run')

        response = self.post_run({'data': {'label': 'made-over-rest'}, 'interval': 60})

        self.assertHttpStatus(response, status.HTTP_403_FORBIDDEN)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_run_without_schedule_still_runs_immediately(self):
        # The separation only works if withholding the schedule leaves running intact.
        self.grant('view', 'run')

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertHttpStatus(response, status.HTTP_201_CREATED)

    def test_no_running_worker_is_refused_with_service_unavailable(self):
        # A run nothing can pick up would sit in the queue with no signal.
        self.grant('view', 'run')

        with patch('netbox_scripts.api.views.any_workers_for_queue', return_value=False):
            response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertHttpStatus(response, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_malformed_recorded_timeout_refuses_the_run_before_any_job(self):
        self.grant('view', 'run')
        NetBoxScript.objects.filter(pk=self.script.pk).update(
            metadata={**self.script.metadata, 'job_timeout': 'not-a-duration'}
        )

        response = self.post_run({'data': {'label': 'made-over-rest'}})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('execution settings', str(response.data['detail']))
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_requested_run_executes_and_records_what_it_did(self):
        self.grant('view', 'run')

        response = self.post_run({'data': {'label': 'made-over-rest'}})
        job = Job.objects.get(pk=response.data['id'])
        # The queue is not running under test, so the worker's side is driven directly.
        NetBoxScriptJob.handle(job, **job.data, data={'label': 'made-over-rest'}, request=None)
        job.refresh_from_db()

        self.assertEqual(job.data['output'], 'made-over-rest')
        self.assertIn('Created made-over-rest', [entry['message'] for entry in job.data['log']])

    def test_a_load_failure_outside_the_narrow_set_is_reported_rather_than_raised(self):
        # ScriptFileImportError is not rooted in StorageError, so the narrow tuple missed it.
        self.grant('view', 'run')

        with patch(
            'netbox_scripts.api.views.script_class_context',
            side_effect=ScriptFileImportError('deploy imports a module that is not there', {}),
        ):
            response = self.post_run({'data': {'label': 'never-runs'}})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertIn('could not be loaded', str(response.data))
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_cache_failure_answers_a_fixed_message_and_logs_its_cause(self):
        self.grant('view', 'run')
        key = str(self.project.storage_key)
        leaky = LocalCacheError(f'/var/cache/{key}/{self.revision.digest}/deploy.py could not be read')

        with (
            patch('netbox_scripts.execution.context.resolve_script_class', side_effect=leaky),
            self.assertLogs('netbox.plugins.netbox_scripts.api', 'ERROR') as logged,
        ):
            response = self.post_run({'data': {'label': 'never-runs'}})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, {'detail': 'The Script could not be loaded from its source.'})
        self.assertIs(logged.records[0].exc_info[1].__cause__, leaky)

    def test_a_custom_field_failure_is_logged_and_queues_nothing(self):
        script = self.publish_elsewhere(CHECKS_A_PATH)
        self.grant('view', 'run')

        with self.assertLogs('netbox.plugins.netbox_scripts.api', 'ERROR') as logged:
            response = self.post_run({'data': {'path': '/does/not/exist'}}, script=script)

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            {
                'detail': (
                    "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                    'server logs for details.'
                )
            },
        )
        self.assertEqual(logged.records[0].exc_info[1].filename, '/does/not/exist')
        self.assertFalse(script.jobs.exists())

    def test_a_constructor_failure_is_logged_and_queues_nothing(self):
        self.grant('view', 'run')
        error = FileNotFoundError(2, 'No such file or directory', 'settings.yaml')

        with (
            patch.object(BaseScript, '__init__', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.api', 'ERROR') as logged,
        ):
            response = self.post_run({'data': {'label': 'never-runs'}})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            {
                'detail': (
                    "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                    'server logs for details.'
                )
            },
        )
        self.assertIs(logged.records[0].exc_info[1], error)
        self.assertFalse(self.script.jobs.exists())

    def test_a_validation_message_that_cannot_be_formatted_returns_a_safe_error(self):
        self.grant('view', 'run')
        error = ValidationError('Host %(host)s does not resolve.', params={'name': 'edge-1'})
        with (
            patch.object(BaseScript, 'validate_inputs', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.api', 'ERROR') as logged,
        ):
            response = self.post_run({'data': {'label': 'example'}})

        self.assertHttpStatus(response, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            {
                'detail': (
                    "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                    'server logs for details.'
                )
            },
        )
        self.assertIsInstance(logged.records[0].exc_info[1], KeyError)
        self.assertFalse(self.script.jobs.exists())

    def test_the_worker_check_and_enqueue_use_the_scripts_queue(self):
        self.grant('view', 'run')
        with (
            patch('netbox_scripts.api.views.get_queue_for_model', return_value='low'),
            patch('netbox_scripts.api.views.any_workers_for_queue', side_effect=lambda queue: queue == 'low'),
            patch.object(NetBoxScriptJob, 'enqueue_run', wraps=NetBoxScriptJob.enqueue_run) as enqueue,
        ):
            response = self.post_run({'data': {'label': 'custom-queue'}})
        self.assertHttpStatus(response, status.HTTP_201_CREATED)
        self.assertEqual(enqueue.call_args.kwargs['queue_name'], 'low')
