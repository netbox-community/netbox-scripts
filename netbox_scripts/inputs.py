"""The summary of a run's inputs that its Job records."""

import datetime
import decimal

import netaddr
from django import forms
from django.core.files.uploadedfile import UploadedFile
from django.db import models
from django.utils.choices import flatten_choices

from .constants import MAX_INPUT_SUMMARY_ITEMS, MAX_INPUT_SUMMARY_LENGTH
from .scripts.forms import ScriptForm
from .scripts.variables import (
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
)

__all__ = ('summarize_inputs',)

# Recorded by default unless rendered as a password input. Text and custom types are not.
RECORDED_VARIABLES = (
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
)

_UNSUPPORTED = object()


def summarize_inputs(instance, form):
    """Return the JSON-safe summary of a validated run form's inputs, in form order."""
    variables = instance._get_vars()
    fields = []
    for name, field in form.fields.items():
        if name in ScriptForm.base_fields:
            continue
        variable = variables.get(name)
        policy = getattr(variable, 'record_input', None)
        label = str(form[name].label)
        entry = {'name': name, 'label': label if _storable(label) else name}
        fields.append(entry)
        if policy is None:
            # The field decides, so a widget or field class an author swapped in still counts.
            if isinstance(field, forms.CharField) or str(getattr(field.widget, 'input_type', '')).lower() == 'password':
                entry['state'] = 'redacted'
                continue
            if not isinstance(variable, RECORDED_VARIABLES):
                entry['state'] = 'omitted'
                continue
        elif not policy:
            entry['state'] = 'redacted'
            continue
        value = form.cleaned_data.get(name)
        many = isinstance(value, models.QuerySet | list | tuple)
        labels = None
        # Once per field, and never for a model field, whose choices are a query.
        if isinstance(field, forms.ChoiceField) and not isinstance(field, forms.ModelChoiceField):
            labels = {str(key): label for key, label in flatten_choices(field.choices)}
        items = [_represent(item, field, labels) for item in (value[:MAX_INPUT_SUMMARY_ITEMS] if many else [value])]
        recorded = [item for item, _cut in items] if many else items[0][0]
        if any(item is _UNSUPPORTED for item, _cut in items) or not _storable(recorded):
            entry['state'] = 'omitted'
            continue
        entry.update(state='recorded', value=recorded)
        if many and len(value) > MAX_INPUT_SUMMARY_ITEMS:
            entry.update(truncated=True, count=len(value))
        elif any(cut for _item, cut in items):
            entry['truncated'] = True
    return {'version': 1, 'fields': fields}


def _represent(value, field, labels):
    """Return one cleaned value's summary form, or _UNSUPPORTED, and whether its text was cut."""
    if value is None:
        return None, False
    if isinstance(field, forms.FileField):
        # Only an upload's metadata, never what a custom field made of its content.
        if not isinstance(value, UploadedFile):
            return _UNSUPPORTED, False
        name, cut = _text(value.name)
        return {'name': name, 'size': value.size}, cut
    if isinstance(value, int):
        return value, False
    if isinstance(value, decimal.Decimal):
        return _text(str(value))
    if isinstance(value, netaddr.IPAddress | netaddr.IPNetwork):
        return str(value), False
    if isinstance(value, datetime.date):
        return value.isoformat(), False
    if isinstance(value, models.Model):
        display, cut = _text(str(value))
        return {'object_type': value._meta.label_lower, 'id': value.pk, 'display': display}, cut
    if isinstance(value, str) and labels is not None:
        if not value:
            return None, False
        label, cut = _text(str(labels.get(value, value)))
        return {'value': value, 'label': label}, cut
    if isinstance(value, str):
        return _text(value)
    return _UNSUPPORTED, False


def _storable(value):
    """Return whether PostgreSQL's JSON storage accepts every text in a summary value."""
    if isinstance(value, dict):
        return all(_storable(item) for item in value.values())
    if isinstance(value, list):
        return all(_storable(item) for item in value)
    if not isinstance(value, str):
        return True
    # jsonb stores no NUL character, and a lone surrogate, which a JSON escape can submit, cannot be encoded.
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return '\x00' not in value


def _text(value):
    """Return text cut to MAX_INPUT_SUMMARY_LENGTH characters and whether it was cut."""
    return value[:MAX_INPUT_SUMMARY_LENGTH], len(value) > MAX_INPUT_SUMMARY_LENGTH
