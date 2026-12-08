import json
import uuid
from unittest.mock import Mock, patch

from django import forms
from django.core.files.uploadedfile import SimpleUploadedFile
from django.template.defaultfilters import filesizeformat
from django.test import TestCase
from django.utils.choices import flatten_choices
from django.utils.functional import lazy
from django.utils.translation import gettext_lazy

from core.models import Job
from extras.models import Tag
from netbox_scripts.constants import MAX_INPUT_SUMMARY_ITEMS, MAX_INPUT_SUMMARY_LENGTH
from netbox_scripts.execution.inputs import format_input_summary, summarize_inputs
from netbox_scripts.scripts import (
    BooleanVar,
    ChoiceVar,
    DateTimeVar,
    DateVar,
    DecimalVar,
    FileVar,
    IntegerVar,
    IPAddressVar,
    IPAddressWithMaskVar,
    IPNetworkVar,
    MultiChoiceVar,
    MultiObjectVar,
    ObjectVar,
    Script,
    ScriptVariable,
    StringVar,
    TextVar,
)

PROTOCOLS = (('ssh', 'SSH'), ('telnet', 'Telnet'))


class EveryType(Script):
    count = IntegerVar()
    spare = IntegerVar(required=False)
    ratio = DecimalVar()
    enabled = BooleanVar()
    day = DateVar()
    start = DateTimeVar()
    host = IPAddressVar()
    interface = IPAddressWithMaskVar()
    network = IPNetworkVar()
    protocol = ChoiceVar(choices=PROTOCOLS)
    fallback = ChoiceVar(choices=PROTOCOLS, required=False)
    region = ChoiceVar(choices=(('Europe', (('fra', 'Frankfurt'),)),))
    level = ChoiceVar(choices=((1, 'High'), (2, 'Low')))
    lazy = ChoiceVar(choices=(('a', gettext_lazy('Lazy choice')),), label=gettext_lazy('Lazy field'))
    allowed = MultiChoiceVar(choices=PROTOCOLS)
    tag = ObjectVar(model=Tag)
    tags = MultiObjectVar(model=Tag)
    nullable = MultiObjectVar(model=Tag, null_option='None', required=False)
    inventory = FileVar()
    token = StringVar()


class InputSummaryTestCase(TestCase):
    """What a run's Job records of each input, under its variable's recording option."""

    @classmethod
    def setUpTestData(cls):
        cls.alpha = Tag.objects.create(name='Alpha', slug='alpha')
        cls.beta = Tag.objects.create(name='Beta', slug='beta')

    def validated(self, script_class, data, files=None):
        """Return a Script instance and its run form, validated with the given values."""
        instance = script_class()
        form = instance.as_form(data, files)
        self.assertTrue(form.is_valid(), form.errors)
        return instance, form

    def summarize(self, script_class, data, files=None):
        """Return the summary of a Script's run form, validated with the given values."""
        return summarize_inputs(*self.validated(script_class, data, files))

    def every_type_values(self):
        """Return one value for each of EveryType's variables, as form data and files."""
        data = {
            'count': '0',
            'ratio': '0.50',
            'day': '2026-11-26',
            'start': '2026-11-26 10:30:00',
            'host': '192.0.2.1',
            'interface': '192.0.2.1/24',
            'network': '192.0.2.0/24',
            'protocol': 'ssh',
            'region': 'fra',
            'level': '1',
            'lazy': 'a',
            'allowed': ['ssh', 'telnet'],
            'tag': self.alpha.pk,
            'tags': [self.alpha.pk, self.beta.pk],
            'nullable': ['null', self.alpha.pk],
            'token': 's3cret',
        }
        return data, {'inventory': SimpleUploadedFile('devices.csv', b'name\nleaf-01\n')}

    def every_type(self):
        """Return the summary of EveryType's run form."""
        return self.summarize(EveryType, *self.every_type_values())

    @staticmethod
    def entries(summary):
        """Return a summary's entries by name."""
        return {entry['name']: entry for entry in summary['fields']}

    def test_numbers_and_booleans_keep_zero_and_false(self):
        entries = self.entries(self.every_type())

        self.assertEqual(entries['count']['value'], 0)
        self.assertEqual(entries['spare'], {'name': 'spare', 'label': 'Spare', 'state': 'recorded', 'value': None})
        self.assertEqual(entries['ratio']['value'], '0.50')
        self.assertIs(entries['enabled']['value'], False)

    def test_dates_and_addresses_are_canonical_strings(self):
        entries = self.entries(self.every_type())

        self.assertEqual(entries['day']['value'], '2026-11-26')
        self.assertEqual(entries['start']['value'], '2026-11-26T10:30:00+00:00')
        self.assertEqual(entries['host']['value'], '192.0.2.1')
        self.assertEqual(entries['interface']['value'], '192.0.2.1/24')
        self.assertEqual(entries['network']['value'], '192.0.2.0/24')

    def test_a_choice_keeps_its_value_and_label(self):
        entries = self.entries(self.every_type())

        self.assertEqual(entries['protocol']['value'], {'value': 'ssh', 'label': 'SSH'})
        self.assertIsNone(entries['fallback']['value'])
        self.assertEqual(entries['region']['value'], {'value': 'fra', 'label': 'Frankfurt'})
        self.assertEqual(entries['level']['value'], {'value': '1', 'label': 'High'})
        self.assertEqual(
            entries['allowed']['value'],
            [{'value': 'ssh', 'label': 'SSH'}, {'value': 'telnet', 'label': 'Telnet'}],
        )
        self.assertEqual(
            entries['lazy'],
            {
                'name': 'lazy',
                'label': 'Lazy field',
                'state': 'recorded',
                'value': {'value': 'a', 'label': 'Lazy choice'},
            },
        )
        self.assertIs(type(entries['lazy']['label']), str)
        self.assertIs(type(entries['lazy']['value']['label']), str)

    def test_an_object_keeps_its_type_id_and_display_name(self):
        entries = self.entries(self.every_type())

        self.assertEqual(
            entries['tag'],
            {
                'name': 'tag',
                'label': 'Tag',
                'state': 'recorded',
                'value': {'object_type': 'extras.tag', 'id': self.alpha.pk, 'display': 'Alpha'},
            },
        )
        self.assertEqual(
            entries['tags']['value'],
            [
                {'object_type': 'extras.tag', 'id': self.alpha.pk, 'display': 'Alpha'},
                {'object_type': 'extras.tag', 'id': self.beta.pk, 'display': 'Beta'},
            ],
        )
        self.assertEqual(
            entries['nullable']['value'],
            [None, {'object_type': 'extras.tag', 'id': self.alpha.pk, 'display': 'Alpha'}],
        )

    def test_a_file_keeps_its_name_and_size_only(self):
        class DecodedFileField(forms.FileField):
            convert = staticmethod(bytes.decode)

            def clean(self, data, initial=None):
                upload = super().clean(data, initial)
                return self.convert(upload.read()) if upload else upload

        class NumberFileField(DecodedFileField):
            convert = staticmethod(int)

        class FlagFileField(DecodedFileField):
            convert = staticmethod(bool)

        class DecodedFileVar(FileVar):
            form_field = DecodedFileField

        class NumberFileVar(FileVar):
            form_field = NumberFileField

        class FlagFileVar(FileVar):
            form_field = FlagFileField

        class Decoding(Script):
            decoded = DecodedFileVar()
            kept = DecodedFileVar(record_input=True)
            number = NumberFileVar(record_input=True)
            flag = FlagFileVar()

        summary = self.every_type()
        decoding = self.summarize(
            Decoding,
            {},
            {
                'decoded': SimpleUploadedFile('first.txt', b'secret-content'),
                'kept': SimpleUploadedFile('second.txt', b'secret-content'),
                'number': SimpleUploadedFile('third.txt', b'4242'),
                'flag': SimpleUploadedFile('fourth.txt', b'1'),
            },
        )

        self.assertEqual(self.entries(summary)['inventory']['value'], {'name': 'devices.csv', 'size': 13})
        self.assertEqual(
            decoding['fields'],
            [
                {'name': 'decoded', 'label': 'Decoded', 'state': 'omitted'},
                {'name': 'kept', 'label': 'Kept', 'state': 'omitted'},
                {'name': 'number', 'label': 'Number', 'state': 'omitted'},
                {'name': 'flag', 'label': 'Flag', 'state': 'omitted'},
            ],
        )
        self.assertNotIn('leaf-01', json.dumps(summary))
        self.assertNotIn('secret-content', json.dumps(decoding))
        self.assertNotIn('4242', json.dumps(decoding))

    def test_text_is_redacted_unless_its_variable_records_it(self):
        class CountAsText(IntegerVar):
            form_field = forms.CharField

        class Credentials(Script):
            token = StringVar()
            notes = TextVar()
            code = CountAsText()
            hostname = StringVar(record_input=True)

        summary = self.summarize(
            Credentials,
            {'token': 's3cret', 'notes': 'private', 'code': 'also-private', 'hostname': 'leaf-01'},
        )

        self.assertEqual(
            summary['fields'],
            [
                {'name': 'token', 'label': 'Token', 'state': 'redacted'},
                {'name': 'notes', 'label': 'Notes', 'state': 'redacted'},
                {'name': 'code', 'label': 'Code', 'state': 'redacted'},
                {'name': 'hostname', 'label': 'Hostname', 'state': 'recorded', 'value': 'leaf-01'},
            ],
        )
        for secret in ('s3cret', 'private', 'also-private'):
            self.assertNotIn(secret, json.dumps(summary))

    def test_record_input_false_redacts_any_type(self):
        class Withheld(Script):
            tag = ObjectVar(model=Tag, record_input=False)
            count = IntegerVar(record_input=False)

        summary = self.summarize(Withheld, {'tag': self.alpha.pk, 'count': '3'})

        self.assertEqual(
            summary['fields'],
            [
                {'name': 'tag', 'label': 'Tag', 'state': 'redacted'},
                {'name': 'count', 'label': 'Count', 'state': 'redacted'},
            ],
        )

    def test_a_password_input_is_redacted_by_default(self):
        class SecretInput(forms.TextInput):
            input_type = 'password'

        class Pins(Script):
            pin = IntegerVar(widget=forms.PasswordInput)
            recorded_pin = IntegerVar(widget=forms.PasswordInput, record_input=True)
            typed_pin = IntegerVar(widget=forms.TextInput(attrs={'type': 'password'}))
            upper_pin = IntegerVar(widget=forms.TextInput(attrs={'type': 'PASSWORD'}))
            mixed_pin = IntegerVar(widget=forms.TextInput(attrs={'type': 'Password'}))
            secret_pin = IntegerVar(widget=SecretInput)
            code = IntegerVar()

            def as_form(self, *args, **kwargs):
                form = super().as_form(*args, **kwargs)
                form.fields['code'].widget = forms.PasswordInput()
                return form

        summary = self.summarize(
            Pins,
            {
                'pin': '1234',
                'recorded_pin': '1234',
                'typed_pin': '1234',
                'upper_pin': '1234',
                'mixed_pin': '1234',
                'secret_pin': '1234',
                'code': '1234',
            },
        )

        self.assertEqual(
            summary['fields'],
            [
                {'name': 'pin', 'label': 'Pin', 'state': 'redacted'},
                {'name': 'recorded_pin', 'label': 'Recorded pin', 'state': 'recorded', 'value': 1234},
                {'name': 'typed_pin', 'label': 'Typed pin', 'state': 'redacted'},
                {'name': 'upper_pin', 'label': 'Upper pin', 'state': 'redacted'},
                {'name': 'mixed_pin', 'label': 'Mixed pin', 'state': 'redacted'},
                {'name': 'secret_pin', 'label': 'Secret pin', 'state': 'redacted'},
                {'name': 'code', 'label': 'Code', 'state': 'redacted'},
            ],
        )

    def test_a_custom_variable_type_is_omitted_unless_it_records(self):
        class PortVar(ScriptVariable):
            form_field = forms.IntegerField

        class MappingVar(ScriptVariable):
            form_field = forms.JSONField

        class Custom(Script):
            port = PortVar()
            recorded_port = PortVar(record_input=True)
            mapping = MappingVar(record_input=True)

        summary = self.summarize(Custom, {'port': '22', 'recorded_port': '22', 'mapping': '{"a": 1}'})

        self.assertEqual(
            summary['fields'],
            [
                {'name': 'port', 'label': 'Port', 'state': 'omitted'},
                {'name': 'recorded_port', 'label': 'Recorded port', 'state': 'recorded', 'value': 22},
                {'name': 'mapping', 'label': 'Mapping', 'state': 'omitted'},
            ],
        )

    def test_long_text_and_large_selections_are_cut_and_marked(self):
        Tag.objects.bulk_create(
            Tag(name=f'Bulk {index:03}', slug=f'bulk-{index:03}') for index in range(MAX_INPUT_SUMMARY_ITEMS + 1)
        )

        class Bulk(Script):
            note = StringVar(record_input=True, max_length=1000)
            short = StringVar(record_input=True)
            amount = DecimalVar()
            tags = MultiObjectVar(model=Tag)

        amount = '1.' + '0' * MAX_INPUT_SUMMARY_LENGTH
        selection = list(Tag.objects.filter(slug__startswith='bulk-').values_list('pk', flat=True))
        instance, form = self.validated(
            Bulk,
            {'note': 'x' * (MAX_INPUT_SUMMARY_LENGTH + 1), 'short': 'ok', 'amount': amount, 'tags': selection},
        )
        entries = self.entries(summarize_inputs(instance, form))

        self.assertEqual(entries['note']['value'], 'x' * MAX_INPUT_SUMMARY_LENGTH)
        self.assertIs(entries['note']['truncated'], True)
        self.assertNotIn('count', entries['note'])
        self.assertNotIn('truncated', entries['short'])
        self.assertEqual(entries['amount']['value'], amount[:MAX_INPUT_SUMMARY_LENGTH])
        self.assertIs(entries['amount']['truncated'], True)
        self.assertEqual(str(form.cleaned_data['amount']), amount)
        self.assertEqual(len(entries['tags']['value']), MAX_INPUT_SUMMARY_ITEMS)
        self.assertIs(entries['tags']['truncated'], True)
        self.assertEqual(entries['tags']['count'], MAX_INPUT_SUMMARY_ITEMS + 1)

    def test_entries_follow_the_declared_order_with_their_labels(self):
        class Ordered(Script):
            class Meta:
                field_order = ('second', 'first')

            first = IntegerVar(label='First value')
            second = IntegerVar()

        summary = self.summarize(Ordered, {'first': '1', 'second': '2'})

        self.assertEqual(
            [(entry['name'], entry['label']) for entry in summary['fields']],
            [('second', 'Second'), ('first', 'First value')],
        )
        self.assertEqual(summary['version'], 1)

    def test_a_selection_is_summarized_without_a_query(self):
        instance, form = self.validated(EveryType, *self.every_type_values())

        with self.assertNumQueries(0):
            summarize_inputs(instance, form)

    def test_the_summary_survives_a_json_round_trip(self):
        summary = self.every_type()

        self.assertEqual(json.loads(json.dumps(summary)), summary)

    def test_the_summary_follows_the_form_a_script_builds(self):
        class Overridden(Script):
            kept = IntegerVar()
            dropped = IntegerVar(required=False)

            def as_form(self, *args, **kwargs):
                form = super().as_form(*args, **kwargs)
                del form.fields['dropped']
                form.fields['extra'] = forms.IntegerField()
                return form

        summary = self.summarize(Overridden, {'kept': '1', 'extra': '2'})

        self.assertEqual(
            summary['fields'],
            [
                {'name': 'kept', 'label': 'Kept', 'state': 'recorded', 'value': 1},
                {'name': 'extra', 'label': 'Extra', 'state': 'omitted'},
            ],
        )

    def test_text_the_database_cannot_store_is_omitted(self):
        class RawTextField(forms.CharField):
            def clean(self, value):
                return value

        class RawTextVar(ScriptVariable):
            form_field = RawTextField

        class Unstorable(Script):
            note = StringVar(record_input=True)
            raw = RawTextVar(record_input=True)
            null_key = ChoiceVar(choices=(('\x00', 'Null key'),))
            surrogate_key = ChoiceVar(choices=(('\ud800', 'Surrogate key'),))
            surrogate_label = ChoiceVar(choices=(('a', '\ud800'),))
            labelled = IntegerVar(label='\ud800')

        summary = self.summarize(
            Unstorable,
            {
                'note': '\ud800',
                'raw': 'a\x00b',
                'null_key': '\x00',
                'surrogate_key': '\ud800',
                'surrogate_label': 'a',
                'labelled': '3',
            },
        )
        job = Job.objects.create(name='Summary', job_id=uuid.uuid4(), data={'input_summary': summary})
        job.refresh_from_db()

        self.assertEqual(
            job.data['input_summary']['fields'],
            [
                {'name': 'note', 'label': 'Note', 'state': 'omitted'},
                {'name': 'raw', 'label': 'Raw', 'state': 'omitted'},
                {'name': 'null_key', 'label': 'Null key', 'state': 'omitted'},
                {'name': 'surrogate_key', 'label': 'Surrogate key', 'state': 'omitted'},
                {'name': 'surrogate_label', 'label': 'Surrogate label', 'state': 'omitted'},
                {'name': 'labelled', 'label': 'labelled', 'state': 'recorded', 'value': 3},
            ],
        )

    def test_a_choice_field_builds_its_labels_once(self):
        class Access(Script):
            allowed = MultiChoiceVar(choices=PROTOCOLS)

        instance, form = self.validated(Access, {'allowed': ['ssh', 'telnet']})

        with patch('netbox_scripts.execution.inputs.flatten_choices', wraps=flatten_choices) as flattened:
            summarize_inputs(instance, form)

        self.assertEqual(flattened.call_count, 1)

    def test_only_the_selected_choice_labels_are_evaluated(self):
        render = Mock(side_effect=str)

        class Many(Script):
            allowed = MultiChoiceVar(
                choices=[(str(index), lazy(render, str)(f'Choice {index}')) for index in range(100)]
            )

        instance, form = self.validated(Many, {'allowed': ['1', '2']})
        render.reset_mock()

        summary = summarize_inputs(instance, form)

        self.assertEqual(render.call_count, 2)
        self.assertEqual(
            summary['fields'][0]['value'],
            [{'value': '1', 'label': 'Choice 1'}, {'value': '2', 'label': 'Choice 2'}],
        )

    def test_a_recorded_summary_reads_as_labelled_text(self):
        alpha, beta = self.alpha.pk, self.beta.pk

        rows = format_input_summary(self.every_type())['rows']

        self.assertEqual(
            [(row['label'], row['text']) for row in rows],
            [
                ('Count', '0'),
                ('Spare', 'None'),
                ('Ratio', '0.50'),
                ('Enabled', 'No'),
                ('Day', '2026-11-26'),
                ('Start', '2026-11-26T10:30:00+00:00'),
                ('Host', '192.0.2.1'),
                ('Interface', '192.0.2.1/24'),
                ('Network', '192.0.2.0/24'),
                ('Protocol', 'SSH'),
                ('Fallback', 'None'),
                ('Region', 'Frankfurt'),
                ('Level', 'High'),
                ('Lazy field', 'Lazy choice'),
                ('Allowed', 'SSH, Telnet'),
                ('Tag', f'Alpha (extras.tag:{alpha})'),
                ('Tags', f'Alpha (extras.tag:{alpha}), Beta (extras.tag:{beta})'),
                ('Nullable', f'None, Alpha (extras.tag:{alpha})'),
                ('Inventory', f'devices.csv ({filesizeformat(13)})'),
                ('Token', 'Redacted'),
            ],
        )

    def test_redacted_and_omitted_entries_show_only_their_state(self):
        summary = {
            'version': 1,
            'fields': [
                {'name': 'token', 'label': 'Token', 'state': 'redacted', 'value': 's3cret'},
                {'name': 'shape', 'label': '', 'state': 'omitted', 'value': 'square'},
            ],
        }

        rows = format_input_summary(summary)['rows']

        self.assertEqual(
            [(row['label'], row['recorded'], row['text'], row['muted']) for row in rows],
            [('Token', False, 'Redacted', True), ('shape', False, 'Omitted', True)],
        )

    def test_an_empty_value_reads_as_none(self):
        values = (None, '', [], 0, False)
        summary = {
            'version': 1,
            'fields': [{'name': 'value', 'label': 'Value', 'state': 'recorded', 'value': value} for value in values],
        }

        rows = format_input_summary(summary)['rows']

        self.assertEqual(
            [(row['text'], row['muted'], row['recorded']) for row in rows],
            [('None', True, True), ('None', True, True), ('None', True, True), ('0', False, True), ('No', False, True)],
        )

    def test_a_truncated_entry_says_so(self):
        summary = {
            'version': 1,
            'fields': [
                {'name': 'note', 'label': 'Note', 'state': 'recorded', 'value': 'Cut', 'truncated': True},
                {
                    'name': 'tags',
                    'label': 'Tags',
                    'state': 'recorded',
                    'value': ['a', 'b'],
                    'truncated': True,
                    'count': 250,
                },
                {'name': 'site', 'label': 'Site', 'state': 'recorded', 'value': 'Whole'},
            ],
        }

        rows = format_input_summary(summary)['rows']

        self.assertEqual(
            [row['note'] for row in rows],
            ['Truncated when the run was queued.', 'The first 2 of 250 items.', ''],
        )

    def test_a_summary_it_cannot_show_says_why(self):
        unreadable = 'These inputs were recorded in a format this version cannot show.'
        for case, summary, message in (
            ('missing', None, 'Inputs were not recorded for this run.'),
            ('empty', {'version': 1, 'fields': []}, 'This run had no inputs.'),
            ('newer', {'version': 2, 'fields': []}, unreadable),
            ('not-a-mapping', [], unreadable),
            ('fields-not-a-list', {'version': 1, 'fields': 'site'}, unreadable),
            ('entry-not-a-mapping', {'version': 1, 'fields': [None]}, unreadable),
        ):
            with self.subTest(case=case):
                self.assertEqual(format_input_summary(summary), {'message': message, 'rows': []})

    def test_an_unknown_value_reads_as_its_text(self):
        for case, value in (
            ('float', 1.5),
            ('unknown-mapping', {'shape': 'square'}),
            ('vast-size', {'name': 'devices.csv', 'size': 10**400}),
            ('infinite-size', {'name': 'devices.csv', 'size': float('inf')}),
        ):
            with self.subTest(case=case):
                summary = {
                    'version': 1,
                    'fields': [{'name': 'value', 'label': 'Value', 'state': 'recorded', 'value': value}],
                }

                self.assertEqual(format_input_summary(summary)['rows'][0]['text'], str(value))
