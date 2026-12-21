import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import QueryDict
from django.test import override_settings
from django.urls import reverse
from django.utils.html import escape

from core.choices import JobStatusChoices
from core.models import Job, ObjectType
from extras.models import Tag
from ipam.models import Prefix
from netbox_scripts.jobs import NetBoxScriptJob
from netbox_scripts.models import NetBoxScript, ScriptFile, ScriptProject, ScriptProjectRevision
from netbox_scripts.projects.activation import activate_revision, deactivate_revision
from netbox_scripts.projects.validation import validate_revision
from netbox_scripts.runtime.exceptions import LocalCacheError, ScriptFileImportError
from netbox_scripts.scripts import BaseScript
from netbox_scripts.scripts.logging import LogLevelChoices
from netbox_scripts.storage import config, service
from netbox_scripts.tests.plugin_testing import (
    IN_MEMORY_STORAGES,
    DisabledButtonTestMixin,
    ObjectPermissionTestMixin,
    discard_tree,
    purge_namespace,
    recorded_inputs,
)
from netbox_scripts.tests.projects.test_validation import IO_REASON, STORAGE_REASON
from utilities.datetime import local_now
from utilities.testing import TestCase

TAKES_A_FILE = (
    b'from netbox_scripts.scripts import FileVar, Script\n\n\n'
    b'class ReadFile(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Read One File'\n\n"
    b"    attachment = FileVar(label='Attachment')\n\n"
    b'    def run(self, data, commit):\n'
    b"        return data['attachment'].read().decode()\n"
)

TAKES_A_NAME = (
    b'from netbox_scripts.scripts import Script, StringVar\n'
    b'from extras.models import Tag\n\n\n'
    b'class MakeTag(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Make One Tag'\n\n"
    b"    label = StringVar(label='Label')\n\n"
    b'    def run(self, data, commit):\n'
    b"        Tag.objects.create(name=data['label'], slug='made-by-run')\n"
    b"        self.log_success('Created ' + data['label'])\n"
    b"        return data['label']\n"
)

TAKES_MULTIPLE_VALUES = (
    b'from netbox_scripts.scripts import MultiChoiceVar, MultiObjectVar, Script, StringVar\n'
    b'from extras.models import Tag\n\n\n'
    b'class PickValues(Script):\n'
    b'    tags = MultiObjectVar(model=Tag, required=False)\n'
    b"    protocols = MultiChoiceVar(choices=(('ssh', 'SSH'), ('telnet', 'Telnet')), default=['ssh'])\n"
    b"    label = StringVar(default='Default label')\n\n"
    b'    def run(self, data, commit):\n'
    b'        pass\n'
)

# A custom field whose cleaning raises an OSError, as one opening a missing file would.
CHECKS_A_PATH = (
    b'from django import forms\n\n'
    b'from netbox_scripts.scripts import Script, ScriptVariable\n\n\n'
    b'class ExistingFileField(forms.CharField):\n'
    b'    def clean(self, value):\n'
    b"        raise FileNotFoundError(2, 'No such file or directory', super().clean(value))\n\n\n"
    b'class ExistingFileVar(ScriptVariable):\n'
    b'    form_field = ExistingFileField\n\n\n'
    b'class CheckFile(Script):\n'
    b"    path = ExistingFileVar(label='Path')\n\n"
    b'    def run(self, data, commit):\n'
    b"        self.log_success(data['path'])\n"
)

FAILS_TO_COMPUTE_A_DEFAULT = (
    b'from netbox_scripts.scripts import Script, StringVar\n\n\n'
    b'def current_site():\n'
    b"    raise ConnectionError('Inventory unreachable.')\n\n\n"
    b'class ReportSite(Script):\n'
    b"    site = StringVar(label='Site', default=current_site)\n\n"
    b'    def run(self, data, commit):\n'
    b"        return data['site']\n"
)

SELECTS_A_PREFIX = (
    b'from ipam.models import Prefix\n\n'
    b'from netbox_scripts.scripts import ObjectVar, Script\n\n\n'
    b'class InspectPrefix(Script):\n'
    b'    prefix = ObjectVar(model=Prefix, selector=True, quick_add=True)\n\n'
    b'    def run(self, data, commit):\n'
    b"        self.log_info(str(data['prefix']), obj=data['prefix'])\n"
)

SELECTS_PREFIXES = (
    b'from ipam.models import Prefix\n\n'
    b'from netbox_scripts.scripts import MultiObjectVar, ObjectVar, Script\n\n\n'
    b'class InspectPrefixes(Script):\n'
    b'    prefix = ObjectVar(model=Prefix, required=False)\n'
    b'    prefixes = MultiObjectVar(model=Prefix, required=False)\n\n'
    b'    def run(self, data, commit):\n'
    b'        pass\n'
)

# Refuses an inverted range on its last value, and a range starting at VLAN 1 as a whole, in one raise.
CHECKS_A_RANGE = (
    b'from django.core.exceptions import NON_FIELD_ERRORS\n\n'
    b'from netbox_scripts import IntegerVar, Script, ValidationError\n\n\n'
    b'class CheckRange(Script):\n'
    b"    first_vlan = IntegerVar(label='First VLAN')\n"
    b"    last_vlan = IntegerVar(label='Last VLAN')\n\n"
    b'    def validate_inputs(self, data):\n'
    b'        errors = {}\n'
    b"        if data['last_vlan'] < data['first_vlan']:\n"
    b"            errors['last_vlan'] = 'The last VLAN must not precede the first.'\n"
    b"        if data['first_vlan'] == 1:\n"
    b"            errors[NON_FIELD_ERRORS] = 'VLAN 1 cannot start a range.'\n"
    b'        if errors:\n'
    b'            raise ValidationError(errors)\n\n'
    b'    def run(self, data, commit):\n'
    b"        return str(data['last_vlan'] - data['first_vlan'])\n"
)

# Lays out one of its two variables, so its refusal of the other has no input to appear beside.
CHECKS_AN_UNLISTED_VALUE = (
    b'from netbox_scripts import Script, StringVar, ValidationError\n\n\n'
    b'class CheckToken(Script):\n'
    b'    class Meta:\n'
    b"        fieldsets = (('Request', ('label',)),)\n\n"
    b"    label = StringVar(label='Label')\n"
    b"    token = StringVar(label='Token', required=False)\n\n"
    b'    def validate_inputs(self, data):\n'
    b"        raise ValidationError({'token': 'Request a token first.'})\n\n"
    b'    def run(self, data, commit):\n'
    b'        pass\n'
)

# Written for the built-in API, so its imports reach the plugin through the compatibility layer.
REFUSES_THROUGH_LEGACY_IMPORTS = (
    b'from django.core.exceptions import ValidationError\n\n'
    b'from extras.scripts import Script, StringVar\n\n\n'
    b'class LegacyCheck(Script):\n'
    b"    label = StringVar(label='Label')\n\n"
    b'    def validate_inputs(self, data):\n'
    b"        raise ValidationError({'label': 'Choose another label.'})\n\n"
    b'    def run(self, data, commit):\n'
    b'        pass\n'
)

# Names a variable after the form's non_field_errors(), which NetBox's templates then read instead.
SHADOWS_THE_GENERAL_ERRORS = (
    b'from netbox_scripts import Script, StringVar, ValidationError\n\n\n'
    b'class CheckNotes(Script):\n'
    b"    non_field_errors = StringVar(label='Notes', required=False)\n\n"
    b'    def validate_inputs(self, data):\n'
    b"        raise ValidationError('The selected combination is not supported.')\n\n"
    b'    def run(self, data, commit):\n'
    b'        pass\n'
)


class RunViewTestMixin(ObjectPermissionTestMixin):
    def grant(self, *actions, model=NetBoxScript, constraints=None):
        return super().grant(model, *actions, constraints=constraints)

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(STORAGES=IN_MEMORY_STORAGES))
        self.cache_root = Path(tempfile.mkdtemp())
        self.enterContext(
            override_settings(PLUGINS_CONFIG={'netbox_scripts': {'runtime_cache_root': str(self.cache_root)}})
        )
        self.addCleanup(discard_tree, self.cache_root)
        self.addCleanup(purge_namespace)
        self.project = ScriptProject.objects.create(name='Runnable', key='runnable')
        self.revision = self.publish()
        self.script = NetBoxScript.objects.get(project=self.project)

    def publish(self, source=TAKES_A_NAME):
        """Stage, validate and activate one tree, so the project is serving a runnable script."""
        ScriptFile.objects.get_or_create(project=self.project, source_path='deploy.py', defaults={'enabled': True})
        revision, _ = service.stage_revision(self.project, {'deploy.py': source})
        revision = validate_revision(revision, job=Job.objects.create(name='validation', job_id=uuid.uuid4()))
        activate_revision(revision)
        self.project.refresh_from_db()
        return revision

    def publish_prefix_selection(self):
        """Publish a Script and grant view access to one of two prefixes."""
        self.publish(SELECTS_PREFIXES)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='InspectPrefixes')
        self.viewable = Prefix.objects.create(prefix='192.0.2.0/24')
        self.hidden = Prefix.objects.create(prefix='198.51.100.0/24')
        self.grant('view', model=Prefix, constraints={'pk': self.viewable.pk})

    def url(self, name='run', **kwargs):
        return reverse(f'plugins:netbox_scripts:netboxscript_{name}', kwargs={'pk': self.script.pk, **kwargs})


class RunViewTestCase(RunViewTestMixin, TestCase):
    def empty_the_cache(self):
        """Point the runtime cache at an empty directory for the rest of the test."""
        cache_root = Path(tempfile.mkdtemp())
        self.addCleanup(discard_tree, cache_root)
        self.enterContext(override_settings(PLUGINS_CONFIG={'netbox_scripts': {'runtime_cache_root': str(cache_root)}}))

    def test_the_run_page_renders_the_form_the_source_declares(self):
        self.grant('view', 'run')

        response = self.client.get(self.url())

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('name="label"', content)
        self.assertIn('name="_commit"', content)

    def test_query_parameters_prefill_single_and_multiple_values(self):
        self.publish(TAKES_MULTIPLE_VALUES)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='PickValues')
        self.grant('view', 'run')
        self.grant('view', model=Tag)
        tags = [Tag.objects.create(name=f'Tag {number}', slug=f'tag-{number}') for number in (1, 2)]

        for selected_tags, protocols in ((tags[1:], ['telnet']), (tags, ['ssh', 'telnet'])):
            with self.subTest(count=len(selected_tags)):
                response = self.client.get(
                    self.url(),
                    {'tags': [tag.pk for tag in selected_tags], 'protocols': protocols, 'label': 'From the URL'},
                )

                self.assertHttpStatus(response, 200)
                form = response.context['form']
                self.assertFalse(form.is_bound)
                for name, expected in (('tags', [str(tag.pk) for tag in selected_tags]), ('protocols', protocols)):
                    with self.subTest(field=name):
                        selected = [str(option.data['value']) for option in form[name] if option.data['selected']]
                        self.assertEqual(selected, expected)
                self.assertEqual(form['label'].value(), 'From the URL')

    def test_omitted_query_parameters_preserve_variable_defaults(self):
        self.publish(TAKES_MULTIPLE_VALUES)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='PickValues')
        self.grant('view', 'run')

        response = self.client.get(self.url())

        self.assertHttpStatus(response, 200)
        form = response.context['form']
        self.assertFalse(form.is_bound)
        self.assertEqual(form['protocols'].value(), ['ssh'])
        self.assertEqual(form['label'].value(), 'Default label')

    def test_no_template_syntax_reaches_the_browser(self):
        # A {# #} comment is single-line only in Django, so a two-line one renders as text.
        self.grant('view', 'run')

        content = self.client.get(self.url()).content.decode()

        for token in ('{#', '#}', '{%', '%}'):
            self.assertNotIn(token, content, f'raw template syntax {token} leaked into the run page')

    def test_the_run_page_carries_the_standard_tab_strip(self):
        # Every NetBox page has one, and it is the only way back to the object from here.
        self.grant('view', 'run')

        content = self.client.get(self.url()).content.decode()

        self.assertIn('nav nav-tabs', content)
        self.assertIn(f'href="{self.script.get_absolute_url()}"', content)
        self.assertIn(f'href="{self.url()}" class="nav-link active"', content)

    def test_the_run_tab_appears_on_the_other_views(self):
        # Registered as a ViewTab, so every view of the script offers it, not just this page.
        self.grant('view', 'run')

        for page in ('', 'changelog/', 'jobs/'):
            with self.subTest(page=page or 'detail'):
                content = self.client.get(f'{self.script.get_absolute_url()}{page}').content.decode()
                self.assertIn(f'href="{self.url()}"', content)

    def test_the_run_tab_is_hidden_without_the_run_permission(self):
        self.grant('view', 'change')

        content = self.client.get(self.script.get_absolute_url()).content.decode()

        self.assertNotIn(f'href="{self.url()}"', content)

    def test_the_run_page_names_the_script_it_will_run(self):
        # The dotted name is the identity an author works with.
        self.grant('view', 'run')

        content = self.client.get(self.url()).content.decode()

        identifier = ' '.join(content[content.find('<code class="d-block text-muted') :][:300].split())
        self.assertIn('deploy.MakeTag', identifier)
        self.assertNotIn('netbox_scripts.netboxscript', identifier)

    def test_the_selector_and_quick_add_buttons_have_a_modal_to_open(self):
        # The widget renders buttons that target the modal, never the modal itself.
        self.publish(SELECTS_A_PREFIX)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='InspectPrefix')
        self.grant('view', 'run')

        content = self.client.get(self.url()).content.decode()

        self.assertIn('aria-label="Open selector"', content)
        self.assertIn('aria-label="Quick add"', content)
        self.assertEqual(content.count('id="htmx-modal"'), 1)
        self.assertEqual(content.count('id="htmx-modal-content"'), 1)

    def test_a_prefilled_object_the_user_cannot_view_is_not_displayed(self):
        self.grant('view', 'run')
        self.publish_prefix_selection()

        for prefilled, query, name, visible in (
            ('viewable', {'prefix': self.viewable.pk}, 'prefix', [self.viewable]),
            ('hidden', {'prefix': self.hidden.pk}, 'prefix', []),
            ('both', {'prefixes': [self.viewable.pk, self.hidden.pk]}, 'prefixes', [self.viewable]),
        ):
            with self.subTest(prefilled=prefilled):
                response = self.client.get(self.url(), query)

                self.assertHttpStatus(response, 200)
                form = response.context['form']
                selected = [str(option.data['value']) for option in form[name] if option.data['selected']]
                self.assertEqual(selected, [str(prefix.pk) for prefix in visible])
                content = response.content.decode()
                for prefix in visible:
                    self.assertIn(str(prefix), content)
                self.assertNotIn(str(self.hidden), content)

    def test_an_object_the_user_cannot_view_is_refused(self):
        self.grant('view', 'run')
        self.publish_prefix_selection()

        response = self.client.post(self.url(), {'prefix': self.hidden.pk, '_commit': 'on'})

        self.assertHttpStatus(response, 200)
        self.assertEqual(response.context['form'].errors.as_data()['prefix'][0].code, 'invalid_choice')
        self.assertNotIn(str(self.hidden), response.content.decode())
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_an_object_the_user_can_view_reaches_the_queued_run(self):
        self.grant('view', 'run')
        self.publish_prefix_selection()
        captured = {}
        original = NetBoxScriptJob.enqueue_run

        def record(script, **kwargs):
            captured.update(kwargs)
            return original(script, **kwargs)

        with patch.object(NetBoxScriptJob, 'enqueue_run', record):
            response = self.client.post(self.url(), {'prefix': self.viewable.pk, '_commit': 'on'})

        self.assertHttpStatus(response, 302)
        self.assertEqual(captured['data']['prefix'], self.viewable)

    def test_a_selection_including_an_object_the_user_cannot_view_is_refused(self):
        self.grant('view', 'run')
        self.publish_prefix_selection()

        response = self.client.post(self.url(), {'prefixes': [self.viewable.pk, self.hidden.pk], '_commit': 'on'})

        self.assertHttpStatus(response, 200)
        self.assertEqual(response.context['form'].errors.as_data()['prefixes'][0].code, 'invalid_choice')
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_the_run_page_is_refused_without_the_run_action(self):
        # View alone is not enough, running is its own permission.
        self.grant('view', 'change')

        self.assertHttpStatus(self.client.get(self.url()), 403)

    def test_a_run_is_refused_without_the_run_action(self):
        self.grant('view', 'change')

        self.assertHttpStatus(self.client.post(self.url(), {'label': 'Anything', '_commit': 'on'}), 403)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_the_run_page_explains_itself_when_the_script_cannot_run(self):
        self.grant('view', 'run')
        deactivate_revision(self.revision)

        response = self.client.get(self.url())

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('cannot be run', content)
        # Deactivation retires the script, so retirement is the first condition that holds.
        self.assertIn('It is retired', content)
        self.assertNotIn('name="label"', content)

    def test_the_run_page_names_a_project_serving_no_revision_rather_than_guessing(self):
        self.grant('view', 'run')
        ScriptProject.objects.filter(pk=self.script.project_id).update(active_revision=None)

        content = self.client.get(self.url()).content.decode()

        self.assertIn('Its Project is serving no revision.', content)
        self.assertNotIn('disabled or retired', content)

    def test_a_load_failure_outside_the_narrow_set_re_renders_with_the_reason(self):
        # ScriptFileImportError is not rooted in StorageError, so the narrow tuple missed it.
        self.grant('view', 'run')

        with patch(
            'netbox_scripts.views.scripts.script_class_context',
            side_effect=ScriptFileImportError('deploy imports a module that is not there', {}),
        ):
            response = self.client.get(self.url())

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('could not be loaded', content)
        self.assertIn('deploy imports a module that is not there', content)
        self.assertNotIn('name="label"', content)

    def test_a_cache_failure_leaks_no_storage_identity_into_the_page(self):
        self.grant('view', 'run')
        key = str(self.project.storage_key)
        cases = (
            (LocalCacheError(f'/var/cache/{key}/{self.revision.digest}/deploy.py could not be read'), STORAGE_REASON),
            (PermissionError(13, 'Permission denied', f'/var/cache/{key}'), IO_REASON),
        )

        for error, reason in cases:
            with self.subTest(error=type(error).__name__):
                with (
                    patch('netbox_scripts.execution.context.resolve_script_class', side_effect=error),
                    self.assertLogs('netbox.plugins.netbox_scripts.views', 'ERROR') as logged,
                ):
                    response = self.client.get(self.url())

                    self.assertHttpStatus(response, 200)
                    self.assertEqual(
                        response.context['reason'], f'The Script could not be loaded from its source: {reason}'
                    )
                    content = response.content.decode()
                    for private in (key, self.revision.digest, '/var/cache'):
                        self.assertNotIn(private, content)
                self.assertIs(logged.records[0].exc_info[1].__cause__, error)

    def test_a_storage_backend_failure_shows_a_fixed_reason_and_logs_its_cause(self):
        self.grant('view', 'run')
        self.empty_the_cache()
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/netbox-scripts/deploy.py')

        for method, data in (('get', None), ('post', {'label': 'Never made', '_commit': 'on'})):
            with self.subTest(method=method):
                with (
                    patch.object(config.get_storage(), 'open', side_effect=error),
                    self.assertLogs('netbox.plugins.netbox_scripts.views', 'ERROR') as logged,
                ):
                    response = getattr(self.client, method)(self.url(), data)

                    self.assertHttpStatus(response, 200)
                    self.assertEqual(
                        response.context['reason'], f'The Script could not be loaded from its source: {STORAGE_REASON}'
                    )
                    content = response.content.decode()
                    for private in ('/srv/netbox/private', 'Permission denied', str(self.project.storage_key)):
                        self.assertNotIn(private, content)
                    self.assertNotIn('name="label"', content)
                self.assertIs(logged.records[0].exc_info[1].__cause__.__cause__, error)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_missing_stored_file_keeps_its_own_message(self):
        self.grant('view', 'run')
        self.empty_the_cache()

        with (
            patch.object(config.get_storage(), 'open', side_effect=FileNotFoundError),
            self.assertNoLogs('netbox.plugins.netbox_scripts.views', 'ERROR'),
        ):
            response = self.client.get(self.url())

        self.assertHttpStatus(response, 200)
        self.assertEqual(
            response.context['reason'],
            'The Script could not be loaded from its source: The stored file "deploy.py" is missing.',
        )

    def test_an_invalid_module_path_keeps_its_own_message(self):
        self.grant('view', 'run')
        # Validation never publishes from an unimportable path, so the test changes the stored snapshot to name one.
        records = [{**record, 'script_file_path': 'invalid-name.py'} for record in self.revision.discovered_scripts]
        ScriptProjectRevision.objects.filter(pk=self.revision.pk).update(discovered_scripts=records)
        reason = '"invalid-name" is not a valid Python identifier, so this path cannot be imported.'

        with self.assertNoLogs('netbox.plugins.netbox_scripts.views', 'ERROR'):
            response = self.client.get(self.url())

            self.assertHttpStatus(response, 200)
            self.assertEqual(response.context['reason'], f'The Script could not be loaded from its source: {reason}')

    def test_a_custom_field_failure_is_logged_and_queues_nothing(self):
        self.publish(CHECKS_A_PATH)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='CheckFile')
        self.grant('view', 'run')

        with self.assertLogs('netbox.plugins.netbox_scripts.views', 'ERROR') as logged:
            response = self.client.post(self.url(), {'path': '/does/not/exist', '_commit': 'on'})

        self.assertContains(
            response,
            escape(
                "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                'server logs for details.'
            ),
        )
        self.assertIsNone(response.context['form'])
        self.assertNotContains(response, '/does/not/exist')
        self.assertEqual(logged.records[0].exc_info[1].filename, '/does/not/exist')
        self.assertFalse(self.script.jobs.exists())

    def test_a_constructor_failure_is_logged_and_hides_the_form(self):
        self.grant('view', 'run')
        error = FileNotFoundError(2, 'No such file or directory', 'settings.yaml')

        # Validation constructs the class too, so the failure is injected after publishing.
        with (
            patch.object(BaseScript, '__init__', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.views', 'ERROR') as logged,
        ):
            response = self.client.get(self.url())

        self.assertContains(
            response,
            escape(
                "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                'server logs for details.'
            ),
        )
        self.assertIsNone(response.context['form'])
        self.assertNotContains(response, 'settings.yaml')
        self.assertIs(logged.records[0].exc_info[1], error)

    def test_an_unexpected_input_hook_failure_hides_the_form_and_queues_nothing(self):
        self.grant('view', 'run')
        error = RuntimeError('Lookup failed.')
        with (
            patch.object(BaseScript, 'validate_inputs', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.views', 'ERROR') as logged,
        ):
            response = self.client.post(self.url(), {'label': 'example'})

        self.assertContains(
            response,
            escape(
                "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                'server logs for details.'
            ),
        )
        self.assertIsNone(response.context['form'])
        self.assertNotContains(response, 'Lookup failed.')
        self.assertIs(logged.records[0].exc_info[1], error)
        self.assertFalse(self.script.jobs.exists())

    def test_a_validation_message_that_cannot_be_formatted_returns_a_safe_error(self):
        self.grant('view', 'run')
        error = ValidationError('Host %(host)s does not resolve.', params={'name': 'edge-1'})
        with (
            patch.object(BaseScript, 'validate_inputs', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.views', 'ERROR') as logged,
        ):
            response = self.client.post(self.url(), {'label': 'example'})

        self.assertContains(
            response,
            escape(
                "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                'server logs for details.'
            ),
        )
        self.assertNotContains(response, 'does not resolve')
        self.assertIsInstance(logged.records[0].exc_info[1], KeyError)
        self.assertFalse(self.script.jobs.exists())

    def test_a_default_that_fails_while_the_form_renders_returns_a_safe_error(self):
        self.publish(FAILS_TO_COMPUTE_A_DEFAULT)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='ReportSite')
        self.grant('view', 'run')

        with self.assertLogs('netbox.plugins.netbox_scripts.views', 'ERROR') as logged:
            response = self.client.get(self.url())

        self.assertContains(
            response,
            escape(
                "An unexpected error occurred while preparing or validating the Script's run form. Check the "
                'server logs for details.'
            ),
        )
        self.assertNotContains(response, 'Inventory unreachable.')
        self.assertEqual(str(logged.records[0].exc_info[1]), 'Inventory unreachable.')

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=0)
    def test_a_disk_backed_upload_is_refused_on_the_browser_path_too(self):
        self.publish(TAKES_A_FILE)
        # Publishing retires the fixture's own script, so the run URL has to name the new one.
        self.script = NetBoxScript.objects.get(project=self.project, class_name='ReadFile')
        self.grant('view', 'run')
        before = Job.objects.count()

        response = self.client.post(
            self.url(),
            {'attachment': SimpleUploadedFile('notes.txt', b'hello'), '_commit': 'on'},
        )

        self.assertHttpStatus(response, 200)
        self.assertIn('temporary file', response.content.decode())
        self.assertEqual(Job.objects.count(), before)

    def test_a_recurring_run_carrying_an_upload_is_refused_on_the_browser_path_too(self):
        self.publish(TAKES_A_FILE)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='ReadFile')
        self.grant('view', 'run', 'schedule')
        before = Job.objects.count()

        response = self.client.post(
            self.url(),
            {'attachment': SimpleUploadedFile('notes.txt', b'hello'), '_commit': 'on', '_interval': '60'},
        )

        self.assertHttpStatus(response, 200)
        self.assertIn('not supported for recurring runs', response.content.decode())
        self.assertEqual(Job.objects.count(), before)

    def test_a_valid_submission_queues_one_run_and_redirects_to_it(self):
        self.grant('view', 'run')

        response = self.client.post(self.url(), {'label': 'Queued Tag', '_commit': 'on'})

        job = Job.objects.get(object_id=self.script.pk)
        self.assertRedirects(
            response,
            self.url('result', job_pk=job.pk),
            fetch_redirect_response=False,
        )
        self.assertEqual(job.data['module_path'], 'deploy')
        self.assertEqual(job.data['class_name'], 'MakeTag')
        self.assertEqual(job.data['revision_digest'], self.revision.digest)

    def test_a_valid_submission_records_its_input_summary(self):
        self.grant('view', 'run')
        self.publish_prefix_selection()

        self.client.post(self.url(), {'prefix': self.viewable.pk, '_commit': 'on'})

        job = Job.objects.get(object_id=self.script.pk)
        self.assertEqual(
            job.data['input_summary']['fields'],
            [
                {
                    'name': 'prefix',
                    'label': 'Prefix',
                    'state': 'recorded',
                    'value': {'object_type': 'ipam.prefix', 'id': self.viewable.pk, 'display': '192.0.2.0/24'},
                },
                {'name': 'prefixes', 'label': 'Prefixes', 'state': 'recorded', 'value': []},
            ],
        )

    def test_an_unchecked_commit_box_queues_a_dry_run(self):
        self.grant('view', 'run')

        self.client.post(self.url(), {'label': 'Queued Tag'})

        self.assertIs(Job.objects.get(object_id=self.script.pk).data['commit'], False)

    def test_an_invalid_submission_re_renders_the_form_and_queues_nothing(self):
        self.grant('view', 'run')

        response = self.client.post(self.url(), {'_commit': 'on'})

        self.assertHttpStatus(response, 200)
        self.assertIn('name="label"', response.content.decode())
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_value_the_script_refuses_is_shown_beside_its_input_and_queues_nothing(self):
        self.publish(CHECKS_A_RANGE)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='CheckRange')
        self.grant('view', 'run')

        response = self.client.post(self.url(), {'first_vlan': '20', 'last_vlan': '10', '_commit': 'on'})

        self.assertHttpStatus(response, 200)
        form = response.context['form']
        self.assertEqual(form.errors, {'last_vlan': ['The last VLAN must not precede the first.']})
        self.assertEqual(form['first_vlan'].value(), '20')
        self.assertEqual(response.content.decode().count('The last VLAN must not precede the first.'), 1)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_refusal_of_the_values_as_a_whole_appears_once_beside_a_field_error(self):
        self.publish(CHECKS_A_RANGE)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='CheckRange')
        self.grant('view', 'run')

        response = self.client.post(self.url(), {'first_vlan': '1', 'last_vlan': '0', '_commit': 'on'})

        self.assertHttpStatus(response, 200)
        form = response.context['form']
        self.assertEqual(form.non_field_errors(), ['VLAN 1 cannot start a range.'])
        self.assertEqual(form.errors['last_vlan'], ['The last VLAN must not precede the first.'])
        content = response.content.decode()
        self.assertEqual(content.count('VLAN 1 cannot start a range.'), 1)
        self.assertEqual(content.count('The last VLAN must not precede the first.'), 1)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_refusal_of_a_variable_the_layout_leaves_out_appears_as_a_general_error(self):
        self.publish(CHECKS_AN_UNLISTED_VALUE)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='CheckToken')
        self.grant('view', 'run')

        response = self.client.post(self.url(), {'label': 'edge', '_commit': 'on'})

        self.assertHttpStatus(response, 200)
        self.assertEqual(response.context['form'].non_field_errors(), ['Token: Request a token first.'])
        self.assertEqual(response.content.decode().count('Request a token first.'), 1)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_script_on_legacy_imports_refuses_through_the_hook_too(self):
        self.publish(REFUSES_THROUGH_LEGACY_IMPORTS)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='LegacyCheck')
        self.grant('view', 'run')

        response = self.client.post(self.url(), {'label': 'edge', '_commit': 'on'})

        self.assertHttpStatus(response, 200)
        self.assertEqual(response.context['form'].errors, {'label': ['Choose another label.']})
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_general_error_stays_visible_beside_a_variable_named_non_field_errors(self):
        self.publish(SHADOWS_THE_GENERAL_ERRORS)
        self.script = NetBoxScript.objects.get(project=self.project, class_name='CheckNotes')
        self.grant('view', 'run')

        response = self.client.post(self.url(), {'_commit': 'on'})

        self.assertHttpStatus(response, 200)
        self.assertEqual(response.content.decode().count('The selected combination is not supported.'), 1)
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_a_malformed_recorded_timeout_re_renders_with_the_reason_and_queues_nothing(self):
        self.grant('view', 'run')
        NetBoxScript.objects.filter(pk=self.script.pk).update(
            metadata={**self.script.metadata, 'job_timeout': 'not-a-duration'}
        )

        response = self.client.post(self.url(), {'label': 'Queued Tag', '_commit': 'on'})

        self.assertHttpStatus(response, 200)
        self.assertIn('execution settings', response.content.decode())
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())

    def test_an_unsubmitted_notification_choice_is_queued_as_inherited(self):
        self.grant('view', 'run', 'schedule')

        with (
            patch('core.models.jobs.django_rq.get_queue') as get_queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            # The blank value is what the rendered select submits when left alone.
            self.client.post(
                self.url(), {'label': 'Queued Tag', '_commit': 'on', '_interval': '60', '_notifications': ''}
            )

        self.assertIs(get_queue.return_value.enqueue_at.call_args.kwargs['notifications_inherited'], True)

    def test_the_queued_run_records_the_requesting_user(self):
        self.grant('view', 'run')

        self.client.post(self.url(), {'label': 'Queued Tag', '_commit': 'on'})

        self.assertEqual(Job.objects.get(object_id=self.script.pk).user, self.user)

    def test_the_scheduling_fields_are_absent_without_the_schedule_permission(self):
        # Withheld by omission, so an operator is never offered a choice that is then refused.
        self.grant('view', 'run')

        content = self.client.get(self.url()).content.decode()

        self.assertNotIn('name="_schedule_at"', content)
        self.assertNotIn('name="_interval"', content)
        # The rest of the group survives, which a fieldset naming an absent field drops.
        self.assertIn('name="_notifications"', content)
        self.assertIn('name="_commit"', content)

    def test_the_scheduling_fields_are_absent_when_the_grant_excludes_this_script(self):
        # has_perm returns True on a bare codename, so the object is what applies the constraint.
        self.grant('view', 'run')
        self.grant('schedule', constraints={'project__key': 'somewhere-else'})

        response = self.client.get(self.url())

        content = response.content.decode()
        self.assertNotIn('name="_schedule_at"', content)
        self.assertNotIn('name="_interval"', content)

    def test_the_scheduling_fields_appear_with_the_schedule_permission(self):
        self.grant('view', 'run', 'schedule')

        content = self.client.get(self.url()).content.decode()

        self.assertIn('name="_schedule_at"', content)
        self.assertIn('name="_interval"', content)

    def test_a_schedule_submitted_without_the_permission_is_ignored(self):
        # A form that never carried the field cannot receive one, so the run goes ahead now.
        self.grant('view', 'run')
        when = local_now() + timedelta(hours=1)

        self.client.post(
            self.url(),
            {'label': 'Queued Tag', '_commit': 'on', '_schedule_at': when.strftime('%Y-%m-%d %H:%M:%S')},
        )

        job = Job.objects.get(object_id=self.script.pk)
        self.assertIsNone(job.scheduled)

    def test_a_submitted_schedule_defers_the_run(self):
        self.grant('view', 'run', 'schedule')
        when = local_now() + timedelta(hours=1)

        self.client.post(
            self.url(),
            {'label': 'Queued Tag', '_commit': 'on', '_schedule_at': when.strftime('%Y-%m-%d %H:%M:%S')},
        )

        job = Job.objects.get(object_id=self.script.pk)
        self.assertEqual(job.status, JobStatusChoices.STATUS_SCHEDULED)
        self.assertIsNotNone(job.scheduled)

    def test_a_submitted_interval_makes_the_run_recurring(self):
        self.grant('view', 'run', 'schedule')

        self.client.post(self.url(), {'label': 'Queued Tag', '_commit': 'on', '_interval': '60'})

        job = Job.objects.get(object_id=self.script.pk)
        self.assertEqual(job.interval, 60)
        # A recurrence resolves per occurrence, so it carries no pin.
        self.assertIsNone(job.data['revision_id'])

    def test_the_execution_parameters_never_reach_the_script_as_variables(self):
        # Observed at the call, since the row keeps a summary rather than the values.
        self.grant('view', 'run', 'schedule')
        captured = {}
        original = NetBoxScriptJob.enqueue_run

        def record(script, **kwargs):
            captured.update(kwargs)
            return original(script, **kwargs)

        with patch.object(NetBoxScriptJob, 'enqueue_run', record):
            self.client.post(self.url(), {'label': 'Queued Tag', '_commit': 'on', '_interval': '60'})

        self.assertEqual(set(captured['data']), {'label'})
        self.assertEqual(captured['interval'], 60)
        self.assertIs(captured['commit'], True)

    def test_a_past_schedule_re_renders_the_form_and_queues_nothing(self):
        self.grant('view', 'run', 'schedule')
        when = local_now() - timedelta(hours=1)

        response = self.client.post(
            self.url(),
            {'label': 'Queued Tag', '_commit': 'on', '_schedule_at': when.strftime('%Y-%m-%d %H:%M:%S')},
        )

        self.assertHttpStatus(response, 200)
        self.assertIn('must be in the future', response.content.decode())
        self.assertFalse(Job.objects.filter(object_id=self.script.pk).exists())


class ResultViewTestCase(RunViewTestMixin, TestCase):
    def finished_job(self, **overrides):
        job = Job.objects.create(
            name='Run Script',
            job_id=uuid.uuid4(),
            object_type=ObjectType.objects.get_for_model(NetBoxScript),
            object_id=self.script.pk,
            user=self.user,
        )
        job.data = {
            'revision_digest': self.revision.digest,
            'module_path': 'deploy',
            'class_name': 'MakeTag',
            'output': 'Queued Tag',
            'log': [
                {'time': '2026-07-30T12:00:00+00:00', 'status': 'debug', 'message': 'a debug line', 'obj': None},
                {'time': '2026-07-30T12:00:01+00:00', 'status': 'success', 'message': 'a success line', 'obj': None},
            ],
            **overrides,
        }
        job.save()
        return job

    @staticmethod
    def long_log():
        """Return 60 Script log lines, more than a page of 50 holds with its five orphans."""
        return [
            {'time': '2026-07-30T12:00:00+00:00', 'status': 'info', 'message': f'Line {number}', 'obj': None}
            for number in range(1, 61)
        ]

    def test_a_job_of_another_type_sharing_the_key_is_not_found(self):
        # Repointed history is the first thing to put foreign Jobs onto plugin object ids.
        self.grant('view', 'run')
        self.grant('view', model=Job)
        foreign = Job.objects.create(
            name='something else',
            job_id=uuid.uuid4(),
            object_type=ObjectType.objects.get_for_model(ScriptProject),
            object_id=self.script.pk,
            user=self.user,
        )

        response = self.client.get(self.url('result', job_pk=foreign.pk))

        self.assertHttpStatus(response, 404)

    def test_the_result_page_renders_the_log_and_the_output(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()

        response = self.client.get(self.url('result', job_pk=job.pk))

        self.assertHttpStatus(response, 200)
        content = response.content.decode()
        self.assertIn('a success line', content)
        self.assertIn('Queued Tag', content)

    def test_records_below_the_threshold_are_left_out(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        levels = ['debug', 'info', 'success', 'warning', 'failure']
        job = self.finished_job(
            log=[
                {'time': '2026-07-30T12:00:00+00:00', 'status': level, 'message': f'Logged at {level}', 'obj': None}
                for level in levels
            ]
        )

        for position, threshold in enumerate(levels):
            with self.subTest(threshold=threshold):
                response = self.client.get(self.url('result', job_pk=job.pk), {'log_threshold': threshold})
                shown = [row.record['status'] for row in response.context['table'].rows]
                self.assertEqual(shown, levels[position:])
        response = self.client.get(self.url('result', job_pk=job.pk))
        self.assertEqual([row.record['status'] for row in response.context['table'].rows], levels[1:])

    def test_an_unknown_status_ranks_as_info(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job(
            log=[
                {'time': '2026-07-30T12:00:00+00:00', 'status': 'default', 'message': 'A legacy line', 'obj': None},
                {'time': '2026-07-30T12:00:01+00:00', 'status': 'notice', 'message': 'A notice line', 'obj': None},
                {'time': '2026-07-30T12:00:02+00:00', 'message': 'A line without a level', 'obj': None},
            ]
        )

        for threshold in ['debug', 'info', 'success', 'warning', 'failure']:
            with self.subTest(threshold=threshold):
                response = self.client.get(self.url('result', job_pk=job.pk), {'log_threshold': threshold})
                shown = [row.record['status'] for row in response.context['table'].rows]
                self.assertEqual(shown, ['default', 'notice', None] if threshold in ('debug', 'info') else [])

    def test_the_job_log_ignores_the_script_log_controls(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        # Seven, so per_page=1 would cut the log despite the paginator's five orphans.
        messages = [f'Job line {number}' for number in range(1, 8)]
        job.log_entries = [
            {'timestamp': local_now(), 'level': 'debug' if number == 1 else 'error', 'message': message}
            for number, message in enumerate(messages, 1)
        ]
        job.save(update_fields=['log_entries'])

        response = self.client.get(
            self.url('result', job_pk=job.pk), {'log_threshold': 'failure', 'per_page': 1, 'sort': 'time'}
        )

        content = response.content.decode()
        self.assertNotIn('a success line', content)
        positions = [content.find(message) for message in messages]
        self.assertGreater(positions[0], -1)
        self.assertEqual(positions, sorted(positions))
        self.assertFalse(any(column.orderable for column in response.context['job_log_table'].columns))
        self.user.config.refresh_from_db()
        self.assertEqual(self.user.config.get('tables.NetBoxScriptLogTable.ordering'), ['time'])
        self.assertIsNone(self.user.config.get('tables.JobLogEntryTable.ordering'))

    def test_the_poll_that_sees_the_run_fail_carries_the_reason(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        job.status = JobStatusChoices.STATUS_FAILED
        job.log_entries = [
            {'timestamp': local_now(), 'level': 'error', 'message': 'Loading went wrong\n<script>alert(1)</script>'},
        ]
        job.save()

        content = self.client.get(self.url('result', job_pk=job.pk), headers={'hx-request': 'true'}).content.decode()

        self.assertIn('Loading went wrong', content)
        self.assertIn(escape('<script>alert(1)</script>'), content)
        self.assertNotIn('<script>alert(1)</script>', content)

    def test_no_template_syntax_reaches_the_browser(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()

        content = self.client.get(self.url('result', job_pk=job.pk)).content.decode()

        for token in ('{#', '#}', '{%', '%}'):
            self.assertNotIn(token, content, f'raw template syntax {token} leaked into the result page')

    def test_the_result_page_carries_the_standard_tab_strip(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()

        content = self.client.get(self.url('result', job_pk=job.pk)).content.decode()

        self.assertIn('nav nav-tabs', content)
        self.assertIn(f'href="{self.script.get_absolute_url()}"', content)
        self.assertIn('nav-link active', content)

    def test_the_page_names_the_recorded_revision(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        # Activate a newer revision, so the page must name the one the Job recorded.
        self.publish(TAKES_A_NAME + b'\n')

        response = self.client.get(self.url('result', job_pk=job.pk))

        self.assertContains(response, f'Revision {self.revision.digest[:12]}')
        self.assertNotContains(response, self.revision.digest)

    def test_the_page_omits_the_revision_subtitle_without_a_digest(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        recurring = NetBoxScriptJob.enqueue_run(self.script, data={}, commit=True, user=self.user, interval=60)
        # Migrated Jobs may have the built-in runner's data or no data at all.
        repointed = self.finished_job()
        repointed.data = {'log': [], 'output': '', 'tests': {}}
        repointed.save(update_fields=['data'])
        unloaded = self.finished_job()
        unloaded.data = None
        unloaded.save(update_fields=['data'])

        for case, job in (('recurring', recurring), ('repointed', repointed), ('unloaded', unloaded)):
            with self.subTest(case=case):
                response = self.client.get(self.url('result', job_pk=job.pk))

                self.assertHttpStatus(response, 200)
                self.assertNotRegex(response.content.decode(), r'\bRevision\b')

    def test_a_job_belonging_to_another_script_is_not_found(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        other = Job.objects.create(name='Elsewhere', job_id=uuid.uuid4())

        self.assertHttpStatus(self.client.get(self.url('result', job_pk=other.pk)), 404)

    def test_every_threshold_is_offered_and_the_active_one_marked(self):
        # Implemented in the view, so without a control it is reachable only by URL.
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()

        content = self.client.get(f'{self.url("result", job_pk=job.pk)}?log_threshold=warning').content.decode()

        for level in LogLevelChoices.values():
            self.assertIn(f'?log_threshold={level}', content)
        self.assertIn('Warning', content)

    def test_an_unknown_threshold_falls_back_to_info(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()

        response = self.client.get(f'{self.url("result", job_pk=job.pk)}?log_threshold=nonsense')

        self.assertEqual(response.context['log_threshold'], LogLevelChoices.LOG_INFO)

    def test_a_long_log_offers_its_other_pages(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job(log=self.long_log())

        response = self.client.get(self.url('result', job_pk=job.pk))

        self.assertTemplateUsed(response, 'inc/paginator.html')
        self.assertEqual(response.context['table'].paginator.num_pages, 2)
        self.assertIs(response.context['page'], response.context['table'].page)
        self.assertIs(response.context['paginator'], response.context['table'].paginator)
        page = self.client.get(self.url('result', job_pk=job.pk), {'page': 2}).context['table'].page
        self.assertEqual([row.record['message'] for row in page], [f'Line {number}' for number in range(51, 61)])

    def test_a_threshold_change_keeps_the_page_size_and_starts_on_the_first_page(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job(log=self.long_log())

        response = self.client.get(
            self.url('result', job_pk=job.pk), {'page': 2, 'per_page': 25, 'log_threshold': 'info'}
        )

        for level in LogLevelChoices.values():
            self.assertContains(response, escape(f'?per_page=25&log_threshold={level}'))

    def test_the_paginator_follows_the_placement_preference(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        self.user.config.set('pagination.placement', 'both', commit=True)

        response = self.client.get(self.url('result', job_pk=job.pk))

        self.assertTemplateUsed(response, 'inc/paginator.html', count=2)

    def test_a_page_switch_swaps_only_the_script_log(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job(log=self.long_log())

        full = self.client.get(self.url('result', job_pk=job.pk))
        swap = self.client.get(
            self.url('result', job_pk=job.pk),
            {'page': 2, 'per_page': 25, 'log_threshold': 'info'},
            headers={'hx-request': 'true', 'hx-target': 'script-log'},
        )

        self.assertContains(full, 'id="script-log"')
        # The flag NetBox's paginator renders its swap links from.
        self.assertIs(full.context.get('htmx'), True)
        self.assertTemplateUsed(full, 'inc/table_htmx.html')
        self.assertTemplateUsed(swap, 'netbox_scripts/inc/netboxscript_result_log.html')
        self.assertTemplateNotUsed(swap, 'netbox_scripts/inc/netboxscript_result_body.html')
        self.assertEqual(swap.context['table'].page.number, 2)
        self.assertContains(swap, escape('?per_page=25&log_threshold=debug'))

    def test_a_history_restore_gets_the_whole_page(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job(log=self.long_log())

        response = self.client.get(
            self.url('result', job_pk=job.pk),
            {'page': 2},
            headers={'hx-request': 'true', 'hx-history-restore-request': 'true'},
        )

        self.assertTemplateUsed(response, 'netbox_scripts/netboxscript_result.html')

    def test_a_finished_run_does_not_poll(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        job.status = JobStatusChoices.STATUS_COMPLETED
        job.save()

        content = self.client.get(self.url('result', job_pk=job.pk)).content.decode()

        self.assertNotIn('hx-trigger', content)

    def test_a_run_in_flight_polls_itself(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        job.status = JobStatusChoices.STATUS_RUNNING
        job.save()

        content = self.client.get(self.url('result', job_pk=job.pk)).content.decode()

        # NetBox's paginator and htmx table carry hx-swap too, so the poll's attributes are matched together.
        self.assertIn('hx-trigger="every 5s" hx-swap="outerHTML"', content)

    def test_a_scheduled_run_polls_less_often(self):
        # A scheduled run can be days out, so it is not worth the rate of one already moving.
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        job.status = JobStatusChoices.STATUS_SCHEDULED
        job.save()

        content = self.client.get(self.url('result', job_pk=job.pk)).content.decode()

        self.assertIn('hx-trigger="every 60s"', content)

    def test_the_poll_keeps_the_chosen_threshold(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        job.status = JobStatusChoices.STATUS_RUNNING
        job.save()

        content = self.client.get(f'{self.url("result", job_pk=job.pk)}?log_threshold=debug').content.decode()

        self.assertIn('log_threshold=debug" hx-trigger', content)

    def test_the_poll_that_sees_the_run_finish_keeps_the_page_and_its_size(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        # The log is recorded as the run ends, so the page polling it has no second page yet.
        job = self.finished_job(log=[])
        job.status = JobStatusChoices.STATUS_RUNNING
        job.save()
        poll_url = self.client.get(
            self.url('result', job_pk=job.pk), {'page': 2, 'per_page': 25, 'sort': 'index'}
        ).context['poll_url']
        job.data['log'] = self.long_log()
        job.status = JobStatusChoices.STATUS_COMPLETED
        job.save()

        response = self.client.get(poll_url, headers={'hx-request': 'true'})

        table = response.context['table']
        self.assertTemplateUsed(response, 'inc/paginator.html')
        self.assertEqual((table.page.number, table.paginator.per_page), (2, 25))
        self.assertNotIn('sort', QueryDict(poll_url.partition('?')[2]))

    def test_a_poll_returns_the_body_alone(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        job.status = JobStatusChoices.STATUS_RUNNING
        job.save()

        response = self.client.get(self.url('result', job_pk=job.pk), headers={'hx-request': 'true'})

        content = response.content.decode()
        self.assertIn('id="run-result"', content)
        # No page furniture, which is the point of serving the partial
        self.assertNotIn('breadcrumb', content)
        script_log = content.find('Script Log')
        self.assertGreater(script_log, content.find('Job Log'))
        self.assertGreater(content.find('Log threshold'), script_log)
        self.assertGreater(content.find('Configure Table'), script_log)
        first_row = content.find('a success line')
        self.assertGreater(first_row, content.find('Log threshold'))
        self.assertGreater(first_row, content.find('Configure Table'))
        # Rendered once by the page, so a poll cannot replace the modal while it is open.
        self.assertTemplateNotUsed(response, 'helpers/table_config_form.html')

    def test_a_scheduled_run_says_when_and_how_often(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()
        job.status = JobStatusChoices.STATUS_SCHEDULED
        job.scheduled = local_now() + timedelta(hours=3)
        job.interval = 60
        job.save()

        content = self.client.get(self.url('result', job_pk=job.pk)).content.decode()

        self.assertIn('Scheduled for', content)
        self.assertIn('Recurs every', content)
        self.assertIn('60 minutes', content)

    def test_an_immediate_run_says_neither(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()

        content = self.client.get(self.url('result', job_pk=job.pk)).content.decode()

        self.assertNotIn('Scheduled for', content)
        self.assertNotIn('Recurs every', content)

    def test_the_table_can_be_configured(self):
        # table.configure() reads a saved configuration, and the modal is what writes one.
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()

        response = self.client.get(self.url('result', job_pk=job.pk))

        content = response.content.decode()
        self.assertIn('id="NetBoxScriptLogTable_config"', content)
        self.assertIn('data-bs-target="#NetBoxScriptLogTable_config"', content)
        # The poll test's assertTemplateNotUsed relies on this name.
        self.assertTemplateUsed(response, 'helpers/table_config_form.html')

    def test_the_result_page_shows_the_recorded_inputs(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job(input_summary=recorded_inputs('DC 1'))
        for status in (
            JobStatusChoices.STATUS_SCHEDULED,
            JobStatusChoices.STATUS_PENDING,
            JobStatusChoices.STATUS_RUNNING,
            JobStatusChoices.STATUS_COMPLETED,
        ):
            job.status = status
            job.save()
            for case, headers in (('page', {}), ('poll', {'hx-request': 'true'})):
                with self.subTest(status=status, case=case):
                    response = self.client.get(self.url('result', job_pk=job.pk), headers=headers)

                    self.assertTemplateUsed(response, 'netbox_scripts/inc/run_inputs.html')
                    self.assertContains(response, 'DC 1 (dcim.site:3)')
                    self.assertContains(response, 'Redacted')

    def test_a_run_without_recorded_inputs_says_so(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job()

        response = self.client.get(self.url('result', job_pk=job.pk))

        self.assertContains(response, 'Inputs were not recorded for this run.')

    def test_recorded_text_is_escaped_on_the_result_page(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = self.finished_job(input_summary=recorded_inputs('<b>DC 1</b>'))

        response = self.client.get(self.url('result', job_pk=job.pk))

        self.assertContains(response, escape('<b>DC 1</b>'))
        self.assertNotContains(response, '<b>DC 1</b>')

    def test_a_truncated_input_says_so(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        tags = {
            'name': 'tags',
            'label': 'Tags',
            'state': 'recorded',
            'value': ['a', 'b'],
            'truncated': True,
            'count': 250,
        }
        job = self.finished_job(input_summary={'version': 1, 'fields': [tags]})

        response = self.client.get(self.url('result', job_pk=job.pk))

        self.assertContains(response, 'The first 2 of 250 items.')


class RunEndToEndTestCase(RunViewTestMixin, TestCase):
    def test_a_submitted_run_executes_and_records_what_it_did(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)

        self.client.post(self.url(), {'label': 'Queued Tag', '_commit': 'on'})
        job = Job.objects.get(object_id=self.script.pk)
        # The queue is not running under test, so the worker's side is driven directly with the
        # payload the view recorded.
        from netbox_scripts.jobs import NetBoxScriptJob

        NetBoxScriptJob.handle(job, **job.data, data={'label': 'Queued Tag'}, request=None)
        job.refresh_from_db()

        self.assertTrue(Tag.objects.filter(slug='made-by-run').exists())
        self.assertEqual(job.data['output'], 'Queued Tag')
        self.assertIn('Created Queued Tag', [entry['message'] for entry in job.data['log']])

    def test_a_run_refused_by_the_worker_says_why_on_its_result_page(self):
        self.grant('view', 'run')
        self.grant('view', model=Job)
        job = NetBoxScriptJob.enqueue_run(self.script, data={}, commit=True, user=self.user)
        NetBoxScript.objects.filter(pk=self.script.pk).update(enabled=False)
        NetBoxScriptJob.handle(job, **job.data, data={}, request=None)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertFalse((job.data or {}).get('log'))
        reason = f'"{self.script}" was disabled after this run was requested, so it was not run.'

        response = self.client.get(self.url('result', job_pk=job.pk))

        content = response.content.decode()
        self.assertIn(escape(reason), content)
        self.assertIn('No Script log entries to display.', content)
        self.assertGreater(content.find('Job Log'), -1)
        self.assertGreater(content.find('Script Log'), content.find('Job Log'))
        self.assertIn(reason, [row.get_cell_value('message') for row in response.context['job_log_table'].rows])


class RunButtonTestCase(RunViewTestMixin, DisabledButtonTestMixin, TestCase):
    """
    The Run button on the list, which the static route guard cannot see.

    `test_actions.py` iterates `ActionsColumn.actions`, and Run is an extra button, so only a
    real render proves it resolves and that it is gated.
    """

    def list_url(self):
        return reverse('plugins:netbox_scripts:netboxscript_list')

    def test_the_list_offers_a_run_button_to_a_permitted_user(self):
        self.grant('view', 'run')

        for view in ('table', 'grouped'):
            with self.subTest(view=view):
                response = self.client.get(self.list_url(), {'view': view})

                self.assertHttpStatus(response, 200)
                self.assertIn(self.url('run'), response.content.decode())

    def test_the_list_offers_no_run_button_without_the_run_action(self):
        self.grant('view', 'change')

        for view in ('table', 'grouped'):
            with self.subTest(view=view):
                response = self.client.get(self.list_url(), {'view': view})

                self.assertHttpStatus(response, 200)
                self.assertNotIn(self.url('run'), response.content.decode())

    def test_the_button_is_inert_for_a_script_that_cannot_run(self):
        self.grant('view', 'run')
        deactivate_revision(self.revision)

        for view in ('table', 'grouped'):
            with self.subTest(view=view):
                content = self.client.get(self.list_url(), {'view': view}).content.decode()

                self.assertNotIn(self.url('run'), content)
                self.assertDisabledButtonTooltip(
                    content, 'This Script cannot be run right now.', reason='It is retired'
                )

    def test_the_detail_page_offers_the_run_button_too(self):
        self.grant('view', 'run')

        response = self.client.get(self.script.get_absolute_url())

        self.assertHttpStatus(response, 200)
        self.assertIn(self.url('run'), response.content.decode())

    def test_the_detail_page_button_is_inert_and_names_the_reason(self):
        # The only render of buttons/run.html's disabled branch. An unresolvable context name
        # would leave the tooltip silently truncated rather than failing.
        self.grant('view', 'run')
        deactivate_revision(self.revision)

        content = self.client.get(self.script.get_absolute_url()).content.decode()

        # The Run ViewTab is gated on the permission rather than on executability, so its link
        # is still here. It is the button that goes inert.
        self.assertDisabledButtonTooltip(content, 'This Script cannot be run right now.', reason='It is retired')


class OverriddenDefaultsTestCase(RunViewTestMixin, TestCase):
    """An operator's override has to reach the run form, not stop at the row."""

    def setUp(self):
        super().setUp()
        self.grant('view', 'run')

    def rendered_form(self):
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200)
        return response.context['form']

    def test_the_commit_toggle_follows_the_override_rather_than_the_class(self):
        # The class declares commit_default True by omission, so False can only come from
        # the operator's column.
        NetBoxScript.objects.filter(pk=self.script.pk).update(commit_default_override=False)

        self.assertIs(self.rendered_form().fields['_commit'].initial, False)

    def test_the_notification_field_follows_the_override_rather_than_the_class(self):
        NetBoxScript.objects.filter(pk=self.script.pk).update(notifications_default_override='never')

        blank, *_rest = self.rendered_form().fields['_notifications'].choices
        self.assertEqual(blank[0], '')
        self.assertIn('Never', str(blank[1]))

    def test_a_run_submitted_from_the_rendered_page_carries_the_override(self):
        # The rendered initial is the whole contract for the toggle: an unchecked box submits
        # False whatever the default was, so what matters is what the operator is shown.
        NetBoxScript.objects.filter(pk=self.script.pk).update(commit_default_override=False)
        form = self.rendered_form()

        self.assertIs(form.fields['_commit'].initial, False)
        self.assertNotIn('checked', str(form['_commit']))


class ExecutionDefaultsPanelTestCase(RunViewTestMixin, TestCase):
    """The detail page used to print the metadata dict verbatim."""

    def test_the_defaults_render_as_labelled_rows_not_json(self):
        self.grant('view', 'run')
        NetBoxScript.objects.filter(pk=self.script.pk).update(
            metadata={
                'commit_default': True,
                'scheduling_enabled': True,
                'job_timeout': 600,
                'notifications_default': 'on_failure',
            }
        )

        content = self.client.get(self.script.get_absolute_url()).content.decode()

        self.assertIn('Run timeout', content)
        self.assertIn('600 seconds', content)
        self.assertIn('Notifications', content)
        self.assertIn('On failure', content)
        # The raw dict shape is what the complaint was about.
        self.assertNotIn('&#x27;notifications_default&#x27;', content)
        self.assertNotIn('commit_default', content)

    def test_a_malformed_timeout_renders_on_the_detail_page_rather_than_raising(self):
        self.grant('view', 'run')
        NetBoxScript.objects.filter(pk=self.script.pk).update(
            metadata={**self.script.metadata, 'job_timeout': 'not-a-duration'}
        )

        response = self.client.get(self.script.get_absolute_url())

        self.assertHttpStatus(response, 200)
        self.assertIn('not-a-duration', response.content.decode())

    def test_no_timeout_reads_as_the_system_default(self):
        self.grant('view', 'run')

        content = self.client.get(self.script.get_absolute_url()).content.decode()

        self.assertIn('System default', content)
