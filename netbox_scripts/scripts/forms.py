from django import forms
from django.core.exceptions import NON_FIELD_ERRORS
from django.core.files.uploadedfile import UploadedFile
from django.utils.translation import gettext_lazy as _

from core.choices import JobIntervalChoices, JobNotificationChoices
from utilities.datetime import local_now
from utilities.forms.widgets import DateTimePicker, NumberWithOptions

from .variables import ScriptVariable

__all__ = ('ScriptForm',)


class ScriptForm(forms.Form):
    """
    Base form for executing a Script.

    The script's variable fields are added dynamically by BaseScript.as_form(). The two
    scheduling fields are dropped when the class declares scheduling_enabled = False, so a
    script its author considers unsafe to run unattended never offers them.
    """

    # Labels and help text are deliberately kept identical to the wording operators
    # already know from existing script runs
    _commit = forms.BooleanField(
        required=False,
        initial=True,
        label=_('Commit changes'),
        help_text=_('Commit changes to the database (uncheck for a dry-run)'),
    )
    _schedule_at = forms.DateTimeField(
        required=False,
        widget=DateTimePicker(),
        label=_('Schedule at'),
        help_text=_('Schedule execution of script to a set time'),
    )
    _interval = forms.IntegerField(
        required=False,
        min_value=1,
        widget=NumberWithOptions(options=JobIntervalChoices),
        label=_('Recurs every'),
        help_text=_('Interval at which this script is re-run (in minutes)'),
    )
    _notifications = forms.ChoiceField(
        required=False,
        # Blank is a real answer: only it lets a later change to the policy reach a live recurrence.
        choices=(('', _('Follow the Script')), *JobNotificationChoices),
        label=_('Notifications'),
        help_text=_('When to notify the user of job completion. Leave empty to follow the Script.'),
    )

    # Removed as a pair, because a recurrence is meaningless without a start time
    SCHEDULING_FIELDS = ('_schedule_at', '_interval')

    def __init__(self, *args, script, scheduling_enabled=True, notifications_default=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.script = script

        if notifications_default:
            # Named rather than preselected, because preselecting it submits it as an explicit choice.
            policy = dict(JobNotificationChoices).get(notifications_default, notifications_default)
            self.fields['_notifications'].choices = (
                ('', _('Follow the Script ({policy})').format(policy=policy)),
                *JobNotificationChoices,
            )

        if not scheduling_enabled:
            for name in self.SCHEDULING_FIELDS:
                self.fields.pop(name)
            return

        # The server's clock is not necessarily the operator's, and a time typed against the
        # wrong one is rejected as being in the past with no clue why. Composed per instance
        # rather than on the field, whose help text is evaluated once at import.
        schedule = self.fields['_schedule_at']
        clock_hint = _(' (current time: <strong>{now}</strong>)').format(
            now=local_now().strftime('%Y-%m-%d %H:%M:%S %Z')
        )
        schedule.help_text = f'{schedule.help_text}{clock_hint}'

    def formatted_errors(self):
        """Return plain text errors for the command line and migration warnings."""
        messages = []
        for field, errors in self.errors.items():
            message = ', '.join(errors)
            messages.append(message if field == NON_FIELD_ERRORS else f'{field}: {message}')
        return messages

    def clean(self):
        """
        Validate scheduling settings before passing the cleaned variables to the Script.

        A recurrence with no start time is anchored to now. An unsubmitted notification choice
        stays empty, which the run reads as inherit.
        """
        cleaned = super().clean()

        start = cleaned.get('_schedule_at')
        if start and start < local_now():
            # Scoped to the field, so the message renders beside the input the operator has to
            # correct rather than at the top of a form that may be long.
            raise forms.ValidationError({'_schedule_at': _('Scheduled time must be in the future.')})

        # Submitting an interval alone means "from now", which is the only reading that does
        # not silently discard the recurrence.
        if cleaned.get('_interval') and start is None:
            cleaned['_schedule_at'] = local_now()

        if not self.errors:
            hook = self.script.validate_inputs
            # A variable of this name in an older revision, or a plain value, hides the method.
            if isinstance(hook, ScriptVariable) or not callable(hook):
                raise forms.ValidationError(
                    _(
                        'This Script cannot check its inputs because validate_inputs is not a method. Rename that '
                        'attribute in its source.'
                    )
                )
            # The base form's own fields are the execution parameters, never part of run()'s data.
            data = {name: value for name, value in cleaned.items() if name not in ScriptForm.declared_fields}
            # Keep the original uploads even if the hook removes a key from its copy of the data.
            positions = [(value, value.tell()) for value in data.values() if isinstance(value, UploadedFile)]
            hook(data)
            for upload, position in positions:
                if upload.closed:
                    raise forms.ValidationError(_('The Script closed an uploaded file during input validation.'))
                upload.seek(position)

        return cleaned
