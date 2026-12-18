import logging
from datetime import timedelta

from django import forms
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from core.choices import JobNotificationChoices
from netbox_scripts import constants
from netbox_scripts.scripts import (
    AbortScript,
    BaseScript,
    BooleanVar,
    FileVar,
    IntegerVar,
    LogLevelChoices,
    Script,
    StringVar,
    ValidationError,
)
from utilities.datetime import local_now


class _Linkable:
    """
    Minimal stand-in for a NetBox object with a canonical URL.
    """

    def __str__(self):
        return 'Role 7'

    def get_absolute_url(self):
        return '/dcim/device-roles/7/'


class _HeaderSkippingField(forms.FileField):
    def clean(self, data, initial=None):
        upload = super().clean(data, initial)
        upload.readline()
        return upload


class _HeaderSkippingVar(FileVar):
    """A file variable whose field reads the upload's header line, so its cleaned upload starts at the first row."""

    form_field = _HeaderSkippingField


class AbortScriptTestCase(TestCase):
    def test_abort_script_is_an_exception(self):
        self.assertTrue(issubclass(AbortScript, Exception))

    def test_abort_script_carries_its_message(self):
        with self.assertRaises(AbortScript) as cm:
            raise AbortScript('Stop right there')
        self.assertEqual(str(cm.exception), 'Stop right there')


class LogLevelChoicesTestCase(TestCase):
    def test_log_level_values(self):
        self.assertEqual(
            LogLevelChoices.values(),
            ['debug', 'info', 'success', 'warning', 'failure'],
        )

    def test_system_levels_cover_every_level(self):
        self.assertEqual(set(LogLevelChoices.SYSTEM_LEVELS), set(LogLevelChoices.values()))

    def test_system_level_mapping_matches_stdlib(self):
        self.assertEqual(
            LogLevelChoices.SYSTEM_LEVELS,
            {
                LogLevelChoices.LOG_DEBUG: logging.DEBUG,
                LogLevelChoices.LOG_INFO: logging.INFO,
                LogLevelChoices.LOG_SUCCESS: logging.INFO,
                LogLevelChoices.LOG_WARNING: logging.WARNING,
                LogLevelChoices.LOG_FAILURE: logging.ERROR,
            },
        )

    def test_log_level_ranks_match_the_choice_set(self):
        self.assertEqual(set(constants.LOG_LEVEL_RANK), set(LogLevelChoices.values()))


class ScriptMetaTestCase(TestCase):
    def test_script_subclasses_basescript(self):
        self.assertTrue(issubclass(Script, BaseScript))

    def test_meta_defaults(self):
        class TestScript(Script):
            pass

        self.assertEqual(TestScript.name, 'TestScript')
        self.assertEqual(TestScript.description, '')
        self.assertIsNone(TestScript.field_order)
        self.assertIsNone(TestScript.fieldsets)
        self.assertTrue(TestScript.commit_default)
        self.assertTrue(TestScript.scheduling_enabled)
        self.assertEqual(TestScript.notifications_default, JobNotificationChoices.NOTIFICATION_ALWAYS)
        self.assertIsNone(TestScript.job_timeout)

    def test_meta_overrides(self):
        class TestScript(Script):
            class Meta:
                name = 'Rename Devices'
                description = 'Renames devices to match the naming convention'
                field_order = ('var2', 'var1')
                fieldsets = (('Data', ('var1', 'var2')),)
                commit_default = False
                scheduling_enabled = False
                notifications_default = 'never'
                job_timeout = 600

        self.assertEqual(TestScript.name, 'Rename Devices')
        self.assertEqual(TestScript.description, 'Renames devices to match the naming convention')
        self.assertEqual(TestScript.field_order, ('var2', 'var1'))
        self.assertEqual(TestScript.fieldsets, (('Data', ('var1', 'var2')),))
        self.assertFalse(TestScript.commit_default)
        self.assertFalse(TestScript.scheduling_enabled)
        self.assertEqual(TestScript.notifications_default, 'never')
        self.assertEqual(TestScript.job_timeout, 600)

    def test_a_class_level_description_shadows_the_meta_lookup(self):
        # How the legacy report dialect declares it, and the spelling a migrated script arrives
        # with. A plain class attribute shadows the classproperty that reads Meta, and the
        # author's text resolves either way.
        class TestScript(Script):
            description = 'Check the physical connections of each device'

        self.assertEqual(TestScript.description, 'Check the physical connections of each device')

    def test_identity_properties(self):
        class TestScript(Script):
            pass

        self.assertEqual(TestScript.class_name, 'TestScript')
        self.assertEqual(TestScript.module, __name__)
        self.assertEqual(TestScript.full_name, f'{__name__}.TestScript')
        self.assertEqual(TestScript.root_module(), 'netbox_scripts')

    def test_module_identity_survives_a_private_runtime_namespace(self):
        class TestScript(Script):
            pass

        # The loader will import script files beneath a generated namespace and assign
        # the logical module name through _netbox_script_module
        TestScript.__module__ = '_netbox_scripts_runtime.p_1234.r_abcd.deploy_devices'
        TestScript._netbox_script_module = 'deploy_devices'

        self.assertEqual(TestScript.module, 'deploy_devices')
        self.assertEqual(TestScript.full_name, 'deploy_devices.TestScript')
        self.assertEqual(TestScript.root_module(), 'deploy_devices')
        self.assertEqual(
            TestScript().logger.name,
            'netbox.plugins.netbox_scripts.scripts.deploy_devices.TestScript',
        )

    def test_module_marker_is_not_inherited(self):
        class SharedHelperBase(BaseScript):
            pass

        # The loader marks each discovered class where it was found, so a marker
        # on a shared helper base must not become the identity of scripts built
        # on top of it
        SharedHelperBase._netbox_script_module = 'helpers.common'

        class TestScript(SharedHelperBase, Script):
            pass

        self.assertEqual(SharedHelperBase.module, 'helpers.common')
        self.assertEqual(TestScript.module, __name__)
        self.assertEqual(TestScript.full_name, f'{__name__}.TestScript')
        self.assertEqual(
            TestScript().logger.name,
            f'netbox.plugins.netbox_scripts.scripts.{__name__}.TestScript',
        )

    def test_logger_marker_is_consumed_from_the_class_dict(self):
        class TestScript(Script):
            pass

        TestScript._netbox_script_logger_name = 'netbox.plugins.netbox_scripts.scripts.alpha.deploy.TestScript'

        self.assertEqual(
            TestScript().logger.name,
            'netbox.plugins.netbox_scripts.scripts.alpha.deploy.TestScript',
        )

    def test_logger_marker_is_not_inherited(self):
        class Published(Script):
            pass

        Published._netbox_script_logger_name = 'netbox.plugins.netbox_scripts.scripts.alpha.deploy.Published'

        class Derived(Published):
            pass

        # A derived class was not itself discovered, so it composes its own name
        self.assertEqual(
            Derived().logger.name,
            f'netbox.plugins.netbox_scripts.scripts.{__name__}.Derived',
        )

    def test_str_uses_the_script_name(self):
        class TestScript(Script):
            class Meta:
                name = 'My Script'

        self.assertEqual(str(TestScript()), 'My Script')

    def test_legacy_report_and_storage_members_are_absent(self):
        class TestScript(Script):
            pass

        script = TestScript()
        for legacy in (
            'tests',
            '_current_test',
            'run_tests',
            'pre_run',
            'post_run',
            'storage',
            'filename',
            'findsource',
            'source',
        ):
            self.assertFalse(hasattr(script, legacy), f'{legacy} should not exist')


class ScriptVariableOrderingTestCase(TestCase):
    def test_source_order_is_kept(self):
        class TestScript(Script):
            var_b = StringVar(required=False)
            var_a = StringVar(required=False)
            var_c = StringVar(required=False)

        self.assertEqual(list(TestScript._get_vars()), ['var_b', 'var_a', 'var_c'])

    def test_inherited_vars_follow_the_subclass_vars(self):
        class ParentScript(Script):
            var_p = StringVar(required=False)

        class ChildScript(ParentScript):
            var_c = StringVar(required=False)

        self.assertEqual(list(ChildScript._get_vars()), ['var_c', 'var_p'])

    def test_most_derived_definition_wins(self):
        class ParentScript(Script):
            var_x = StringVar(label='parent', required=False)

        class ChildScript(ParentScript):
            var_x = StringVar(label='child', required=False)

        script_vars = ChildScript._get_vars()
        self.assertEqual(list(script_vars), ['var_x'])
        self.assertEqual(script_vars['var_x'].field_attrs['label'], 'child')

    def test_field_order_pins_listed_vars_first(self):
        class TestScript(Script):
            var_a = StringVar(required=False)
            var_b = StringVar(required=False)
            var_c = StringVar(required=False)

            class Meta:
                field_order = ('var_c', 'var_a')

        self.assertEqual(list(TestScript._get_vars()), ['var_c', 'var_a', 'var_b'])


class ScriptFormTestCase(TestCase):
    def test_default_fieldsets(self):
        class TestScript(Script):
            var1 = StringVar()
            var2 = IntegerVar()

        self.assertEqual(
            TestScript().get_fieldsets(),
            [
                ('Script Data', ['var1', 'var2']),
                ('Script Execution Parameters', ('_commit', '_schedule_at', '_interval', '_notifications')),
            ],
        )

    def test_meta_fieldsets_replace_the_data_group(self):
        class TestScript(Script):
            var1 = StringVar()
            var2 = IntegerVar()

            class Meta:
                fieldsets = (('First', ('var1',)), ('Second', ('var2',)))

        self.assertEqual(
            TestScript().get_fieldsets(),
            [
                ('First', ('var1',)),
                ('Second', ('var2',)),
                ('Script Execution Parameters', ('_commit', '_schedule_at', '_interval', '_notifications')),
            ],
        )

    def test_as_form_builds_fields_from_vars(self):
        class TestScript(Script):
            var1 = StringVar()
            var2 = BooleanVar()

        form = TestScript().as_form()
        # Django orders inherited fields before the dynamically attached ones
        self.assertEqual(
            list(form.fields),
            ['_commit', '_schedule_at', '_interval', '_notifications', 'var1', 'var2'],
        )

    def test_as_form_respects_commit_default(self):
        class TestScript(Script):
            class Meta:
                commit_default = False

        form = TestScript().as_form()
        self.assertFalse(form.fields['_commit'].initial)

    def test_commit_defaults_to_true(self):
        class TestScript(Script):
            pass

        form = TestScript().as_form()
        self.assertTrue(form.fields['_commit'].initial)

    def test_the_input_hook_receives_the_cleaned_variables_alone(self):
        received = []

        class TestScript(Script):
            label = StringVar()
            count = IntegerVar()

            def validate_inputs(self, data):
                received.append(dict(data))
                data['label'] = 'changed'

        form = TestScript().as_form(data={'label': 'edge', 'count': '3', '_commit': 'on'})

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(received, [{'label': 'edge', 'count': 3}])
        self.assertEqual(form.cleaned_data['label'], 'edge')

    def test_the_input_hook_is_skipped_once_a_field_has_failed(self):
        received = []

        class TestScript(Script):
            label = StringVar()
            count = IntegerVar()

            def validate_inputs(self, data):
                received.append(data)

        form = TestScript().as_form(data={'label': 'edge', 'count': 'many'})

        self.assertFalse(form.is_valid())
        self.assertIn('count', form.errors)
        self.assertEqual(received, [])

    def test_invalid_scheduling_skips_input_validation(self):
        class TestScript(Script):
            def validate_inputs(self, data):
                raise AssertionError('The schedule must be checked first.')

        form = TestScript().as_form(data={'_schedule_at': local_now() - timedelta(minutes=1)})

        self.assertFalse(form.is_valid())
        self.assertIn('_schedule_at', form.errors)

    def test_a_field_error_from_the_input_hook_stays_on_its_field(self):
        class TestScript(Script):
            first_vlan = IntegerVar()
            last_vlan = IntegerVar()

            def validate_inputs(self, data):
                raise ValidationError({'last_vlan': 'The last VLAN must not precede the first.'})

        form = TestScript().as_form(data={'first_vlan': '20', 'last_vlan': '10'})

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors, {'last_vlan': ['The last VLAN must not precede the first.']})

    def test_a_general_error_from_the_input_hook_is_a_non_field_error(self):
        class TestScript(Script):
            label = StringVar()

            def validate_inputs(self, data):
                raise ValidationError('The selected combination is not supported.')

        form = TestScript().as_form(data={'label': 'edge'})

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors, {'__all__': ['The selected combination is not supported.']})

    def test_an_upload_the_input_hook_reads_keeps_the_position_its_field_left(self):
        read = []

        class TestScript(Script):
            attachment = _HeaderSkippingVar()

            def validate_inputs(self, data):
                read.append(data['attachment'].read())

        upload = SimpleUploadedFile('devices.csv', b'name\nedge-1\n')
        form = TestScript().as_form(data={}, files={'attachment': upload})

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(read, [b'edge-1\n'])
        self.assertEqual(form.cleaned_data['attachment'].read(), b'edge-1\n')

    def test_an_upload_the_input_hook_takes_out_of_its_data_keeps_its_position(self):
        class TestScript(Script):
            attachment = _HeaderSkippingVar()

            def validate_inputs(self, data):
                data.pop('attachment').read()

        upload = SimpleUploadedFile('devices.csv', b'name\nedge-1\n')
        form = TestScript().as_form(data={}, files={'attachment': upload})

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['attachment'].read(), b'edge-1\n')

    def test_an_upload_the_input_hook_closes_refuses_the_submission(self):
        class TestScript(Script):
            attachment = FileVar()

            def validate_inputs(self, data):
                with data['attachment'] as upload:
                    upload.read()

        upload = SimpleUploadedFile('devices.csv', b'name\nedge-1\n')
        form = TestScript().as_form(data={}, files={'attachment': upload})

        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors, {'__all__': ['The Script closed an uploaded file during input validation.']})

    def test_a_variable_hiding_the_input_hook_refuses_the_submission(self):
        class TestScript(Script):
            label = StringVar()
            validate_inputs = StringVar(required=False)

        form = TestScript().as_form(data={'label': 'edge'})

        message = (
            'This Script cannot check its inputs because validate_inputs is not a method. Rename that '
            'attribute in its source.'
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors, {'__all__': [message]})

    def test_a_plain_value_hiding_the_input_hook_refuses_the_submission(self):
        class TestScript(Script):
            label = StringVar()
            validate_inputs = None

        form = TestScript().as_form(data={'label': 'edge'})

        message = (
            'This Script cannot check its inputs because validate_inputs is not a method. Rename that '
            'attribute in its source.'
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors, {'__all__': [message]})

    def test_a_callable_variable_hiding_the_input_hook_refuses_the_submission(self):
        class CallableVar(StringVar):
            def __call__(self, data):
                return None

        class TestScript(Script):
            label = StringVar()
            validate_inputs = CallableVar(required=False)

        form = TestScript().as_form(data={'label': 'edge'})

        message = (
            'This Script cannot check its inputs because validate_inputs is not a method. Rename that '
            'attribute in its source.'
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors, {'__all__': [message]})


class ScriptSchedulingFormTestCase(TestCase):
    """The three execution parameters a run carries beyond the commit toggle."""

    class Schedulable(Script):
        pass

    class Unschedulable(Script):
        class Meta:
            scheduling_enabled = False

    class NotifiesOnFailure(Script):
        class Meta:
            notifications_default = JobNotificationChoices.NOTIFICATION_ON_FAILURE

    def test_the_scheduling_fields_render_when_the_author_allows_them(self):
        form = self.Schedulable().as_form()
        self.assertIn('_schedule_at', form.fields)
        self.assertIn('_interval', form.fields)

    def test_the_scheduling_fields_are_absent_when_the_author_forbids_them(self):
        # scheduling_enabled is the author's statement that the script is safe to run
        # unattended, so it is honoured by omitting the fields rather than refusing a value.
        form = self.Unschedulable().as_form()
        self.assertNotIn('_schedule_at', form.fields)
        self.assertNotIn('_interval', form.fields)

    def test_the_fieldset_drops_the_scheduling_fields_too(self):
        # A fieldset naming a field the form does not carry renders nothing and hides the rest
        # of its group, so the layout has to follow the form.
        self.assertEqual(
            self.Unschedulable().get_fieldsets()[-1],
            ('Script Execution Parameters', ('_commit', '_notifications')),
        )

    def test_notifications_stays_available_when_scheduling_is_off(self):
        # It is a property of the run, not of the schedule.
        self.assertIn('_notifications', self.Unschedulable().as_form().fields)

    def test_the_blank_notification_option_names_the_class_default(self):
        form = self.NotifiesOnFailure().as_form()
        blank, *_rest = form.fields['_notifications'].choices
        self.assertEqual(blank[0], '')
        self.assertIn('On failure', str(blank[1]))

    def test_a_past_schedule_is_refused(self):
        form = self.Schedulable().as_form(data={'_schedule_at': local_now() - timedelta(minutes=1)})
        self.assertFalse(form.is_valid())
        self.assertIn('Scheduled time must be in the future.', str(form.errors))

    def test_a_future_schedule_is_accepted(self):
        when = local_now() + timedelta(hours=1)
        form = self.Schedulable().as_form(data={'_schedule_at': when})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['_schedule_at'], when)

    def test_an_interval_without_a_start_schedules_from_now(self):
        form = self.Schedulable().as_form(data={'_interval': 60})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertIsNotNone(form.cleaned_data['_schedule_at'])

    def test_an_omitted_notification_choice_is_left_for_the_run_to_resolve(self):
        # Empty means inherit. Filling it here would record the class default as an explicit choice.
        form = self.NotifiesOnFailure().as_form(data={})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.cleaned_data['_notifications'])

    def test_an_interval_below_one_minute_is_refused(self):
        form = self.Schedulable().as_form(data={'_interval': 0})
        self.assertFalse(form.is_valid())
        self.assertIn('_interval', form.errors)


class ScriptLoggingTestCase(TestCase):
    def test_log_records_the_message_shape(self):
        class TestScript(Script):
            pass

        script = TestScript()
        with self.assertLogs(script.logger, level=logging.DEBUG):
            script.log_info('Something happened')

        self.assertEqual(len(script.messages), 1)
        message = script.messages[0]
        self.assertEqual(message['status'], 'info')
        self.assertEqual(message['message'], 'Something happened')
        self.assertIsNone(message['obj'])
        self.assertIsNone(message['url'])
        self.assertIn('time', message)
        self.assertFalse(script.failed)

    def test_log_records_the_object_and_its_url(self):
        class TestScript(Script):
            pass

        script = TestScript()
        with self.assertLogs(script.logger, level=logging.DEBUG):
            script.log_success('Renamed', obj=_Linkable())

        message = script.messages[0]
        self.assertEqual(message['status'], 'success')
        self.assertEqual(message['obj'], 'Role 7')
        self.assertEqual(message['url'], '/dcim/device-roles/7/')

    def test_log_failure_marks_the_script_failed(self):
        class TestScript(Script):
            pass

        script = TestScript()
        with self.assertLogs(script.logger, level=logging.DEBUG):
            script.log_failure('Broke')

        self.assertTrue(script.failed)

    def test_invalid_level_raises_a_value_error(self):
        class TestScript(Script):
            pass

        with self.assertRaises(ValueError):
            TestScript()._log('Message', level='verbose')

    def test_success_forwards_to_the_system_log_as_info(self):
        class TestScript(Script):
            pass

        script = TestScript()
        with self.assertLogs(script.logger, level=logging.DEBUG) as cm:
            script.log_success('Done')

        self.assertEqual(cm.records[0].levelno, logging.INFO)

    def test_messageless_log_is_not_recorded(self):
        class TestScript(Script):
            pass

        script = TestScript()
        with self.assertNoLogs(script.logger, level=logging.DEBUG):
            script.log_debug()

        self.assertEqual(script.messages, [])


class ScriptExecutionSurfaceTestCase(TestCase):
    def test_run_must_be_overridden(self):
        class TestScript(Script):
            pass

        with self.assertRaises(NotImplementedError):
            TestScript().run(data={}, commit=True)

    def test_get_job_data_shape(self):
        class TestScript(Script):
            pass

        script = TestScript()
        with self.assertLogs(script.logger, level=logging.DEBUG):
            script.log_info('Hello')
        script.output = 'Some output'

        self.assertEqual(
            script.get_job_data(),
            {
                'log': script.messages,
                'output': 'Some output',
            },
        )
