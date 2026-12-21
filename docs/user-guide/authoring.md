# Authoring Scripts

Write Python classes to automate tasks in NetBox. This page covers the plugin's
authoring API and how Projects discover and publish Scripts. See
[Uploading](../administration/uploading.md) to add source and [Execution](execution.md) to run it.

## A minimal Script

Import the authoring API from `netbox_scripts` and subclass `Script`:

```python
from netbox_scripts import Script, StringVar


class PreviewName(Script):
    class Meta:
        name = 'Preview a name'
        description = 'Shows a proposed device name without changing anything'

    proposed_name = StringVar(max_length=64)

    def run(self, data, commit):
        self.log_info(f'Proposed name: {data["proposed_name"]}')
        return data['proposed_name']
```

Define `run(self, data, commit)` to perform the work. For UI, REST and
`runcustomscript` runs, `data` contains cleaned form values keyed by variable
name. Event Rules pass their action payload without Script form validation.
See [Event Rules](../administration/event-rules.md#what-the-script-receives).

`commit` indicates whether database changes should persist. `False` means a dry
run. The value returned from `run()` becomes the output.

Use `BaseScript` for shared helper classes that should not appear as runnable
Scripts.

## Variables

Variables become form fields. For form-based runs, their cleaned values reach
`run()` through `data`. All types accept `label`, `description`, `default`,
`required`, `widget` and `record_input`. Variables are required by default
unless noted below.

| Class | Purpose | Type-specific arguments |
|---|---|---|
| `StringVar` | Character string. | `min_length`, `max_length`, `regex` |
| `TextVar` | Multi-line text. | |
| `IntegerVar` | Integer. | `min_value`, `max_value` |
| `DecimalVar` | Decimal number. | `min_value`, `max_value`, `max_digits`, `decimal_places` |
| `BooleanVar` | Checkbox, never required. | |
| `ChoiceVar` | One of several static choices. | `choices` |
| `MultiChoiceVar` | Several static choices. | `choices` |
| `ObjectVar` | One NetBox object. | `model`, `query_params`, `context`, `null_option`, `selector`, `quick_add` |
| `MultiObjectVar` | Multiple NetBox objects. | Same as `ObjectVar`. |
| `FileVar` | Uploaded file. | |
| `IPAddressVar` | IPv4 or IPv6 address without a mask. | |
| `IPAddressWithMaskVar` | IPv4 or IPv6 address with a mask. | |
| `IPNetworkVar` | IPv4 or IPv6 prefix. | `min_prefix_length`, `max_prefix_length` |
| `DateVar` | Date. | |
| `DateTimeVar` | Date and time. | |

Subclass `ScriptVariable` to create a custom variable type.

**Queued runs support only uploads that Django keeps in memory.** The run form
and REST endpoint reject disk-backed uploads before creating a Job. Django chooses
storage using the whole request size and `FILE_UPLOAD_MAX_MEMORY_SIZE`, so several
files or large fields can put even a small file on disk.

**Recurring runs cannot carry uploads.** Later occurrences would receive a file
an earlier occurrence may have read or closed. The request is rejected before a
Job is created. Use a one-shot run instead. An optional `FileVar` left empty does
not prevent recurrence.

### Recorded inputs

A run's Job keeps a summary of its inputs. `record_input` sets what the summary
keeps of a variable:

| `record_input` | The summary keeps |
|---|---|
| Not set | The type's default, below. |
| `True` | The value, in its summary form. A file still keeps only its name and size. |
| `False` | The variable's name, marked redacted. |

By default, `StringVar`, `TextVar` and any variable rendered with a password
input are redacted, so a credential typed into a form is not kept unless its
author records it. The rendered widget decides, including one a custom field
or the Script's own form sets. A subclass of a built-in type follows that
type's default. Any other variable type is redacted when it takes text and
omitted otherwise, unless its declaration sets `record_input`. The other
built-in types keep their value: an object as its type, ID and name when the
run was queued, a choice with its label, a file as its name and size, and
numbers, dates and addresses in their validated form. Anyone who can view the
Job can read the summary. See [Recorded inputs](execution.md#recorded-inputs).

## Object selection

Use `ObjectVar` to select one NetBox object and `MultiObjectVar` to select
several. The form submits object IDs. For form-based runs, `data` contains a
model instance for `ObjectVar` and a queryset of instances for `MultiObjectVar`.

### Selection helpers

This Script takes an optional prefix and logs its description:

```python
from ipam.models import Prefix
from netbox_scripts import ObjectVar, Script


class InspectPrefix(Script):
    prefix = ObjectVar(
        model=Prefix,
        required=False,
        selector=True,
        quick_add=True,
    )

    def run(self, data, commit):
        prefix = data['prefix']
        if prefix is None:
            self.log_info('No prefix selected.')
            return
        self.log_info(prefix.description or 'No description.', obj=prefix)
```

`required=False` allows an empty selection, which reaches `run()` as `None`.

- `selector=True` adds an **Open selector** button beside the field, which
  opens a dialog for searching and filtering prefixes.
- `quick_add=True` adds a **Quick add** button, which opens the prefix creation
  form and selects the new prefix once it is saved. The prefix is saved
  immediately, before the Script runs, so a
  [dry run](execution.md#commit-and-dry-run) does not remove it.

### Dependent selections and labels

Use `query_params` to filter the dropdown's results. Prefix a variable name with
`$` to use its current value. Here, the dropdown offers physical interfaces at
the selected site:

```python
from dcim.models import Interface, Site
from netbox_scripts import AbortScript, MultiObjectVar, ObjectVar, Script


class InspectInterfaces(Script):
    site = ObjectVar(model=Site)
    interfaces = MultiObjectVar(
        model=Interface,
        query_params={'site_id': '$site', 'kind': 'physical'},
        context={'parent': 'device'},
        required=False,
    )

    def run(self, data, commit):
        site = data['site']
        for interface in data['interfaces']:
            if interface.device.site_id != site.pk:
                raise AbortScript(f'{interface.device} {interface} is not at {site}.')
        for interface in data['interfaces']:
            self.log_info(f'Selected {interface.device} {interface}', obj=interface)
```

`site_id` and `kind` are Interface API filters. `$site` supplies the selected
site's ID. Until a site is selected, the dropdown offers every physical
interface the user can view.

`context` maps parts of each option to fields of the brief REST API response
the dropdown loads. Here `parent` reads the `device` field of
`/api/dcim/interfaces/?brief=true`, so each option names its device beside the
interface. `context` can name only fields that response includes. Keep the
`value` mapping at its default, `id`, because the form validates submitted
values as object IDs.

To show each prefix's description as its main label, add
`context={'label': 'description', 'description': 'prefix'}` to the first
example's `prefix` variable. The brief Prefix response includes both fields. A
prefix without a description then shows a blank label. A prefilled prefix, or
one chosen through the selector or **Quick add**, shows its usual label until
the dropdown next loads it.

These filters and labels only shape the dropdown. The form accepts any interface
the user can view, so the example checks every interface's site before acting on
any. With `required=False`, an empty selection reaches `run()` as an empty
queryset.

[`validate_inputs()`](#validating-inputs) can make the same check while the user
is still on the form, before the run is queued. Keep the check in `run()` as
well, since Event Rule runs skip the hook.

The advanced selector does not follow `$` references, so this example leaves it
off the dependent field.

### Permissions

The dropdown's API lookups and the advanced selector respect the user's view
permissions. These examples need `ipam.view_prefix`, `dcim.view_site` and
`dcim.view_interface`. Creating a prefix through **Quick add** also needs
`ipam.add_prefix`, and the new prefix must satisfy that permission's
constraints. These permissions are separate from
[permission to run the Script](../administration/permissions.md#script).

The run form and REST endpoint accept only objects the user can view, applying
the constraints of their view permissions. A Run link cannot preselect an object
the user cannot view, and submitting one fails validation without creating a
Job. `runcustomscript` and Event Rules do not check view permission on their
inputs.

View permission does not authorize a change. Check the required permission in
`run()` and pass the selected object. For example, before changing a prefix, use
`self.request.user.has_perm('ipam.change_prefix', prefix)`. Without the object,
a permission limited to other prefixes still passes.

### Prefill from a URL

Add a variable's name and an object ID to the Script's **Run** URL as a query
parameter. This link opens the first example's form with prefix 34 selected:

```text
https://netbox.example.com/plugins/netbox-scripts/scripts/12/run/?prefix=34
```

Replace `12` with the Script's ID and `34` with the prefix's ID.

For `MultiObjectVar` and `MultiChoiceVar`, repeat the parameter for each value.
This link preselects site 7 and interfaces 1 and 2 in the `InspectInterfaces`
example:

```text
https://netbox.example.com/plugins/netbox-scripts/scripts/13/run/?site=7&interfaces=1&interfaces=2
```

Replace the Script and object IDs with your own. These links only fill in the
form. The Script runs once the form is submitted.

## Meta attributes

Use the inner `Meta` class for presentation and execution defaults.

| Attribute | Default | Purpose |
|---|---|---|
| `name` | Class name | Display name, up to 255 characters. |
| `description` | Empty | Description shown in the UI, with no length limit. |
| `field_order` | None | Places listed variables first. Others keep their declaration order. |
| `fieldsets` | None | Groups variables into named form sections instead of one default group. |
| `commit_default` | True | Default state of **Commit changes**. |
| `scheduling_enabled` | True | Whether the form offers scheduling. Set `False` when the Script should not run unattended. |
| `notifications_default` | `'always'` | Default notification policy: `'always'`, `'on_failure'` or `'never'`. Other values are rejected during validation. |
| `job_timeout` | None | Worker timeout as positive seconds or an RQ duration string such as `'5m'`. Uses the system setting when unset. |

Operators can override `commit_default`, `notifications_default` and `job_timeout`.
Treat them as recommended defaults rather than guarantees. `scheduling_enabled`
remains the author's decision and cannot be overridden. See
[Override execution defaults](execution.md#override-execution-defaults).

## Logging

Use the five logging methods below. Each accepts an optional message and related
object.

```python
def run(self, data, commit):
    self.log_debug('Verbose detail')
    self.log_info('Something noteworthy')
    self.log_success('Something worked', obj=device)
    self.log_warning('Something looks off')
    self.log_failure('Something broke')
```

Entries include a timestamp, level, message and link to the related object when
provided. They are also sent to the NetBox system log under
`netbox.plugins.netbox_scripts.scripts`.

`log_failure()` records a failure-level message and sets `self.failed`. It does
not stop execution, fail the Job or roll back changes. See
[Aborting a script](#aborting-a-script) to stop a run with a failure.

**Do not log credentials, tokens or unreviewed response bodies.** Logs are stored
on Jobs and read through NetBox's Job-view permission, `core.view_job`.

The plugin removes its runtime identities, storage keys, digests and cache paths
from log messages and string output. It does not detect secrets or recursively
sanitize structured output. The Job retains its revision digest to identify the
source that ran.

## Run context

The following attributes are set before `run()` is called. Check for `None`
before using context that may not be available.

| Attribute | Set when | Holds |
|---|---|---|
| `self.request` | UI, REST or `runcustomscript` runs, schedules recreated by the migration that have an owner, or an Event Rule carrying a request. | The request used to attribute changes to its user. Event Rules pass a stripped copy without uploaded files. |
| `self.event` | An Event Rule started the run. | JSON-safe event context, including the type, object and rule. See [Event Rules](../administration/event-rules.md). |

A manually requested run has no event context:

```python
def run(self, data, commit):
    if self.event is None:
        self.log_info('Started by hand.')
    else:
        self.log_info(f'Started by the rule {self.event["event_rule"]}.')
```

## Validating inputs

!!! warning "Experimental feature"

    The name or signature of `validate_inputs()` may change in a future release.
    We may also remove the hook if we encounter unexpected issues.

Use `validate_inputs(self, data)` to check values that depend on each other.
For example, both VLAN IDs below can be valid even when the range is reversed.
Raise `ValidationError` to let the user correct the range before a Job is created.

```python
from netbox_scripts import IntegerVar, Script, ValidationError


class AllocateVLANs(Script):
    first_vlan = IntegerVar(min_value=1, max_value=4094)
    last_vlan = IntegerVar(min_value=1, max_value=4094)

    def validate_inputs(self, data):
        if data['last_vlan'] < data['first_vlan']:
            raise ValidationError({'last_vlan': 'The last VLAN must not precede the first.'})

    def run(self, data, commit): ...
```

The plugin re-exports Django's `ValidationError`. Pass a dictionary keyed by
variable name to show an error beside an input. For a general error, raise
`ValidationError('The selected combination is not supported.')`. To report both
at once, use Django's `NON_FIELD_ERRORS` key in the dictionary.

NetBox shows general errors as toasts. If no fieldset lists a variable, its
error appears in a toast with the variable's label. The REST API returns HTTP
400 and groups general errors under `__all__`. The `runcustomscript` command
prints general errors without a field name.

If preparing or validating the form raises an unexpected exception, NetBox
logs the exception and shows a generic message. No Job is created.

The hook runs after the form passes its other checks. It receives the cleaned
Script variables, excluding execution settings. Return normally to accept the
submission. Scripts that omit the hook need no additional validation code.

- The run page, REST API and `runcustomscript` check inputs at submission.
- Scheduled and recurring runs reuse those inputs without repeating the check.
  Migration checks each schedule it recreates and skips rejected schedules
  with a warning.
- Event Rules bypass the form. Keep checks that must hold at execution time
  in `run()`.

Keep the hook fast and free of side effects. It runs on a separate Script
instance before the Job exists. Neither `self.request` nor `self.event` is
available. Treat `data` as read-only, including lists and other mutable values.
You can read uploaded files, but leave them open. A `with` block closes
the upload, as does an `io.TextIOWrapper` unless you call `detach()` on
the wrapper before returning. After successful validation, the plugin
restores each file's position.

The plugin reserves `validate_inputs`, including for Scripts that use
[legacy imports](#legacy-scripts). Rename any variable or unrelated helper
with that name before upgrading. NetBox's built-in Custom Scripts do not call
this hook.

## Aborting a script

Raise `AbortScript` to stop execution with an explanatory message:

```python
from netbox_scripts import AbortScript


def run(self, data, commit):
    if invalid_precondition:
        raise AbortScript('Explain why the script stopped')
```

## Caching between runs

Use Django's cache API to reuse external lookup results across runs. See
[Caching between Script runs](caching.md) for an example with expiry, key scoping
and cache-miss handling, including the limits of sharing values across workers.

## Publishing scripts from a project

Projects discover Scripts through declared [Script Files](../reference/models/scriptfile.md).
Validation imports those files in path order and discovers the `Script`
subclasses they publish.

```text
my-project/
├── tools/
│   ├── deploy.py      <- declared script file, its Script classes publish
│   └── naming.py      <- helper, importable without a declaration
└── audit.py           <- declared script file
```

Helpers need no declaration. Import them with relative imports, such as
`from . import naming` or `from .tools import naming`. A root `__init__.py`
serves as the Project's package initializer. See
[Runtime and Loading](../reference/runtime.md) for import behavior.

To set the default order of Scripts within a module, add `script_order` to
the Script File after you define or import the classes it lists.

```python
from netbox_scripts import Script


class PreviewName(Script):
    def run(self, data, commit):
        pass


class ApplyName(Script):
    def run(self, data, commit):
        pass


script_order = [PreviewName, ApplyName]
```

By default, the Scripts list shows the classes in `script_order` first, in
the order given. Here, `PreviewName` appears before `ApplyName`. Unlisted
classes follow in Python's case-sensitive order by bound name, so `Check10`
precedes `Check2`. Retired Scripts appear last within each module.

You can also list classes imported from helper modules in `script_order`, which
publishes them. If several Script Files publish the same class, the first file
in path order determines its position. The class appears under the module that
defines it.

Each entry must be a `Script` subclass defined in the Project and listed once.
Classes from installed packages do not publish. `BaseScript` helpers remain
unpublished unless they also subclass `Script`.

Distinct published classes cannot share a module path and class name, within one
Script File or across the revision. A class re-exported by several Script Files
publishes once.

Module-level code runs during validation imports, not just execution. Keep module
bodies to imports and definitions, and put work in `run()`. See
[Runtime and Loading](../reference/runtime.md) for validation and loading details.

Discovered classes become [Scripts](../reference/models/netboxscript.md) when the revision is
activated. Identity follows the defining module, even when `script_order`
re-exports the class elsewhere.

## Class validation

Validation builds the run form so configuration errors are found before a user
tries to run the Script. It rejects:

- Variable arguments Django cannot use to build a field, such as `max_length`
  on a field type that does not accept it.
- Variable names that conflict with run form fields, such as `_commit`, or
  Script properties. These are the [Meta attributes](#meta-attributes),
  `module`, `class_name`, `full_name` and `scheduling_offered`.
- A variable named `validate_inputs`, which the input hook reserves.
- `Meta.fieldsets` entries that do not name declared variables.
- A `Meta.name` longer than 255 characters.

## Differences from NetBox's built-in scripts

The plugin reimplements the built-in authoring API, with these differences:

- Zero-valued bounds are honored. `IntegerVar(min_value=0)`,
  `IntegerVar(max_value=0)` and `DecimalVar(decimal_places=0)` do not lose their
  constraints as they do in the built-in implementation.
- `DateVar` and `DateTimeVar` attach picker widgets to their variables instead
  of changing Django's field classes process-wide.
- Legacy Report behavior is not supported. Scripts need `run()`. The Report
  methods `test_*`, `pre_run()`, `post_run()` and `run_tests()` are not part of
  the API.
- Recurrences resolve the active revision for each occurrence. This follows
  source updates, like the built-in scheduler using a module's current source,
  rather than pinning the whole schedule to one revision.
- Recurring uploads are rejected. The built-in implementation accepts them but
  reuses file objects that an earlier occurrence may have read or closed.
- Each recurring occurrence receives its own copy of the queued inputs. The
  built-in implementation passes changes a Script makes to `data` on to later
  occurrences.
- Every run except an Event Rule run records a summary of its inputs on its
  Job, as described in [Recorded inputs](#recorded-inputs). The built-in
  implementation records none.
- A run fails if its Script leaves its transaction unable to commit, for
  example after catching an `IntegrityError` without a protecting savepoint.
  The built-in implementation reports such a run as completed.
- `TextVar` honors an explicitly supplied widget rather than always using a
  textarea.
- In the run form and over REST, `ObjectVar` and `MultiObjectVar` accept only
  objects the user can view, and a Run link preselects only those. The built-in
  implementation accepts any existing object.
- A custom `ScriptVariable` can declare `field_attrs` at class level. Each
  instance receives its own copy, preventing labels or defaults from leaking
  between declarations.
- The experimental [`validate_inputs()` hook](#validating-inputs) lets a Script
  check inputs before a Job is created.
- `ScriptVariable`, `AbortScript`, `ValidationError` and `LogLevelChoices` are
  public imports from the plugin's API, rather than being spread across
  unrelated modules.
- Storage-coupled members `filename`, `source`, `findsource()` and
  `get_module_and_script` are absent. Discovery uses Project, logical module
  path and class identity instead.
- `self.storage` is not available. Revision source is immutable and identified
  by its digest. Changing it would fail later verification. Persist data in a
  NetBox model or a separate backend provided by the deployment instead.
- The Report harness and `self._current_test` are absent. Report-style classes
  are rejected rather than emulated.
- Discovery publishes classes defined by the Script File or explicitly selected
  in `script_order`, not every imported Script subclass bound in that module.
- When used, `script_order` must be a variable of the Script File. The built-in
  implementation also reads one supplied by a module-level `__getattr__()`.
- System logging uses
  `netbox.plugins.netbox_scripts.scripts.<project key>.<module>.<Class>` instead
  of `netbox.scripts`. Update handlers and filters that depend on the old logger
  name.

## Legacy scripts

Existing `extras.scripts` imports continue to resolve through the compatibility
layer. Source is stored unchanged. Check the
[differences](#differences-from-netboxs-built-in-scripts) above when migrating
Scripts that use APIs outside the supported surface.

These import forms are supported, including aliases and wildcards:

```python
from extras.scripts import Script, StringVar  # named, aliased, or a wildcard
import extras.scripts  # dotted, with or without "as"
from extras import scripts  # the submodule from the package
import extras  # then extras.scripts.Script
```

Imports inside functions and methods work the same way. Dynamic imports do not
use the compatibility layer:

```python
importlib.import_module('extras.scripts')  # reaches NetBox, not this plugin
```

A class based on that dynamically imported module uses NetBox's Script base,
not the plugin's. It does not publish and validation marks the revision `invalid`,
naming the class and base. If NetBox no longer provides that module, the import
fails instead and validation leaves no verdict for that attempt. Use an import
statement to reach the compatibility layer.

Other `extras` imports are unchanged. For example,
`from extras.models import Tag` still imports NetBox's model.

### Legacy Reports are refused, not emulated

A class with `test_*` methods and no `run()` makes the revision `invalid`, with an
error naming the class. Convert the Report to a Script by defining
`run(self, data, commit)` and moving its work there.

### The compatibility layer is transitional

Legacy imports work while NetBox still provides `extras.scripts`, which the
authoring and migration guides expect to end at NetBox v5.0. Once the module is
removed, legacy imports fail with a message pointing to the plugin's API.
No configuration is needed for the compatibility layer while it is available.

Use `netbox_scripts.scripts` for new Scripts. Update existing authoring imports
before that upgrade:

```python
from netbox_scripts.scripts import Script, StringVar
```

### Compatibility scope

The stability guarantee covers the authoring API documented here, except for
APIs introduced as experimental. Scripts can also import other modules
available in the NetBox environment, but those APIs are outside the plugin's
guarantee. Undocumented NetBox imports may break on a NetBox upgrade even when
this plugin has not changed.
