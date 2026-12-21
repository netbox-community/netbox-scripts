# Runtime and Loading

This reference explains how revisions load, how validation reports problems
and what activation changes. It is intended for administrators troubleshooting
Projects and authors working with imports or discovery. Configure the
[runtime cache](../administration/configuration.md#runtime-cache) on the Configuration page.

Script code can load during validation, run-form preparation and execution.
Depending on the operation, it runs in an RQ worker, a NetBox web process or
the process running `runcustomscript`. Imported code has that process's
permissions. Treat write access to source storage accordingly. See the
[storage trust boundary](../administration/configuration.md#storage-trust-boundary).

**Keep imports, constructors and form-building code free of side effects.**
All three can run during a web request, before the Script is executed.

If constructing a Script or preparing, rendering or validating its run form
raises an unexpected exception, the run page, the REST API and
`runcustomscript` report a fixed message and create no Job. The original is
logged with its traceback under `netbox.plugins.netbox_scripts.views` for the
run page and `netbox.plugins.netbox_scripts.api` for the REST API.
`runcustomscript` logs it under
`netbox.plugins.netbox_scripts.execution.runcustomscript` only to handlers
configured in `LOGGING`, and prints it when run with `--traceback`. That
traceback can reveal sensitive information, such as server paths, storage
identities and submitted values.

## The private namespace

Each Project and revision has a private Python namespace:

```text
_netbox_scripts_runtime.p_<project>.r_<revision>.<dotted path>
```

The Project and revision components use immutable internal storage identities.
This keeps module names separate:

- Different Projects can contain modules with the same name.
- Revisions of one Project can coexist in a process, allowing validation while
  another revision remains active.
- Project modules do not shadow installed packages. A local `requests.py` is
  available through a relative import, while `import requests` resolves the
  installed package.
- The loader does not modify `sys.path` or the working directory. One import
  finder, registered at startup, handles imports within the private revision
  namespace.

User-facing names, including logger names and stored validation errors, use the
Project key and Project-relative module paths rather than these generated names.

## How a script file loads

Loading follows four steps:

1. **Check the path.** Validate the manifest, check that the Script File has an
   importable dotted name and confirm that it belongs to the manifest. These
   checks happen before I/O.
2. **Prepare a verified tree.** The [runtime cache](../administration/configuration.md#runtime-cache)
   supplies a local directory matching the manifest. Verification happens
   before import. The revision's import lock prevents another import from
   reading a damaged tree while the cache moves it aside.
3. **Register the containers.** Create the namespace root and Project container
   as packages without Project code. Their creation does not execute source.
4. **Import the module.** Load the revision package from the verified tree,
   execute its root `__init__.py` if present, then import the Script File.
   Project files can use normal relative imports.

If an import fails, the loader removes the revision modules it registered,
including helpers imported by `__init__.py`. Other revisions are unaffected.
The original exception is preserved so validation can classify the failure.

## How legacy imports resolve

Inside a revision, an import hook redirects supported legacy authoring imports
under `extras` to the plugin's compatibility layer. Other `extras` attributes
still reach NetBox. The hook uses a separate builtins mapping for each module
and applies only within the private namespace.

NetBox's own `extras.scripts` is not replaced, so built-in Scripts can run
alongside plugin Scripts. The hook does not temporarily rebind a shared module,
so concurrent revision imports need no coordination for that redirect.

Compatibility depends on whether the host still provides the legacy module,
not on a version comparison. When NetBox removes `extras.scripts`, the hook
raises an import error directing authors to migrate their imports rather than
leaving the revision waiting on an environment repair.

See [legacy scripts](../user-guide/authoring.md#legacy-scripts) for supported import forms
and the changes authors need to make.

## What discovery publishes

After importing a Script File, discovery selects its classes:

- `Script` subclasses defined in that file are published alphabetically by
  their bound name.
- `script_order` sets presentation order and can include Script classes from
  other modules in the same revision. Each entry must be a `Script` subclass
  defined in that revision and appear only once. Discovery reads it from the
  module's own namespace, so a module-level `__getattr__()` cannot supply it.
- Classes from installed packages are not published. Shared classes that
  extend `BaseScript` without also extending `Script` stay unpublished.
- A class is published once, even when bound to several names.

Each published class has a Project-relative module path, such as `tools.deploy`,
and a logger named
`netbox.plugins.netbox_scripts.scripts.<project key>.<logical module>.<Class>`.
The Project key separates logs from different Projects. Logger names do not
contain a revision digest, so logging configuration survives new revisions.

## Import-safe module-level code

Keep module bodies to imports and definitions. Validation executes that code
before anyone requests a run.

- Do not access the network, database or filesystem at import time.
- Do not start threads or processes at import time.
- Exceptions such as `RuntimeError` and `SystemExit` raised by Project code
  during import make the revision invalid. An unhandled `OSError` leaves
  the revision retryable instead. See the classification rules below.

Put operational work in `run()` so it happens during Script execution, not
while a form is prepared or source is validated.

## How validation reaches a verdict

Validation imports every Script File in the revision's snapshot and runs
discovery. It takes a `materialized` revision to `valid` or `invalid`, unless
an environment failure or a timeout prevents a verdict.

**Content errors produce an `invalid` verdict.** These include syntax errors,
missing revision modules, exceptions such as `RuntimeError` and `SystemExit`
raised by Project code during import, unimportable declared paths,
publication conflicts, declared files absent from the manifest and native
extension modules a revision holds from an earlier release.
A relative import that climbs above the Project root, such as
`from ..helpers import tool` in a Script File at the root, is a content error
too, and its stored validation error names the module
`<outside revision>.helpers`.

**Environment failures leave the revision retryable.** Storage, cache, host
I/O and recoverable import failures return it to `materialized` and fail the
validation Job without recording a verdict. An unhandled `OSError` during
import, such as a `FileNotFoundError` from reading a missing file, counts as a
host I/O failure, even when Project code raises it. Not every import failure
is an environment failure: a module name the interpreter cannot resolve is
treated as a content error. This includes an uninstalled distribution and
`import helpers` when the intended file is the Project's own `helpers.py`.
Use a relative import for Project-local modules.

When a storage, cache or host I/O failure, a missing or damaged stored
revision, or a recoverable import failure prevents a verdict, the revision's
failure reason and the validation Job's log give a fixed message instead of the
error's own text, which can name server paths. A Script File that fails to
import is named by its Project-relative path, and a missing module is named
when its name is a Python module path. The server log keeps the original error
under the `netbox.plugins.netbox_scripts.validation` logger: a missing module
as a warning, and any other failure with its traceback. A missing or damaged
stored revision is logged under `netbox.plugins.netbox_scripts.storage`
instead. Any other exception that escapes the validation Job ends it as
**Errored**, with the error and its traceback recorded by NetBox. An
interrupted or stopped worker is not recorded this way.

A storage, cache or host I/O failure while activating the revision after its
verdict gets a fixed message in the Job's log as well, with the original under
`netbox.plugins.netbox_scripts.jobs`. Reconciliation, Script File refresh and
Script run Jobs report such a failure the same way. The run page does too when
it cannot load a Script, with the original under
`netbox.plugins.netbox_scripts.views`. A refused activation, such as for a
missing or damaged stored revision, also gets a fixed message in the validation
Job's log, with the original logged as a warning under
`netbox.plugins.netbox_scripts.jobs`. On the other surfaces, a missing or
damaged stored revision keeps its own message. A missing revision is identified
by the first 12 characters of its digest. A damaged revision also lists up to
three affected Project-relative file paths, shortening long ones in the middle,
with a count of any remaining files. Individual file errors name the
Project-relative path. The server log records the full storage location under
`netbox.plugins.netbox_scripts.storage`, including all mismatch details for
damaged revisions.

If the Script File snapshot or manifest recorded on the revision fails
verification, the revision returns to `materialized` with the same fixed
reason as a damaged stored revision, in `last_validation_failure` and the
validation Job's log. The problems found are logged as a warning under
`netbox.plugins.netbox_scripts.validation`.

A Job that reaches its timeout while it reads, writes or removes a stored
revision is not reported as a storage failure. NetBox ends it as **Errored**
with the timeout as its error, and a validation Job interrupted before its
verdict also returns its revision to `materialized`. A Script run ends as
**Failed** instead, with the timeout in its Job log.

A validation Job that reaches its timeout before its verdict shows a fixed
timeout message, and its revision records a fixed timeout reason. The server
log keeps the original timeout and its full traceback, which can name server
paths, under the `netbox.plugins.netbox_scripts.jobs` logger.

Each validation Job has a fixed timeout of 10 minutes for the entire Job,
not for each Script File or Script. Slow module imports, Script construction
or form building can exhaust this limit before validation reaches a verdict.
Keep these operations lightweight and defer operational work to `run()`,
as described under
[Import-safe module-level code](#import-safe-module-level-code).

**An `invalid` verdict does not clear when the host changes.** Identical source
and Script File selection reuse the revision and its existing verdict.
Installing a missing distribution and uploading the same content therefore
does not revalidate it. A fresh verdict requires a new revision identity from
changed source or a different final Script File selection.

An empty Script File selection is valid and can be activated, but publishes
no Scripts. This differs from selecting files that all import successfully
but publish nothing. That revision is `invalid`, with
`no_scripts_published` errors. Its Script File rows show `no_scripts` and a
reason, including the base class when a file extends NetBox's own Script class.
A file that publishes nothing does not invalidate a revision when another
selected file publishes a Script. It still reports its own discovery result.
Do not select a helper as the only Script File.

Validation also builds each class's run form and resolves its fieldsets. A
variable that cannot become a form field, a reserved variable name, an unknown
variable in a fieldset or an overlong display name makes the revision invalid.
The results are recorded on the revision as its
[published Scripts](models/scriptprojectrevision.md).

Validation also runs Project code after import, when discovery iterates a
module's `script_order` and inspects its classes, and when validation reads a
Script's variables and attributes, such as its description. An exception such
as `RuntimeError` or `SystemExit` raised there makes the revision invalid. The
validation error and the Script File then show a fixed message, and the server
log keeps the original error with its traceback under the
`netbox.plugins.netbox_scripts.validation` logger. An `OSError` raised there
counts as a host I/O failure and leaves the revision retryable, as does a
timeout. Import errors raised during discovery or inspection follow the same
classification as import-time errors. When one leaves the revision retryable,
a warning under the same logger names the Script File. An `OSError` or
`ImportError` raised during run form construction makes the revision invalid.

Stored validation errors and validation Job logs use Project-relative paths
instead of internal runtime names, storage identities and cache paths.
Ownership and the validation lease are described on the
[revision page](models/scriptprojectrevision.md#the-validation-lease),
including how a validation whose worker stopped is taken over.

## What activation does

Activation sets the Project's active revision and publishes its
[Scripts](models/netboxscript.md) in one database transaction. The revision
switch and Script publication commit together.

**Activation does not import source.** It uses the discovery results already
recorded by validation.

Before that transaction, activation verifies the stored tree. Reading and
hashing files can take time, especially with remote storage. Keeping that work
outside the transaction limits how long database rows are locked. The Project's
advisory lock covers both verification and publication, preventing restaging
or reclamation between them.

Use **Repair Scripts** on the Project page to synchronize its published rows
with the active revision. It restores missing or changed rows and reports the
number changed. Matching rows are left alone, with no write or change log.
The Project-level and revision-level **Activate** routes, and the REST
`activate/` action, refuse a revision that is already active, so use
**Repair Scripts** for this operation. If another activation or a deactivation
changes the active revision while a repair is in progress, the repair is
refused and changes nothing.

Repairs made through a request are recorded in the change log and queue update
events attributed to the requesting user. Background activation and repair do
not provide that change log or object-change event delivery. This distinction
concerns publication, not events from a committed Script run. See
[Event Rules](../administration/event-rules.md#scripts-as-event-sources).

Deactivation retires the active revision, clears the Project's active pointer
and retires its Scripts. It reads no storage and imports no source. Activation
and deactivation lock the Project row before the revision row to serialize
concurrent changes.
