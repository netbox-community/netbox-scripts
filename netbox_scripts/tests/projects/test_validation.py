import json
import tempfile
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest import mock

import netaddr
from django.core.files.base import ContentFile
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.utils import timezone
from rq.exceptions import ShutDownImminentException
from rq.timeouts import JobTimeoutException

from core.choices import JobStatusChoices
from core.exceptions import JobFailed
from core.models import Job
from netbox_scripts import jobs
from netbox_scripts.choices import ActivationPolicyChoices, FileDiscoveryStatusChoices, RevisionStatusChoices
from netbox_scripts.constants import VALIDATION_JOB_TIMEOUT, VALIDATION_LEASE_SECONDS
from netbox_scripts.jobs import ProjectStorageCleanupJob, RevisionValidationJob
from netbox_scripts.models import ScriptFile, ScriptProject, ScriptProjectRevision
from netbox_scripts.projects import validation
from netbox_scripts.projects.validation import (
    ValidationStateError,
    _top_level_module_names,
    build_error_sanitizer,
    classify_script_file_error,
    validate_revision,
)
from netbox_scripts.runtime.cache import local_revision_dir
from netbox_scripts.runtime.exceptions import (
    DiscoveryError,
    InvalidModulePathError,
    LocalCacheError,
    ScriptFileImportError,
)
from netbox_scripts.runtime.naming import PRIVATE_ROOT, project_module_name, revision_module_name
from netbox_scripts.storage import config, service
from netbox_scripts.storage.exceptions import (
    ActivationError,
    RevisionCorruptError,
    RevisionVanishedError,
    SourcePolicyError,
    StorageConfigurationError,
    StorageError,
)
from netbox_scripts.storage.paths import revision_key, revision_prefix
from netbox_scripts.tests.plugin_testing import IN_MEMORY_STORAGES, discard_tree, purge_namespace
from netbox_scripts.tests.storage.test_manifest import NATIVE_EXTENSION_REFUSAL


def script_source(class_name):
    """Return script file source publishing one Script subclass."""
    return f'from netbox_scripts.scripts import Script\n\n\nclass {class_name}(Script):\n    pass\n'.encode()


SCRIPT_FILES = {'deploy.py': script_source('Deploy')}
STORAGE_REASON = 'The revision source could not be accessed. Check source storage and the runtime cache.'
IO_REASON = 'An I/O error occurred on the server. Check the server logs for details.'
VERIFICATION_REASON = 'The stored revision failed verification. Check the server logs for details.'
DISCOVERY_REASON = (
    'An unexpected error occurred while discovering the Scripts in this file. Check the server logs for details.'
)
STORE_WARNING = 'WARNING:netbox.plugins.netbox_scripts.storage:'
VALIDATION_WARNING = 'WARNING:netbox.plugins.netbox_scripts.validation:'


class ValidationTestMixin:
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(STORAGES=IN_MEMORY_STORAGES))
        self.cache_root = Path(tempfile.mkdtemp())
        self.enterContext(
            override_settings(PLUGINS_CONFIG={'netbox_scripts': {'runtime_cache_root': str(self.cache_root)}})
        )
        self.addCleanup(discard_tree, self.cache_root)
        self.addCleanup(purge_namespace)
        self.project = ScriptProject.objects.create(name='Validated Project', key='validated-project')
        self.job = self.make_job()

    def make_job(self):
        return Job.objects.create(name='validation-test', job_id=uuid.uuid4())

    def declare(self, source_path, enabled=True):
        return ScriptFile.objects.create(project=self.project, source_path=source_path, enabled=enabled)

    def stage(self, files):
        revision, _ = service.stage_revision(self.project, files)
        return revision

    def backdate_lease(self, revision):
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            validation_started=timezone.now() - timedelta(seconds=2 * VALIDATION_LEASE_SECONDS)
        )


class ClaimTestCase(ValidationTestMixin, TestCase):
    def test_a_materialized_revision_is_claimed_and_validated(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        self.assertEqual(result.validation_errors, [])
        self.assertEqual(result.validation_job, self.job)
        self.assertIsNotNone(result.validation_started)

    def test_only_a_materialized_revision_is_claimable(self):
        for status in (
            RevisionStatusChoices.STAGING,
            RevisionStatusChoices.STORAGE_FAILED,
            RevisionStatusChoices.VALID,
            RevisionStatusChoices.INVALID,
            RevisionStatusChoices.ACTIVE,
            RevisionStatusChoices.RETIRED,
        ):
            with self.subTest(status=status):
                revision = self.stage({'deploy.py': script_source(f'S{status.title()}')})
                ScriptProjectRevision.objects.filter(pk=revision.pk).update(status=status)
                revision.refresh_from_db()
                with self.assertRaises(ValidationStateError):
                    validate_revision(revision, job=self.job)

    def test_a_live_lease_refuses_a_second_claim(self):
        revision = self.stage(SCRIPT_FILES)
        other = self.make_job()
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            status=RevisionStatusChoices.VALIDATING, validation_job=other, validation_started=timezone.now()
        )
        revision.refresh_from_db()
        with self.assertRaises(ValidationStateError):
            validate_revision(revision, job=self.job)

    def test_an_expired_lease_is_reclaimed_even_while_the_old_job_row_says_running(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        old = self.make_job()
        Job.objects.filter(pk=old.pk).update(status=JobStatusChoices.STATUS_RUNNING)
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            status=RevisionStatusChoices.VALIDATING,
            validation_job=old,
            validation_started=timezone.now() - timedelta(seconds=2 * VALIDATION_LEASE_SECONDS),
        )
        revision.refresh_from_db()
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        self.assertEqual(result.validation_job, self.job)

    def test_a_stale_worker_resuming_after_a_reclaim_commits_nothing(self):
        script_file = self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        old_job = self.make_job()
        new_job = self.make_job()
        real_discover = validation.discover_scripts
        state = {'interleaved': False}

        def interleave(module, **kwargs):
            if state['interleaved']:
                return real_discover(module, **kwargs)
            state['interleaved'] = True
            # The first run pauses here holding a claim that then expires. A second
            # worker reclaims, validates VALID, and commits. The first run resumes into
            # a planted content failure, so any fence break would flip the verdict.
            self.backdate_lease(revision)
            validate_revision(ScriptProjectRevision.objects.get(pk=revision.pk), job=new_job)
            raise DiscoveryError('planted failure for the stale run', code='not_a_script')

        with mock.patch.object(validation, 'discover_scripts', side_effect=interleave):
            stale_result = validate_revision(revision, job=old_job)

        self.assertEqual(stale_result.status, RevisionStatusChoices.VALID)
        self.assertEqual(stale_result.validation_errors, [])
        self.assertEqual(stale_result.validation_job, new_job)
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)
        self.assertEqual(script_file.discovery_error, '')

    def test_a_stale_policy_verdict_after_a_reclaim_commits_nothing(self):
        script_file = self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        old_job = self.make_job()
        new_job = self.make_job()
        real_validate_manifest = validation.validate_manifest
        state = {'interleaved': False}

        def interleave(manifest, digest=None, **kwargs):
            if state['interleaved']:
                return real_validate_manifest(manifest, digest, **kwargs)
            state['interleaved'] = True
            self.backdate_lease(revision)
            validate_revision(ScriptProjectRevision.objects.get(pk=revision.pk), job=new_job)
            raise SourcePolicyError('planted refusal for the stale run', ['compiled_artifact:planted.so'])

        with mock.patch.object(validation, 'validate_manifest', side_effect=interleave):
            stale_result = validate_revision(revision, job=old_job)

        self.assertEqual(stale_result.status, RevisionStatusChoices.VALID)
        self.assertEqual(stale_result.validation_errors, [])
        self.assertEqual(stale_result.validation_job, new_job)
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)
        self.assertEqual(script_file.discovery_error, '')

    def test_a_failure_finalizing_a_policy_verdict_leaves_the_claim_to_expire(self):
        script_file = self.declare('deploy.py')
        with mock.patch('netbox_scripts.storage.paths._NATIVE_EXTENSION_SUFFIXES', ()):
            revision = self.stage({'deploy.py': script_source('Deploy'), 'lib/native.so': b'\x7fELF'})

        with (
            mock.patch.object(validation, '_finalize', side_effect=OperationalError('connection lost')),
            self.assertRaises(OperationalError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.VALIDATING)
        self.assertEqual(revision.validation_job, self.job)
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.PENDING)

        self.backdate_lease(revision)
        result = validate_revision(revision, job=self.make_job())

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.FAILED)


class SnapshotTestCase(ValidationTestMixin, TestCase):
    def test_a_tampered_snapshot_fails_closed_and_releases_the_claim(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            script_file_snapshot=[{'script_file': 1, 'source_path': 'deploy.py', 'extra': 'field'}]
        )
        revision.refresh_from_db()
        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING') as logged,
            self.assertRaises(RevisionCorruptError),
        ):
            validate_revision(revision, job=self.job)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job)
        self.assertIsNone(revision.validation_started)
        self.assertEqual(revision.last_validation_failure, VERIFICATION_REASON)
        warning = (
            f'{VALIDATION_WARNING}Revision {revision.pk} of Script Project {self.project.pk} cannot be validated: '
            "The stored script file snapshot cannot be trusted. ('unexpected_fields:0:extra',)"
        )
        self.assertEqual(logged.output, [warning])

    def test_a_tampered_manifest_fails_closed_and_releases_the_claim(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(manifest=[None])
        revision.refresh_from_db()
        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING') as logged,
            self.assertRaises(RevisionCorruptError),
        ):
            validate_revision(revision, job=self.job)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job)
        self.assertIsNone(revision.validation_started)
        self.assertEqual(revision.last_validation_failure, VERIFICATION_REASON)
        warning = (
            f'{VALIDATION_WARNING}Revision {revision.pk} of Script Project {self.project.pk} cannot be validated: '
            "The stored manifest cannot be trusted. ('malformed_entry:0',)"
        )
        self.assertEqual(logged.output, [warning])

    def test_a_damaged_digest_fails_closed_and_releases_the_claim(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        # Not hex, so building a sanitizer from it raises.
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(digest='x' * 64)
        revision.refresh_from_db()
        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING') as logged,
            self.assertRaises(RevisionCorruptError),
        ):
            validate_revision(revision, job=self.job)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job)
        self.assertIsNone(revision.validation_started)
        self.assertEqual(revision.last_validation_failure, VERIFICATION_REASON)
        warning = (
            f'{VALIDATION_WARNING}Revision {revision.pk} of Script Project {self.project.pk} cannot be validated: '
            "The stored manifest cannot be trusted. ('digest_mismatch',)"
        )
        self.assertEqual(logged.output, [warning])

    def test_the_verdict_follows_the_snapshot_not_live_script_file_rows(self):
        script_file = self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        script_file.delete()
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.VALID)

    def test_an_empty_snapshot_is_vacuously_valid(self):
        revision = self.stage(SCRIPT_FILES)
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        self.assertEqual(result.validation_errors, [])


class VerdictTestCase(ValidationTestMixin, TestCase):
    def test_two_script_files_validate_and_both_modules_discover(self):
        first = self.declare('deploy.py')
        second = self.declare('audit.py')
        revision = self.stage({'deploy.py': script_source('Deploy'), 'audit.py': script_source('Audit')})
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        for script_file in (first, second):
            script_file.refresh_from_db()
            self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)
            self.assertEqual(script_file.discovery_error, '')
            self.assertEqual(script_file.last_discovered_revision, result)

    def test_a_syntax_error_is_an_invalid_verdict_and_spares_the_sibling(self):
        good = self.declare('deploy.py')
        bad = self.declare('broken.py')
        revision = self.stage({'deploy.py': script_source('Deploy'), 'broken.py': b'def broken(:\n'})
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        (record,) = result.validation_errors
        self.assertEqual(record['source_path'], 'broken.py')
        self.assertEqual(record['code'], 'script_file_import_failed')
        self.assertEqual(record['exception_type'], 'SyntaxError')
        self.assertIsNone(record['traceback'])
        good.refresh_from_db()
        bad.refresh_from_db()
        self.assertEqual(good.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)
        self.assertEqual(bad.discovery_status, FileDiscoveryStatusChoices.FAILED)
        # The sanitizer reduced the cache path in the message to the bare relative path.
        self.assertEqual(bad.discovery_error, 'invalid syntax (broken.py, line 1)')

    def test_project_code_raising_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'raise RuntimeError("refused")\n'})
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.validation_errors[0]['exception_type'], 'RuntimeError')
        self.assertIn('File "deploy.py", line 1, in <module>', result.validation_errors[0]['traceback'])

    def test_a_typo_in_a_legacy_extras_import_is_an_invalid_verdict(self):
        # Classified environment this would re-raise and record nothing, and every rerun would
        # reach the same place, leaving the project waiting on a verdict that never comes.
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'from extras import mdels\n'})
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        (record,) = result.validation_errors
        self.assertEqual(record['source_path'], 'deploy.py')
        self.assertEqual(record['code'], 'script_file_import_failed')
        self.assertEqual(record['exception_type'], 'ImportError')

    def test_a_missing_revision_module_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'from .helpers import tool\n'})
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)

    def test_a_relative_import_above_the_project_root_is_an_invalid_verdict(self):
        script_file = self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'from ..helpers import tool\n'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.last_validation_failure, '')
        (record,) = result.validation_errors
        self.assertEqual(record['code'], 'script_file_import_failed')
        self.assertEqual(record['message'], "No module named '<outside revision>.helpers'")
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertEqual(script_file.discovery_error, record['message'])

    def test_a_relative_import_two_levels_above_the_project_root_is_an_invalid_verdict(self):
        script_file = self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'from ...helpers import tool\n'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.last_validation_failure, '')
        (record,) = result.validation_errors
        self.assertEqual(record['code'], 'script_file_import_failed')
        self.assertEqual(record['message'], "No module named '<outside revision>.helpers'")
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertEqual(script_file.discovery_error, record['message'])

    def test_a_from_list_import_above_the_project_root_is_an_invalid_verdict(self):
        script_file = self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'from .. import helpers\n'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.last_validation_failure, '')
        (record,) = result.validation_errors
        self.assertEqual(record['code'], 'script_file_import_failed')
        self.assertEqual(record['message'], "cannot import name 'helpers' from '<outside revision>' (unknown location)")
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertEqual(script_file.discovery_error, record['message'])

    def test_a_from_list_import_two_levels_above_the_project_root_is_an_invalid_verdict(self):
        script_file = self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'from ... import helpers\n'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.last_validation_failure, '')
        (record,) = result.validation_errors
        self.assertEqual(record['code'], 'script_file_import_failed')
        self.assertEqual(record['message'], "cannot import name 'helpers' from '<outside revision>' (unknown location)")
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertEqual(script_file.discovery_error, record['message'])

    def test_a_missing_from_list_name_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'from . import missing\n'})
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)

    def test_a_name_this_host_cannot_resolve_is_an_invalid_verdict(self):
        # No run on this host resolves it, so leaving the file unjudged would leave it pending
        # for good with nothing on any surface saying why.
        script_file = self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'import package_that_is_not_installed_anywhere\n'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertIn('package_that_is_not_installed_anywhere', script_file.discovery_error)

    def test_an_import_failure_with_a_non_string_name_is_an_invalid_verdict(self):
        script_file = self.declare('deploy.py')
        revision = self.stage({'deploy.py': b"raise ModuleNotFoundError('missing module', name=5)\n"})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.last_validation_failure, '')
        (record,) = result.validation_errors
        self.assertEqual(record['code'], 'script_file_import_failed')
        self.assertEqual(record['exception_type'], 'ModuleNotFoundError')
        self.assertEqual(record['message'], 'missing module')
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertEqual(script_file.discovery_error, record['message'])

    def test_a_stored_native_extension_module_is_an_invalid_verdict(self):
        script_file = self.declare('deploy.py')
        with mock.patch('netbox_scripts.storage.paths._NATIVE_EXTENSION_SUFFIXES', ()):
            revision = self.stage({'deploy.py': script_source('Deploy'), 'lib/native.so': b'\x7fELF'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(
            result.validation_errors,
            [{'path': 'lib/native.so', 'code': 'compiled_artifact', 'message': NATIVE_EXTENSION_REFUSAL}],
        )
        self.assertEqual(result.discovered_scripts, [])
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertEqual(script_file.discovery_error, NATIVE_EXTENSION_REFUSAL)

    def test_a_stored_native_extension_module_invalidates_a_revision_without_script_files(self):
        with mock.patch('netbox_scripts.storage.paths._NATIVE_EXTENSION_SUFFIXES', ()):
            revision = self.stage({'deploy.py': script_source('Deploy'), 'lib/native.so': b'\x7fELF'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(
            result.validation_errors,
            [{'path': 'lib/native.so', 'code': 'compiled_artifact', 'message': NATIVE_EXTENSION_REFUSAL}],
        )

    def test_a_broken_import_of_an_installed_distribution_reverts_and_reraises(self):
        # The host has netaddr, so repairing or upgrading it could change the answer. That is
        # the one import failure a later run can still fix, and it records no verdict.
        script_file = self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'import netaddr.absent_submodule\n'})
        with self.assertRaises(ScriptFileImportError):
            validate_revision(revision, job=self.job)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job)
        self.assertIsNone(revision.validation_started)
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.PENDING)

    def test_the_reason_a_verdict_could_not_be_reached_is_recorded(self):
        # The lease fields are given back, so this is the only thing that survives to say why a
        # revision returning to materialized will never reach a verdict on its own.
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'import netaddr.absent_submodule\n'})

        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING') as logged,
            self.assertRaises(ScriptFileImportError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(
            revision.last_validation_failure,
            'The script file "deploy.py" failed to import. The module "netaddr.absent_submodule" could not be '
            'imported. Check the Python packages installed on the server.',
        )
        self.assertEqual(
            logged.output,
            [
                (
                    'WARNING:netbox.plugins.netbox_scripts.validation:An import failed during validation of revision '
                    f'{revision.pk} of Script Project {self.project.pk}, in the script file deploy.py, leaving the '
                    'revision retryable: ModuleNotFoundError("No module named \'netaddr.absent_submodule\'")'
                )
            ],
        )

    def test_a_recorded_reason_is_cleared_when_a_verdict_is_reached(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'import netaddr.absent_submodule\n'})
        with self.assertRaises(ScriptFileImportError):
            validate_revision(revision, job=self.job)
        revision.refresh_from_db()
        self.assertTrue(revision.last_validation_failure)

        working = self.stage({'deploy.py': b'from netbox_scripts.scripts import Script\n'})
        validate_revision(working, job=self.make_job())

        working.refresh_from_db()
        self.assertEqual(working.last_validation_failure, '')

    def test_a_module_name_carrying_a_path_is_left_out_of_the_reason(self):
        self.declare('deploy.py')
        revision = self.stage(
            {'deploy.py': b"raise ModuleNotFoundError('private', name='netaddr./srv/netbox/private')\n"}
        )

        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING'),
            self.assertRaises(ScriptFileImportError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(
            revision.last_validation_failure,
            'The script file "deploy.py" failed to import. Revision validation could not complete. Check the server '
            'logs for details.',
        )

    def test_a_module_error_message_stays_on_one_line_in_the_server_log(self):
        self.declare('deploy.py')
        revision = self.stage(
            {'deploy.py': b"raise ModuleNotFoundError('private\\nWARNING:forged', name='netaddr.absent_submodule')\n"}
        )

        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING') as logged,
            self.assertRaises(ScriptFileImportError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(
            revision.last_validation_failure,
            'The script file "deploy.py" failed to import. The module "netaddr.absent_submodule" could not be '
            'imported. Check the Python packages installed on the server.',
        )
        self.assertEqual(
            logged.output,
            [
                (
                    'WARNING:netbox.plugins.netbox_scripts.validation:An import failed during validation of revision '
                    f'{revision.pk} of Script Project {self.project.pk}, in the script file deploy.py, leaving the '
                    "revision retryable: ModuleNotFoundError('private\\nWARNING:forged')"
                )
            ],
        )

    def test_a_storage_read_failure_records_a_fixed_reason_and_logs_its_cause(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/netbox-scripts/deploy.py')

        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged,
            self.assertRaises(StorageError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertEqual(revision.last_validation_failure, STORAGE_REASON)
        self.assertIs(logged.records[0].exc_info[1].__cause__, error)

    def test_an_unexpected_failure_records_a_fixed_reason_and_logs_its_cause(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        error = RuntimeError('/srv/netbox/private/settings.yaml')

        with (
            mock.patch.object(config, 'get_storage', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged,
            self.assertRaises(RuntimeError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertEqual(
            revision.last_validation_failure,
            'Revision validation could not complete. Check the server logs for details.',
        )
        self.assertEqual(
            [record.getMessage() for record in logged.records],
            [f'Could not validate revision {revision.pk} of Script Project {self.project.pk}.'],
        )
        self.assertIs(logged.records[0].exc_info[1], error)

    def test_a_missing_module_before_any_script_file_is_logged_without_one(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        error = ModuleNotFoundError("No module named 'netaddr.absent_submodule'", name='netaddr.absent_submodule')

        with (
            mock.patch.object(config, 'get_storage', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING') as logged,
            self.assertRaises(ModuleNotFoundError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(
            revision.last_validation_failure,
            'The module "netaddr.absent_submodule" could not be imported. Check the Python packages installed on the '
            'server.',
        )
        self.assertEqual(
            logged.output,
            [
                (
                    'WARNING:netbox.plugins.netbox_scripts.validation:An import failed during validation of revision '
                    f'{revision.pk} of Script Project {self.project.pk}, leaving the revision retryable: '
                    'ModuleNotFoundError("No module named \'netaddr.absent_submodule\'")'
                )
            ],
        )

    def test_a_missing_module_after_the_last_script_file_is_logged_without_it(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        error = ModuleNotFoundError("No module named 'netaddr.absent_submodule'", name='netaddr.absent_submodule')

        with (
            mock.patch.object(validation, 'unload_revision', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING') as logged,
            self.assertRaises(ModuleNotFoundError),
        ):
            validate_revision(revision, job=self.job)

        self.assertEqual(
            logged.output,
            [
                (
                    'WARNING:netbox.plugins.netbox_scripts.validation:An import failed during validation of revision '
                    f'{revision.pk} of Script Project {self.project.pk}, leaving the revision retryable: '
                    'ModuleNotFoundError("No module named \'netaddr.absent_submodule\'")'
                )
            ],
        )

    def test_a_cache_failure_records_a_fixed_reason(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        occupied = self.cache_root / 'occupied'
        occupied.write_bytes(b'')
        plugins_config = {'netbox_scripts': {'runtime_cache_root': str(occupied / 'cache')}}

        with (
            override_settings(PLUGINS_CONFIG=plugins_config),
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged,
            self.assertRaises(LocalCacheError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.last_validation_failure, STORAGE_REASON)
        self.assertIn(str(occupied), str(logged.records[0].exc_info[1]))

    def test_an_import_time_io_error_records_its_script_file_and_a_fixed_reason(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/runtime-cache/deploy.py')

        with (
            mock.patch('netbox_scripts.compat._CompatSourceFileLoader.get_data', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged,
            self.assertRaises(ScriptFileImportError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.last_validation_failure, f'The script file "deploy.py" failed to import. {IO_REASON}')
        self.assertIs(logged.records[0].exc_info[1].__cause__, error)

    def test_a_stored_file_that_no_longer_matches_records_a_fixed_reason(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        storage = config.get_storage()
        key = revision_key(str(self.project.storage_key), revision.digest, 'deploy.py')
        storage.delete(key)
        storage.save(key, ContentFile(b'#' * len(SCRIPT_FILES['deploy.py'])))

        with self.assertNoLogs('netbox.plugins.netbox_scripts.validation'), self.assertRaises(RevisionCorruptError):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.last_validation_failure, VERIFICATION_REASON)

    def test_a_passthrough_exception_reverts_and_escapes_unwrapped(self):
        self.declare('deploy.py')
        revision = self.stage(
            {'deploy.py': b'from rq.timeouts import JobTimeoutException\nraise JobTimeoutException()\n'}
        )
        with self.assertNoLogs('netbox.plugins.netbox_scripts.validation'), self.assertRaises(JobTimeoutException):
            validate_revision(revision, job=self.job, passthrough=(JobTimeoutException,))
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertEqual(
            revision.last_validation_failure, 'Revision validation timed out. Check the server logs for details.'
        )

    def test_two_classes_sharing_one_identity_across_entries_are_invalid(self):
        self.declare('first.py')
        self.declare('second.py')
        helpers = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Sync(Script):\n    pass\n\n\n'
            b'FIRST = Sync\n\n\n'
            b'class Sync(Script):\n    pass\n'
        )
        revision = self.stage(
            {
                'helpers.py': helpers,
                'first.py': b'from .helpers import FIRST\n\nscript_order = [FIRST]\n',
                'second.py': b'from .helpers import Sync\n\nscript_order = [Sync]\n',
            }
        )
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        codes = {record['code'] for record in result.validation_errors}
        self.assertIn('duplicate_identity', codes)

    def test_one_class_reexported_by_two_entries_is_one_publication(self):
        self.declare('first.py')
        self.declare('second.py')
        files = {
            'helpers.py': script_source('Shared'),
            'first.py': b'from .helpers import Shared\n\nscript_order = [Shared]\n',
            'second.py': b'from .helpers import Shared\n\nscript_order = [Shared]\n',
        }
        result = validate_revision(self.stage(files), job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.VALID)

    def test_stored_errors_never_carry_runtime_identities(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'raise RuntimeError(__file__)\n'})
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        serialized = json.dumps(result.validation_errors)
        storage_key = str(self.project.storage_key)
        for private in (
            storage_key,
            uuid.UUID(storage_key).hex,
            result.digest,
            PRIVATE_ROOT,
            str(self.cache_root),
        ):
            self.assertNotIn(private, serialized)
        self.assertIn('deploy.py', serialized)

    def test_stored_import_errors_omit_external_module_locations(self):
        script_file = self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'from netaddr import nonexistent_name\n'})
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        (record,) = result.validation_errors
        self.assertEqual(record['message'], "cannot import name 'nonexistent_name' from 'netaddr'")
        self.assertNotIn(str(Path(netaddr.__file__).parent), json.dumps(result.validation_errors))
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_error, record['message'])

    def test_stored_errors_keep_a_project_module_location_relative(self):
        self.declare('deploy.py')
        files = {'deploy.py': b'from .helpers import missing\n', 'helpers.py': b'VALUE = 1\n'}
        result = validate_revision(self.stage(files), job=self.job)
        (record,) = result.validation_errors
        self.assertEqual(record['message'], "cannot import name 'missing' from 'helpers' (helpers.py)")

    def test_timeouts_during_construction_or_form_building_release_the_claim(self):
        self.declare('deploy.py')
        for method, parameters in (('__init__', '*args, **kwargs'), ('as_form', '*args, **kwargs')):
            with self.subTest(method=method):
                source = (
                    'from netbox_scripts.scripts import Script\n'
                    'from rq.timeouts import JobTimeoutException\n'
                    'class Slow(Script):\n'
                    f'    def {method}(self, {parameters}):\n'
                    '        raise JobTimeoutException("worker deadline")\n'
                ).encode()
                revision = self.stage({'deploy.py': source})
                with self.assertRaises(JobTimeoutException):
                    validate_revision(revision, job=self.make_job(), passthrough=(JobTimeoutException,))
                revision.refresh_from_db()
                self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
                self.assertIsNone(revision.validation_job_id)
                self.assertEqual(revision.validation_errors, [])

    def test_lazy_module_getattr_does_not_prevent_validation(self):
        script_file = self.declare('deploy.py')
        source = (
            b'import importlib\n\n'
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'def __getattr__(name):\n'
            b"    return importlib.import_module(f'netaddr.{name}')\n"
        )

        result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        self.assertEqual([record['class_name'] for record in result.discovered_scripts], ['Deploy'])
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)

    def test_project_code_raising_during_discovery_is_an_invalid_verdict_and_spares_the_sibling(self):
        bad = self.declare('deploy.py')
        good = self.declare('audit.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b"        raise RuntimeError('script_order')\n\n\n"
            b'script_order = Order()\n'
        )
        revision = self.stage({'deploy.py': source, 'audit.py': script_source('Audit')})

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.discovered_scripts, [])
        self.assertEqual(
            result.validation_errors,
            [
                {
                    'source_path': 'deploy.py',
                    'code': 'script_discovery_failed',
                    'message': DISCOVERY_REASON,
                    'exception_type': None,
                    'traceback': None,
                }
            ],
        )
        message = (
            f'Project code in deploy.py raised during validation of revision {revision.pk} of Script Project '
            f'{self.project.pk}.'
        )
        self.assertEqual([record.getMessage() for record in logged.records], [message])
        self.assertEqual(repr(logged.records[0].exc_info[1]), "RuntimeError('script_order')")
        bad.refresh_from_db()
        good.refresh_from_db()
        self.assertEqual(bad.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertEqual(bad.discovery_error, DISCOVERY_REASON)
        self.assertEqual(good.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)
        self.assertEqual(good.discovery_error, '')

    def test_system_exit_during_discovery_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b"        raise SystemExit('script_order')\n\n\n"
            b'script_order = Order()\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR'):
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_discovery_failed'])

    def test_system_exit_during_inspection_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    def __init__(self, *args, **kwargs):\n'
            b'        raise SystemExit(3)\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR'):
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_inspection_failed'])

    def test_a_project_defined_base_exception_during_discovery_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Halt(BaseException):\n'
            b'    pass\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b"        raise Halt('script_order')\n\n\n"
            b'script_order = Order()\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_discovery_failed'])
        self.assertEqual(repr(logged.records[0].exc_info[1]), "Halt('script_order')")

    def test_a_project_defined_base_exception_during_inspection_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Halt(BaseException):\n'
            b'    pass\n\n\n'
            b'class Deploy(Script):\n'
            b'    def __init__(self, *args, **kwargs):\n'
            b'        raise Halt(3)\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_inspection_failed'])
        self.assertEqual(repr(logged.records[0].exc_info[1]), 'Halt(3)')

    def test_a_timeout_during_discovery_releases_the_claim(self):
        self.declare('deploy.py')
        source = (
            b'from rq.timeouts import JobTimeoutException\n'
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b'        raise JobTimeoutException("worker deadline")\n\n\n'
            b'script_order = Order()\n'
        )
        revision = self.stage({'deploy.py': source})

        with self.assertRaises(JobTimeoutException):
            validate_revision(revision, job=self.job, passthrough=(JobTimeoutException,))

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertEqual(revision.validation_errors, [])

    def test_a_timeout_during_inspection_releases_the_claim(self):
        self.declare('deploy.py')
        source = (
            b'from rq.timeouts import JobTimeoutException\n'
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Slow:\n'
            b'    def __str__(self):\n'
            b'        raise JobTimeoutException("worker deadline")\n\n\n'
            b'class Deploy(Script):\n'
            b'    description = Slow()\n'
        )
        revision = self.stage({'deploy.py': source})

        with self.assertRaises(JobTimeoutException):
            validate_revision(revision, job=self.job, passthrough=(JobTimeoutException,))

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertEqual(revision.validation_errors, [])

    def test_an_io_error_during_discovery_records_a_fixed_reason(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b"        raise PermissionError(13, 'Permission denied', '/srv/netbox/private/settings.yaml')\n\n\n"
            b'script_order = Order()\n'
        )
        revision = self.stage({'deploy.py': source})

        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged,
            self.assertRaises(PermissionError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertEqual(revision.last_validation_failure, IO_REASON)
        self.assertEqual(
            [record.getMessage() for record in logged.records],
            [f'Could not validate revision {revision.pk} of Script Project {self.project.pk}.'],
        )

    def test_an_io_error_during_inspection_records_a_fixed_reason(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Loud:\n'
            b'    def __str__(self):\n'
            b"        raise PermissionError(13, 'Permission denied', '/srv/netbox/private/settings.yaml')\n\n\n"
            b'class Deploy(Script):\n'
            b'    description = Loud()\n'
        )
        revision = self.stage({'deploy.py': source})

        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged,
            self.assertRaises(PermissionError),
        ):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertEqual(revision.last_validation_failure, IO_REASON)
        self.assertEqual(
            [record.getMessage() for record in logged.records],
            [f'Could not validate revision {revision.pk} of Script Project {self.project.pk}.'],
        )

    def test_an_environment_import_failure_during_discovery_leaves_the_revision_retryable(self):
        script_file = self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b'        import netaddr.absent_submodule\n\n\n'
            b'script_order = Order()\n'
        )
        revision = self.stage({'deploy.py': source})

        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING') as logged,
            self.assertRaises(ModuleNotFoundError) as raised,
        ):
            validate_revision(revision, job=self.job)

        self.assertEqual(raised.exception.name, 'netaddr.absent_submodule')
        message = (
            f'An import failed during validation of revision {revision.pk} of Script Project {self.project.pk}, in '
            'the script file deploy.py, leaving the revision retryable: ModuleNotFoundError("No module named '
            "'netaddr.absent_submodule'\")"
        )
        self.assertEqual([(record.levelname, record.getMessage()) for record in logged.records], [('WARNING', message)])
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertEqual(revision.validation_errors, [])
        self.assertEqual(
            revision.last_validation_failure,
            'The module "netaddr.absent_submodule" could not be imported. Check the Python packages installed on the '
            'server.',
        )
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.PENDING)

    def test_an_environment_import_failure_during_inspection_leaves_the_revision_retryable(self):
        script_file = self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Lazy:\n'
            b'    def __str__(self):\n'
            b'        import netaddr.absent_submodule\n\n\n'
            b'class Deploy(Script):\n'
            b'    description = Lazy()\n'
        )
        revision = self.stage({'deploy.py': source})

        with (
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING') as logged,
            self.assertRaises(ModuleNotFoundError) as raised,
        ):
            validate_revision(revision, job=self.job)

        self.assertEqual(raised.exception.name, 'netaddr.absent_submodule')
        message = (
            f'An import failed during validation of revision {revision.pk} of Script Project {self.project.pk}, in '
            'the script file deploy.py, leaving the revision retryable: ModuleNotFoundError("No module named '
            "'netaddr.absent_submodule'\")"
        )
        self.assertEqual([(record.levelname, record.getMessage()) for record in logged.records], [('WARNING', message)])
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertEqual(revision.validation_errors, [])
        self.assertEqual(
            revision.last_validation_failure,
            'The module "netaddr.absent_submodule" could not be imported. Check the Python packages installed on the '
            'server.',
        )
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.PENDING)

    def test_a_content_import_failure_during_discovery_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b'        from .helpers import tool\n\n\n'
            b'script_order = Order()\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_discovery_failed'])
        self.assertIsInstance(logged.records[0].exc_info[1], ModuleNotFoundError)

    def test_a_content_import_failure_during_inspection_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Lazy:\n'
            b'    def __str__(self):\n'
            b'        from .helpers import tool\n\n\n'
            b'class Deploy(Script):\n'
            b'    description = Lazy()\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_inspection_failed'])
        self.assertIsInstance(logged.records[0].exc_info[1], ModuleNotFoundError)

    def test_a_content_import_failure_under_a_shipped_name_during_discovery_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b'        import json.absent\n\n\n'
            b'script_order = Order()\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(self.stage({'deploy.py': source, 'json.py': b''}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_discovery_failed'])
        self.assertEqual(logged.records[0].exc_info[1].name, 'json.absent')

    def test_a_content_import_failure_under_a_shipped_name_during_inspection_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Lazy:\n'
            b'    def __str__(self):\n'
            b'        import json.absent\n\n\n'
            b'class Deploy(Script):\n'
            b'    description = Lazy()\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(self.stage({'deploy.py': source, 'json.py': b''}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_inspection_failed'])
        self.assertEqual(logged.records[0].exc_info[1].name, 'json.absent')

    def test_a_relative_import_above_the_project_root_during_discovery_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b'        from ..helpers import tool\n\n\n'
            b'script_order = Order()\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_discovery_failed'])
        self.assertEqual(logged.records[0].exc_info[1].name, f'{project_module_name(self.project.storage_key)}.helpers')

    def test_an_import_failure_with_a_non_string_name_during_discovery_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b"        raise ModuleNotFoundError('netaddr.absent_submodule', name=5)\n\n\n"
            b'script_order = Order()\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['script_discovery_failed'])
        self.assertEqual(logged.records[0].exc_info[1].name, 5)

    def test_a_keyboard_interrupt_during_discovery_escapes_and_releases_the_claim(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b'        raise KeyboardInterrupt()\n\n\n'
            b'script_order = Order()\n'
        )
        revision = self.stage({'deploy.py': source})

        with self.assertRaises(KeyboardInterrupt):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertEqual(revision.validation_errors, [])

    def test_a_generator_exit_during_discovery_escapes_and_releases_the_claim(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b'        raise GeneratorExit()\n\n\n'
            b'script_order = Order()\n'
        )
        revision = self.stage({'deploy.py': source})

        with self.assertRaises(GeneratorExit):
            validate_revision(revision, job=self.job)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertEqual(revision.validation_errors, [])

    def test_a_discovery_refusal_keeps_its_own_code(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Audit(Script):\n'
            b'    def test_devices(self):\n'
            b'        pass\n'
        )

        with self.assertNoLogs('netbox.plugins.netbox_scripts.validation', 'ERROR'):
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['report_style'])


class PublicationTestCase(ValidationTestMixin, TestCase):
    def test_a_valid_verdict_records_what_the_revision_publishes(self):
        self.declare('deploy.py')
        result = validate_revision(self.stage(SCRIPT_FILES), job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        (record,) = result.discovered_scripts
        self.assertEqual(record['module_path'], 'deploy')
        self.assertEqual(record['class_name'], 'Deploy')
        self.assertEqual(record['script_file_path'], 'deploy.py')
        self.assertEqual(record['position'], 0)
        self.assertEqual(record['metadata']['commit_default'], True)

    def test_the_recorded_script_file_is_the_declaration_that_published_the_class(self):
        script_file = self.declare('deploy.py')
        result = validate_revision(self.stage(SCRIPT_FILES), job=self.job)
        (record,) = result.discovered_scripts
        self.assertEqual(record['script_file_id'], script_file.pk)

    def test_a_helper_defined_class_records_its_defining_module(self):
        self.declare('deploy.py')
        files = {
            'helpers.py': script_source('Shared'),
            'deploy.py': b'from .helpers import Shared\n\nscript_order = [Shared]\n',
        }
        result = validate_revision(self.stage(files), job=self.job)
        (record,) = result.discovered_scripts
        # No Script File row names helpers.py, which is why a published class cannot be identified
        # by its script file declaration.
        self.assertEqual(record['module_path'], 'helpers')
        self.assertEqual(record['script_file_path'], 'deploy.py')

    def test_positions_number_the_publication_set_across_entries(self):
        self.declare('deploy.py')
        self.declare('audit.py')
        files = {'deploy.py': script_source('Deploy'), 'audit.py': script_source('Audit')}
        result = validate_revision(self.stage(files), job=self.job)
        self.assertEqual([record['position'] for record in result.discovered_scripts], [0, 1])
        self.assertEqual(len({record['class_name'] for record in result.discovered_scripts}), 2)

    def test_one_class_reexported_by_two_entries_is_recorded_once(self):
        self.declare('first.py')
        self.declare('second.py')
        files = {
            'helpers.py': script_source('Shared'),
            'first.py': b'from .helpers import Shared\n\nscript_order = [Shared]\n',
            'second.py': b'from .helpers import Shared\n\nscript_order = [Shared]\n',
        }
        result = validate_revision(self.stage(files), job=self.job)
        self.assertEqual(len(result.discovered_scripts), 1)
        self.assertEqual(result.discovered_scripts[0]['position'], 0)

    def test_an_empty_snapshot_publishes_nothing(self):
        result = validate_revision(self.stage(SCRIPT_FILES), job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        self.assertEqual(result.discovered_scripts, [])

    def test_a_run_form_fault_is_an_invalid_verdict_that_publishes_nothing(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n'
            b'from netbox_scripts.scripts.variables import ScriptVariable\n\n\n'
            b'class Broken(ScriptVariable):\n'
            b'    def __init__(self):\n'
            b'        super().__init__()\n'
            b"        self.field_attrs['max_digits'] = 4\n\n\n"
            b'class Deploy(Script):\n'
            b'    alpha = Broken()\n'
        )
        result = validate_revision(self.stage({'deploy.py': source}), job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.discovered_scripts, [])
        (record,) = result.validation_errors
        self.assertEqual(record['code'], 'form_construction_failed')
        self.assertEqual(record['source_path'], 'deploy.py')

    def test_a_variable_shadowing_the_commit_toggle_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n'
            b'from netbox_scripts.scripts.variables import StringVar\n\n\n'
            b'class Deploy(Script):\n'
            b'    _commit = StringVar()\n'
        )
        result = validate_revision(self.stage({'deploy.py': source}), job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.validation_errors[0]['code'], 'reserved_variable_name')

    def test_a_variable_shadowing_a_script_property_is_an_invalid_verdict(self):
        self.declare('provision.py')
        source = (
            b'from netbox_scripts import Script, StringVar\n\n\n'
            b'class Provision(Script):\n'
            b'    class Meta:\n'
            b"        name = 'Provision a device'\n"
            b'        scheduling_enabled = False\n\n'
            b'    name = StringVar()\n'
            b'    scheduling_enabled = StringVar(required=False)\n\n'
            b'    def run(self, data, commit):\n'
            b'        pass\n'
        )
        result = validate_revision(self.stage({'provision.py': source}), job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.discovered_scripts, [])
        (record,) = result.validation_errors
        self.assertEqual(record['source_path'], 'provision.py')
        self.assertEqual(record['code'], 'reserved_variable_name')
        self.assertIn('"name"', record['message'])

    def test_a_fieldset_naming_a_missing_variable_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n'
            b'from netbox_scripts.scripts.variables import StringVar\n\n\n'
            b'class Deploy(Script):\n'
            b'    alpha = StringVar()\n\n'
            b'    class Meta:\n'
            b"        fieldsets = (('Data', ('alpha', 'missing')),)\n"
        )
        result = validate_revision(self.stage({'deploy.py': source}), job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.validation_errors[0]['code'], 'unknown_fieldset_field')

    def test_one_form_fault_is_charged_only_to_its_own_entry(self):
        good = self.declare('deploy.py')
        bad = self.declare('broken.py')
        source = (
            b'from netbox_scripts.scripts import Script\n'
            b'from netbox_scripts.scripts.variables import StringVar\n\n\n'
            b'class Broken(Script):\n'
            b'    _commit = StringVar()\n'
        )
        files = {'deploy.py': script_source('Deploy'), 'broken.py': source}
        result = validate_revision(self.stage(files), job=self.job)
        # One verdict covers the whole revision, so nothing publishes, but the failure is
        # charged to the entry that carried it rather than to its sibling.
        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.discovered_scripts, [])
        self.assertEqual({record['source_path'] for record in result.validation_errors}, {'broken.py'})
        good.refresh_from_db()
        bad.refresh_from_db()
        self.assertEqual(good.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)
        self.assertEqual(bad.discovery_status, FileDiscoveryStatusChoices.FAILED)

    def test_project_code_raising_during_inspection_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Loud:\n'
            b'    def __str__(self):\n'
            b"        raise RuntimeError('description')\n\n\n"
            b'class Deploy(Script):\n'
            b'    description = Loud()\n'
        )
        revision = self.stage({'deploy.py': source})

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(result.discovered_scripts, [])
        self.assertEqual(
            result.validation_errors,
            [
                {
                    'source_path': 'deploy.py',
                    'code': 'script_inspection_failed',
                    'message': (
                        'An unexpected error occurred while inspecting "Deploy". Check the server logs for details.'
                    ),
                    'exception_type': None,
                    'traceback': None,
                }
            ],
        )
        message = (
            f'Project code in deploy.py raised during validation of revision {revision.pk} of Script Project '
            f'{self.project.pk}.'
        )
        self.assertEqual([record.getMessage() for record in logged.records], [message])
        self.assertEqual(repr(logged.records[0].exc_info[1]), "RuntimeError('description')")

    def test_a_script_raising_during_inspection_leaves_its_neighbor_inspected(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n'
            b'from netbox_scripts.scripts.variables import StringVar\n\n\n'
            b'class Loud:\n'
            b'    def __str__(self):\n'
            b"        raise RuntimeError('description')\n\n\n"
            b'class Alpha(Script):\n'
            b'    description = Loud()\n\n\n'
            b'class Beta(Script):\n'
            b'    _commit = StringVar()\n'
        )

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR'):
            result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(
            [record['code'] for record in result.validation_errors],
            ['script_inspection_failed', 'reserved_variable_name'],
        )
        self.assertIn('"Alpha"', result.validation_errors[0]['message'])

    def test_an_io_error_while_the_run_form_is_built_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    def __init__(self, *args, **kwargs):\n'
            b"        raise PermissionError(13, 'Permission denied', '/srv/netbox/private/settings.yaml')\n"
        )

        result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(
            result.validation_errors,
            [
                {
                    'source_path': 'deploy.py',
                    'code': 'form_construction_failed',
                    'message': 'The run form of "Deploy" could not be built.',
                    'exception_type': None,
                    'traceback': None,
                }
            ],
        )

    def test_an_import_error_while_the_run_form_is_built_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    def __init__(self, *args, **kwargs):\n'
            b'        import netaddr.absent_submodule\n'
        )

        result = validate_revision(self.stage({'deploy.py': source}), job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in result.validation_errors], ['form_construction_failed'])

    def test_an_environment_failure_leaves_the_publication_set_alone(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'import netaddr.absent_submodule\n'})
        with self.assertRaises(ScriptFileImportError):
            validate_revision(revision, job=self.job)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertEqual(revision.discovered_scripts, [])

    def test_a_run_that_lost_its_lease_publishes_nothing(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        original = validation._finalize

        def steal_then_finalize(target, job, status, validation_errors, discovered_scripts):
            ScriptProjectRevision.objects.filter(pk=target.pk).update(validation_job=self.make_job())
            return original(target, job, status, validation_errors, discovered_scripts)

        with mock.patch.object(validation, '_finalize', steal_then_finalize):
            validate_revision(revision, job=self.job)
        revision.refresh_from_db()
        self.assertEqual(revision.discovered_scripts, [])
        self.assertEqual(revision.status, RevisionStatusChoices.VALIDATING)

    def test_the_publication_set_is_json_safe(self):
        self.declare('deploy.py')
        result = validate_revision(self.stage(SCRIPT_FILES), job=self.job)
        self.assertEqual(json.loads(json.dumps(result.discovered_scripts)), result.discovered_scripts)


class ZeroPublicationTestCase(ValidationTestMixin, TestCase):
    """A revision whose enabled script files import cleanly and publish no script."""

    def test_a_revision_publishing_nothing_is_invalid_and_says_why(self):
        script_file = self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'VALUE = 1\n'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        (record,) = result.validation_errors
        self.assertEqual(record['source_path'], 'deploy.py')
        self.assertEqual(record['code'], 'no_scripts_published')
        self.assertEqual(record['message'], 'The module imports cleanly and defines no Script.')
        self.assertIsNone(record['exception_type'])
        self.assertIsNone(record['traceback'])
        self.assertEqual(result.discovered_scripts, [])
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.NO_SCRIPTS)
        self.assertEqual(script_file.discovery_error, 'The module imports cleanly and defines no Script.')

    def test_a_script_file_publishing_nothing_beside_a_working_one_stays_valid(self):
        working = self.declare('deploy.py')
        empty = self.declare('notes.py')
        revision = self.stage({'deploy.py': script_source('Deploy'), 'notes.py': b'VALUE = 1\n'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        self.assertEqual(result.validation_errors, [])
        self.assertEqual([record['class_name'] for record in result.discovered_scripts], ['Deploy'])
        working.refresh_from_db()
        empty.refresh_from_db()
        self.assertEqual(working.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)
        self.assertEqual(working.discovery_error, '')
        self.assertEqual(empty.discovery_status, FileDiscoveryStatusChoices.NO_SCRIPTS)
        self.assertEqual(empty.discovery_error, 'The module imports cleanly and defines no Script.')

    def test_an_empty_module_beside_a_failing_one_keeps_its_own_message(self):
        # The only case where a failure message and a zero-publication note are both in play,
        # so each Script File row has to receive its own.
        empty = self.declare('notes.py')
        broken = self.declare('broken.py')
        revision = self.stage({'notes.py': b'VALUE = 1\n', 'broken.py': b'def broken(:\n'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual({record['code'] for record in result.validation_errors}, {'script_file_import_failed'})
        empty.refresh_from_db()
        broken.refresh_from_db()
        self.assertEqual(empty.discovery_status, FileDiscoveryStatusChoices.NO_SCRIPTS)
        self.assertEqual(empty.discovery_error, 'The module imports cleanly and defines no Script.')
        self.assertEqual(broken.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertEqual(broken.discovery_error, 'invalid syntax (broken.py, line 1)')

    def test_a_host_based_class_is_named_in_the_verdict(self):
        script_file = self.declare('deploy.py')
        # The documented bypass: importlib reaches the host module rather than the compat
        # stand-in, so the class subclasses NetBox Community's base and publishes nothing.
        source = (
            b'import importlib\n\n'
            b"host = importlib.import_module('extras.scripts')\n\n\n"
            b'class NewIP(host.Script):\n'
            b'    pass\n'
        )
        revision = self.stage({'deploy.py': source})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        (record,) = result.validation_errors
        self.assertEqual(record['code'], 'no_scripts_published')
        self.assertIn('"NewIP" subclasses extras.scripts.Script', record['message'])
        self.assertIn('netbox_scripts.scripts', record['message'])
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.NO_SCRIPTS)

    def test_a_snapshot_with_no_enabled_script_file_is_still_valid(self):
        # The boundary the ruling drew: a revision with nothing enabled publishes nothing by
        # definition, which is every fresh Data Source project. The declaration exists here and
        # is merely disabled, which is the case the snapshot suite's empty-snapshot test does
        # not cover, and both short-circuit before the new rule is reached.
        self.declare('deploy.py', enabled=False)
        revision = self.stage({'deploy.py': b'VALUE = 1\n'})

        result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        self.assertEqual(result.validation_errors, [])

    def test_project_code_raising_while_an_empty_module_is_explained_is_a_failure(self):
        working = self.declare('deploy.py')
        helpers = self.declare('helpers.py')
        # Only the zero-publication diagnostic reads a non-Script class's __mro__.
        source = (
            b'class Opaque(type):\n'
            b'    @property\n'
            b'    def __mro__(cls):\n'
            b"        raise RuntimeError('mro')\n\n\n"
            b'class Helper(metaclass=Opaque):\n'
            b'    pass\n'
        )
        revision = self.stage({'deploy.py': script_source('Deploy'), 'helpers.py': source})

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            result = validate_revision(revision, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.INVALID)
        self.assertEqual(
            result.validation_errors,
            [
                {
                    'source_path': 'helpers.py',
                    'code': 'script_discovery_failed',
                    'message': DISCOVERY_REASON,
                    'exception_type': None,
                    'traceback': None,
                }
            ],
        )
        message = (
            f'Project code in helpers.py raised during validation of revision {revision.pk} of Script Project '
            f'{self.project.pk}.'
        )
        self.assertEqual([record.getMessage() for record in logged.records], [message])
        working.refresh_from_db()
        helpers.refresh_from_db()
        self.assertEqual(working.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)
        self.assertEqual(helpers.discovery_status, FileDiscoveryStatusChoices.FAILED)
        self.assertEqual(helpers.discovery_error, DISCOVERY_REASON)


class ClassificationTestCase(TestCase):
    PREFIX = revision_module_name(uuid.UUID('9f1c6d24-0b2a-4d3e-8f57-2c9a4b6e1d80'), 'a' * 64)

    def wrap(self, cause):
        detail = {'path': 'p.py', 'code': 'script_file_import_failed', 'message': 'm', 'exception_type': 'T'}
        if cause is None:
            return ScriptFileImportError('m', detail)
        try:
            raise ScriptFileImportError('m', detail) from cause
        except ScriptFileImportError as error:
            return error

    def test_the_classification_table(self):
        cases = (
            (None, 'content'),
            (SyntaxError('bad'), 'content'),
            (ModuleNotFoundError('missing', name=f'{self.PREFIX}.helpers'), 'content'),
            (ModuleNotFoundError('missing', name='numpy_absent'), 'content'),
            (ModuleNotFoundError('missing', name='netaddr.absent'), 'environment'),
            (ModuleNotFoundError('missing'), 'content'),
            (ModuleNotFoundError('missing', name=5), 'content'),
            (ImportError('cannot import name', name=self.PREFIX), 'content'),
            (ImportError('plain'), 'content'),
            (StorageError('backend down'), 'environment'),
            (OSError('disk failure'), 'environment'),
            (RuntimeError('project code raised'), 'content'),
            (SystemExit(1), 'content'),
        )
        for cause, expected in cases:
            with self.subTest(cause=type(cause).__name__ if cause else 'None'):
                error = self.wrap(cause)
                self.assertEqual(classify_script_file_error(error), expected)

    def test_a_missing_name_in_an_installed_module_is_content(self):
        # from dcim.models import Devices. The module is there, the name is not, so the author
        # gets an invalid revision naming the typo instead of a failed job with no verdict.
        error = self.wrap(ImportError("cannot import name 'Devices' from 'dcim.models'", name='dcim.models'))
        self.assertEqual(classify_script_file_error(error), 'content')

    def test_a_distribution_this_host_does_not_have_is_content(self):
        # No run on this host can resolve the name, so a verdict naming it is what an operator
        # can act on.
        error = self.wrap(ModuleNotFoundError("No module named 'netaddr_absent'", name='netaddr_absent'))
        self.assertEqual(classify_script_file_error(error), 'content')

    def test_a_missing_submodule_of_an_installed_distribution_is_environment(self):
        # The host has netaddr, so a later run on a repaired host could answer differently.
        error = self.wrap(ModuleNotFoundError("No module named 'netaddr.absent'", name='netaddr.absent'))
        self.assertEqual(classify_script_file_error(error), 'environment')

    def test_a_refused_legacy_import_is_content(self):
        # The compat tier raises a plain ImportError once the host drops a legacy name, and it
        # carries no name the prefix logic could match. Content is what records a verdict.
        error = self.wrap(ImportError('"extras.scripts" is no longer part of NetBox.', name='extras.scripts'))
        self.assertEqual(classify_script_file_error(error), 'content')

    def test_an_absolute_import_of_the_revisions_own_module_is_content(self):
        # "import helpers" instead of "from . import helpers" raises without the revision
        # prefix, so the manifest is what says the author meant their own file.
        error = self.wrap(ModuleNotFoundError('missing', name='helpers'))
        self.assertEqual(
            classify_script_file_error(error, revision_modules={'helpers'}),
            'content',
        )

    def test_the_manifest_wins_over_a_name_the_host_also_has(self):
        # A revision shipping a module that shadows an installed one is the only case where
        # revision_modules changes the answer, since an unresolvable name is content regardless.
        error = self.wrap(ModuleNotFoundError('missing', name='json'))
        self.assertEqual(
            classify_script_file_error(error, revision_modules={'json'}),
            'content',
        )
        self.assertEqual(
            classify_script_file_error(error, revision_modules={'other'}),
            'environment',
        )

    def test_a_submodule_of_the_revisions_own_package_is_content(self):
        error = self.wrap(ModuleNotFoundError('missing', name='pkg.absent'))
        self.assertEqual(
            classify_script_file_error(error, revision_modules={'pkg'}),
            'content',
        )

    def test_top_level_module_names_come_from_the_manifest(self):
        manifest = [
            {'path': 'helpers.py', 'size': 1, 'sha256': 'a' * 64},
            {'path': 'pkg/__init__.py', 'size': 1, 'sha256': 'b' * 64},
            {'path': 'pkg/deep/mod.py', 'size': 1, 'sha256': 'c' * 64},
            {'path': 'notes.txt', 'size': 1, 'sha256': 'd' * 64},
        ]
        self.assertEqual(_top_level_module_names(manifest), {'helpers', 'pkg'})

    def test_the_sanitizer_strips_every_identity_form(self):
        storage_key = '9f1c6d24-0b2a-4d3e-8f57-2c9a4b6e1d80'
        digest = 'b' * 64
        sanitize = build_error_sanitizer(storage_key, digest)
        prefix = revision_module_name(storage_key, digest)
        text = f'{prefix}.tools.deploy failed in {storage_key} at {digest} under {PRIVATE_ROOT}'
        cleaned = sanitize(text)
        for private in (storage_key, uuid.UUID(storage_key).hex, digest, PRIVATE_ROOT):
            self.assertNotIn(private, cleaned)
        self.assertIn('tools.deploy', cleaned)
        self.assertIsNone(sanitize(None))

    def test_the_sanitizer_handles_malformed_digests(self):
        storage_key = '9f1c6d24-0b2a-4d3e-8f57-2c9a4b6e1d80'
        for case, digest in (('malformed', 'x' * 64), ('empty', ''), ('short', 'a')):
            with self.subTest(case=case):
                sanitize = build_error_sanitizer(storage_key, digest)
                prefix = revision_module_name(storage_key, digest)
                self.assertEqual(
                    sanitize(f'{prefix}.tools.deploy failed in {storage_key} at {digest}.'),
                    f'tools.deploy failed in <storage> at {digest}.',
                )

    def test_the_storage_failure_reason_table(self):
        cases = (
            (StorageError('backend text'), STORAGE_REASON),
            (StorageConfigurationError('backend text'), STORAGE_REASON),
            (LocalCacheError('/var/cache/netbox-scripts is not a directory'), STORAGE_REASON),
            (PermissionError(13, 'Permission denied', '/srv/netbox/private'), IO_REASON),
            (ActivationError('refused'), None),
            (RevisionCorruptError('damaged'), None),
            (InvalidModulePathError('invalid-name.py', 'invalid_identifier', 'not importable'), None),
            (ModuleNotFoundError("No module named 'netaddr.absent'"), None),
            (None, None),
        )
        for error, expected in cases:
            with self.subTest(error=type(error).__name__):
                self.assertEqual(validation.storage_failure_reason(error), expected)


class ScriptFilePersistenceTestCase(ValidationTestMixin, TestCase):
    def test_a_row_renamed_since_staging_is_skipped(self):
        # save() refuses a rename now that the identity fields are frozen, so the mismatch
        # is produced through QuerySet.update(), the one route that still reaches it. The
        # persistence guard has to hold on that route too.
        script_file = self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        ScriptFile.objects.filter(pk=script_file.pk).update(source_path='moved.py')
        script_file.refresh_from_db()
        result = validate_revision(revision, job=self.job)
        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.PENDING)
        self.assertIsNone(script_file.last_discovered_revision)

    def test_an_older_run_finishing_late_cannot_overwrite_a_newer_outcome(self):
        script_file = self.declare('deploy.py')
        older = self.stage({'deploy.py': script_source('One')})
        newer = self.stage({'deploy.py': script_source('Two')})
        newer_job = self.make_job()
        real_discover = validation.discover_scripts
        state = {'interleaved': False}

        def interleave(module, **kwargs):
            if not state['interleaved']:
                state['interleaved'] = True
                # The older revision's run pauses here while the newer revision's run
                # starts later and finishes first, writing the module outcome.
                validate_revision(newer, job=newer_job)
            return real_discover(module, **kwargs)

        with mock.patch.object(validation, 'discover_scripts', side_effect=interleave):
            result = validate_revision(older, job=self.job)

        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        script_file.refresh_from_db()
        self.assertEqual(script_file.last_discovered_revision_id, newer.pk)

    def test_an_expired_lease_revalidation_refreshes_its_own_script_file_rows(self):
        script_file = self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        validate_revision(revision, job=self.job)
        script_file.refresh_from_db()
        self.assertEqual(script_file.last_discovered_revision_id, revision.pk)
        # Simulate the terminal write being lost to a crash: back to a stale claim.
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            status=RevisionStatusChoices.VALIDATING,
            validation_started=timezone.now() - timedelta(seconds=2 * VALIDATION_LEASE_SECONDS),
        )
        revision.refresh_from_db()
        result = validate_revision(revision, job=self.make_job())
        self.assertEqual(result.status, RevisionStatusChoices.VALID)
        script_file.refresh_from_db()
        self.assertEqual(script_file.last_discovered_revision_id, revision.pk)
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)


class RevisionValidationJobTestCase(ValidationTestMixin, TestCase):
    def delete_and_clean_up(self):
        self.project.delete()
        cleanup = Job.objects.get(name=ProjectStorageCleanupJob.name)
        ProjectStorageCleanupJob(cleanup).run(**cleanup.data)

    def assert_an_invalid_verdict_keeps_runtime_identities_out_of_the_job(self, source):
        script_file = self.declare('deploy.py')
        storage_key = str(self.project.storage_key)
        revision = self.stage({'deploy.py': source})

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR') as logged:
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)

        job.refresh_from_db()
        revision.refresh_from_db()
        script_file.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(revision.status, RevisionStatusChoices.INVALID)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('The revision is invalid, 1 problem(s) recorded.', job_log)
        persisted = '\n'.join((job_log, job.error, json.dumps(revision.validation_errors), script_file.discovery_error))
        for identity in (storage_key, uuid.UUID(storage_key).hex, revision.digest, str(self.cache_root), PRIVATE_ROOT):
            self.assertNotIn(identity, persisted)
        self.assertIn(str(self.cache_root), str(logged.records[0].exc_info[1]))

    def test_an_immediate_enqueue_validates_the_revision(self):
        script_file = self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        job = RevisionValidationJob.enqueue_validation(revision, immediate=True)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)
        script_file.refresh_from_db()
        self.assertEqual(script_file.discovery_status, FileDiscoveryStatusChoices.DISCOVERED)

    def test_enqueue_persists_the_revision_pk_on_the_job_row(self):
        revision = self.stage(SCRIPT_FILES)
        with self.captureOnCommitCallbacks():
            job = RevisionValidationJob.enqueue_validation(revision)
        job.refresh_from_db()
        self.assertEqual(job.data, {'revision_pk': revision.pk})

    def test_unsafe_routing_fails_the_run_before_touching_the_revision(self):
        revision = self.stage(SCRIPT_FILES)
        runner = RevisionValidationJob(self.make_job())
        with (
            mock.patch.object(jobs.projects.branching, 'unsafe_routing_reason', return_value='Routing is unsafe.'),
            self.assertRaises(JobFailed),
        ):
            runner.run(revision_pk=revision.pk, job_id='later')
        self.assertIn('Routing is unsafe.', str(runner.job.log_entries))
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)

    def test_a_deleted_revision_completes_with_nothing_to_do(self):
        revision = self.stage(SCRIPT_FILES)
        missing_pk = revision.pk
        revision.delete()
        with self.assertNoLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR'):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=missing_pk)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

    def test_a_project_deleted_before_the_claim_completes_with_nothing_to_do(self):
        revision = self.stage(SCRIPT_FILES)

        def delete_then_validate(target, **kwargs):
            self.project.delete()
            return validate_revision(target, **kwargs)

        with (
            mock.patch.object(jobs.projects, 'validate_revision', delete_then_validate),
            self.assertNoLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR'),
        ):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            [f'Revision {revision.pk} no longer exists, nothing to validate.'],
        )

    def test_a_revision_claimed_by_another_job_still_fails(self):
        revision = self.stage(SCRIPT_FILES)
        other = self.make_job()
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            status=RevisionStatusChoices.VALIDATING, validation_job=other, validation_started=timezone.now()
        )

        job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            [
                (
                    'The revision is not claimable for validation. Only a materialized revision or a '
                    'validation whose lease has expired can be claimed.'
                )
            ],
        )

    def test_a_recorded_invalid_verdict_completes_without_a_claim(self):
        self.declare('deploy.py')
        other = self.make_job()
        revision = validate_revision(self.stage({'deploy.py': b'def broken(:\n'}), job=other)

        with mock.patch.object(jobs.projects, 'validate_revision', wraps=validate_revision) as validate:
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        validate.assert_not_called()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries], ['The revision is invalid, 1 problem(s) recorded.']
        )
        recorded = revision.validation_errors
        revision.refresh_from_db()
        self.assertEqual(revision.validation_job, other)
        self.assertEqual(revision.validation_errors, recorded)

    def test_a_verdict_recorded_between_the_read_and_the_claim_completes_the_job(self):
        self.declare('deploy.py')
        other = self.make_job()

        def validated_elsewhere(target, **kwargs):
            validate_revision(ScriptProjectRevision.objects.get(pk=target.pk), job=other)
            return validate_revision(target, **kwargs)

        for files, verdict, messages in (
            (
                SCRIPT_FILES,
                RevisionStatusChoices.VALID,
                [
                    'The revision validated as valid.',
                    'Leaving the active revision unchanged. This source is superseded or needs manual approval.',
                ],
            ),
            (
                {'deploy.py': b'def broken(:\n'},
                RevisionStatusChoices.INVALID,
                ['The revision is invalid, 1 problem(s) recorded.'],
            ),
        ):
            with self.subTest(verdict=verdict):
                revision = self.stage(files)
                with mock.patch.object(jobs.projects, 'validate_revision', validated_elsewhere):
                    job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
                job.refresh_from_db()
                revision.refresh_from_db()

                self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
                self.assertEqual([entry['message'] for entry in job.log_entries], messages)
                self.assertEqual(revision.status, verdict)
                self.assertEqual(revision.validation_job, other)

    def test_a_project_deleted_during_validation_completes_with_nothing_to_do(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        original = validation._finalize

        def delete_then_finalize(target, job, status, validation_errors, discovered_scripts):
            self.project.delete()
            return original(target, job, status, validation_errors, discovered_scripts)

        with (
            mock.patch.object(validation, '_finalize', delete_then_finalize),
            self.assertNoLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR'),
        ):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            [f'Revision {revision.pk} no longer exists, nothing to validate.'],
        )

    def test_a_project_deleted_after_its_verdict_completes_with_nothing_to_activate(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        ScriptProject.objects.filter(pk=self.project.pk).update(
            activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID
        )

        def validate_then_delete(target, **kwargs):
            validated = validate_revision(target, **kwargs)
            self.project.delete()
            return validated

        with (
            mock.patch.object(jobs.projects, 'validate_revision', validate_then_delete),
            self.assertNoLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR'),
        ):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            ['The revision validated as valid.', f'Revision {revision.pk} no longer exists, nothing to activate.'],
        )

    def test_a_project_deleted_and_cleaned_up_before_its_import_completes_with_nothing_to_do(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        key = revision_key(str(self.project.storage_key), revision.digest, 'deploy.py')
        original = validation.import_script_file

        def clean_up_then_import(*args, **kwargs):
            self.delete_and_clean_up()
            return original(*args, **kwargs)

        with (
            mock.patch.object(validation, 'import_script_file', clean_up_then_import),
            self.assertNoLogs('netbox.plugins.netbox_scripts', 'ERROR'),
            self.assertLogs('netbox.plugins.netbox_scripts.storage', 'WARNING') as stored,
        ):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            [f'Revision {revision.pk} no longer exists, nothing to validate.'],
        )
        self.assertEqual(
            stored.output,
            [f'{STORE_WARNING}The stored file "{key}" does not match its manifest entry: missing:deploy.py'],
        )
        self.assertFalse(config.get_storage().exists(key))

    def test_a_project_deleted_and_cleaned_up_before_activation_completes_with_nothing_to_activate(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        key = revision_key(str(self.project.storage_key), revision.digest, 'deploy.py')
        prefix = revision_prefix(str(self.project.storage_key), revision.digest)
        ScriptProject.objects.filter(pk=self.project.pk).update(
            activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID
        )
        original = service.project_lock

        @contextmanager
        def clean_up_then_lock(*args, **kwargs):
            self.delete_and_clean_up()
            with original(*args, **kwargs):
                yield

        with (
            mock.patch.object(service, 'project_lock', clean_up_then_lock),
            self.assertNoLogs('netbox.plugins.netbox_scripts.jobs', 'WARNING'),
            self.assertLogs('netbox.plugins.netbox_scripts.storage', 'WARNING') as stored,
        ):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            ['The revision validated as valid.', f'Revision {revision.pk} no longer exists, nothing to activate.'],
        )
        self.assertEqual(stored.output, [f'{STORE_WARNING}The stored revision at {prefix} is missing.'])
        self.assertFalse(config.get_storage().exists(key))

    def test_a_storage_failure_while_activating_a_deleted_project_completes_with_nothing_to_activate(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)

        def delete_then_fail(target, **kwargs):
            self.project.delete()
            raise StorageError('the backend refused')

        with (
            mock.patch.object(jobs.projects.activation, 'activate_revision', delete_then_fail),
            self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR'),
        ):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            ['The revision validated as valid.', f'Revision {revision.pk} no longer exists, nothing to activate.'],
        )

    def test_a_damaged_revision_of_a_deleted_project_completes_with_nothing_to_do(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)

        def delete_then_refuse(manifest, digest):
            self.project.delete()
            raise RevisionCorruptError('The stored revision is damaged.')

        with (
            mock.patch.object(validation, 'validate_manifest', delete_then_refuse),
            self.assertNoLogs('netbox.plugins.netbox_scripts', 'ERROR'),
        ):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            [f'Revision {revision.pk} no longer exists, nothing to validate.'],
        )

    def test_a_malformed_revision_digest_fails_the_job(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(digest='x' * 64)

        job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()
        revision.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.error, '')
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            [f'Revision validation could not complete and needs another run: {VERIFICATION_REASON}'],
        )
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)

    def test_a_does_not_exist_for_a_surviving_revision_escapes_unchanged(self):
        revision = self.stage(SCRIPT_FILES)
        error = ScriptProjectRevision.DoesNotExist('ScriptProjectRevision matching query does not exist.')

        with mock.patch.object(jobs.projects, 'validate_revision', side_effect=error):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, repr(error))
        self.assertNotIn('no longer exists', str(job.log_entries))

    def test_a_vanished_error_while_activating_a_surviving_revision_escapes_unchanged(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        error = RevisionVanishedError(f'Revision {revision.pk} was deleted while its content was being changed.')

        with mock.patch.object(jobs.projects.activation, 'activate_revision', side_effect=error):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, repr(error))
        self.assertNotIn('no longer exists', str(job.log_entries))

    def test_an_environment_failure_fails_the_job_and_releases_the_claim(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'import netaddr.absent_submodule\n'})

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING'):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)

        job.refresh_from_db()
        revision.refresh_from_db()
        reason = (
            'The script file "deploy.py" failed to import. The module "netaddr.absent_submodule" could not be '
            'imported. Check the Python packages installed on the server.'
        )
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.error, '')
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertEqual(revision.last_validation_failure, reason)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            [f'Revision validation could not complete and needs another run: {reason}'],
        )

    def test_an_environment_import_failure_during_discovery_fails_the_job_and_releases_the_claim(self):
        self.declare('deploy.py')
        storage_key = str(self.project.storage_key)
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b'        import netaddr.absent_submodule\n\n\n'
            b'script_order = Order()\n'
        )
        revision = self.stage({'deploy.py': source})

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING'):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)

        job.refresh_from_db()
        revision.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn(
            'Revision validation could not complete and needs another run: The module "netaddr.absent_submodule" '
            'could not be imported. Check the Python packages installed on the server.',
            job_log,
        )
        self.assertNotIn('Traceback', job_log)
        persisted = '\n'.join((job_log, job.error, revision.last_validation_failure))
        for identity in (storage_key, uuid.UUID(storage_key).hex, revision.digest, str(self.cache_root), PRIVATE_ROOT):
            self.assertNotIn(identity, persisted)

    def test_an_environment_import_failure_during_discovery_keeps_runtime_identities_out_of_the_job(self):
        self.declare('deploy.py')
        storage_key = str(self.project.storage_key)
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b"        raise ModuleNotFoundError(__file__, name='netaddr.absent_submodule')\n\n\n"
            b'script_order = Order()\n'
        )
        revision = self.stage({'deploy.py': source})

        with self.assertLogs('netbox.plugins.netbox_scripts.validation', 'WARNING'):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)

        job.refresh_from_db()
        revision.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.error, '')
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        reason = (
            'The module "netaddr.absent_submodule" could not be imported. Check the Python packages installed on the '
            'server.'
        )
        self.assertEqual(revision.last_validation_failure, reason)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn(f'Revision validation could not complete and needs another run: {reason}', job_log)
        for identity in (storage_key, uuid.UUID(storage_key).hex, revision.digest, str(self.cache_root), PRIVATE_ROOT):
            self.assertNotIn(identity, job_log)

    def test_a_storage_failure_reaches_the_job_log_as_a_fixed_reason(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        runner = RevisionValidationJob(self.make_job())
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/netbox-scripts/deploy.py')

        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR'),
            self.assertRaises(JobFailed),
        ):
            runner.run(revision_pk=revision.pk)

        messages = [entry['message'] for entry in runner.job.log_entries]
        self.assertIn(f'Revision validation could not complete and needs another run: {STORAGE_REASON}', messages)
        self.assertNotIn('/srv/netbox/private', str(runner.job.log_entries))

    def test_a_job_timeout_while_reading_escapes_and_releases_the_claim(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        runner = RevisionValidationJob(self.make_job())
        timeout = JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')

        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=timeout),
            self.assertRaises(JobTimeoutException),
        ):
            runner.run(revision_pk=revision.pk)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertEqual(
            revision.last_validation_failure, 'Revision validation timed out. Check the server logs for details.'
        )

    def test_a_script_import_timeout_keeps_runtime_identities_out_of_the_job(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'import time\ntime.sleep(0)\n' + SCRIPT_FILES['deploy.py']})
        storage_key = str(self.project.storage_key)
        namespace = revision_module_name(storage_key, revision.digest)
        runtime_dir = local_revision_dir(storage_key, revision.digest)
        identities = (storage_key, uuid.UUID(storage_key).hex, revision.digest, str(self.cache_root), PRIVATE_ROOT)
        cases = (
            ('rq', f'Task exceeded maximum timeout value ({VALIDATION_JOB_TIMEOUT} seconds)'),
            ('private', f'Timeout importing {namespace} from {runtime_dir}/deploy.py'),
        )

        for case, message in cases:
            with self.subTest(case=case):
                timeout = JobTimeoutException(message)
                with (
                    mock.patch('time.sleep', side_effect=timeout) as pause,
                    self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR') as logged,
                ):
                    job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)

                pause.assert_called_once_with(0)
                job.refresh_from_db()
                revision.refresh_from_db()
                self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
                self.assertEqual(job.error, "JobTimeoutException('Revision validation timed out.')")
                self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
                self.assertIsNone(revision.validation_job_id)
                job_log = '\n'.join(entry['message'] for entry in job.log_entries)
                self.assertIn('Revision validation timed out and needs another run.', job_log)
                self.assertIn('JobTimeoutException: Revision validation timed out.', job_log)
                persisted = '\n'.join((job_log, job.error, revision.last_validation_failure))
                for identity in identities:
                    self.assertNotIn(identity, persisted)
                self.assertIn(str(runtime_dir), '\n'.join(logged.output))
                self.assertIs(logged.records[0].exc_info[1], timeout)

        job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()
        revision.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)

    def test_a_worker_shutdown_during_import_escapes_and_leaves_the_revision_retryable(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'import time\ntime.sleep(0)\n' + SCRIPT_FILES['deploy.py']})
        runner = RevisionValidationJob(self.make_job())
        shutdown = ShutDownImminentException('shut down imminent (signal: SIGRTMIN)', {})

        with (
            mock.patch('time.sleep', side_effect=shutdown) as pause,
            self.assertRaises(ShutDownImminentException) as raised,
        ):
            runner.run(revision_pk=revision.pk)

        pause.assert_called_once_with(0)
        self.assertIs(raised.exception, shutdown)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertIsNone(revision.validation_started)
        self.assertEqual(revision.validation_errors, [])
        self.assertEqual(validate_revision(revision, job=self.make_job()).status, RevisionStatusChoices.VALID)

    def test_a_worker_shutdown_during_discovery_releases_the_claim(self):
        self.declare('deploy.py')
        source = (
            b'from rq.exceptions import ShutDownImminentException\n'
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b"        raise ShutDownImminentException('shut down imminent (signal: SIGRTMIN)', {})\n\n\n"
            b'script_order = Order()\n'
        )
        revision = self.stage({'deploy.py': source})

        with self.assertRaises(ShutDownImminentException):
            RevisionValidationJob(self.make_job()).run(revision_pk=revision.pk)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertIsNone(revision.validation_started)
        self.assertEqual(revision.validation_errors, [])

    def test_a_worker_shutdown_during_inspection_releases_the_claim(self):
        self.declare('deploy.py')
        source = (
            b'from rq.exceptions import ShutDownImminentException\n'
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Interrupted:\n'
            b'    def __str__(self):\n'
            b"        raise ShutDownImminentException('shut down imminent (signal: SIGRTMIN)', {})\n\n\n"
            b'class Deploy(Script):\n'
            b'    description = Interrupted()\n'
        )
        revision = self.stage({'deploy.py': source})

        with self.assertRaises(ShutDownImminentException):
            RevisionValidationJob(self.make_job()).run(revision_pk=revision.pk)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.MATERIALIZED)
        self.assertIsNone(revision.validation_job_id)
        self.assertIsNone(revision.validation_started)
        self.assertEqual(revision.validation_errors, [])

    def test_system_exit_during_import_is_an_invalid_verdict(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'raise SystemExit(3)\n'})

        RevisionValidationJob(self.make_job()).run(revision_pk=revision.pk)

        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.INVALID)
        self.assertEqual([record['code'] for record in revision.validation_errors], ['script_file_import_failed'])

    def test_project_code_raising_during_discovery_keeps_runtime_identities_out_of_the_job(self):
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Deploy(Script):\n'
            b'    pass\n\n\n'
            b'class Order(list):\n'
            b'    def __iter__(self):\n'
            b'        raise RuntimeError(__file__)\n\n\n'
            b'script_order = Order()\n'
        )
        self.assert_an_invalid_verdict_keeps_runtime_identities_out_of_the_job(source)

    def test_project_code_raising_during_inspection_keeps_runtime_identities_out_of_the_job(self):
        source = (
            b'from netbox_scripts.scripts import Script\n\n\n'
            b'class Loud:\n'
            b'    def __str__(self):\n'
            b'        raise RuntimeError(__file__)\n\n\n'
            b'class Deploy(Script):\n'
            b'    description = Loud()\n'
        )
        self.assert_an_invalid_verdict_keeps_runtime_identities_out_of_the_job(source)

    def test_a_non_timeout_error_from_validation_escapes_unchanged(self):
        revision = self.stage(SCRIPT_FILES)
        error = RuntimeError('database unavailable')

        with mock.patch.object(jobs.projects, 'validate_revision', side_effect=error):
            job = RevisionValidationJob.enqueue(immediate=True, revision_pk=revision.pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, repr(error))

    def test_a_script_file_import_failure_keeps_its_job_log_line(self):
        self.declare('deploy.py')
        revision = self.stage(SCRIPT_FILES)
        runner = RevisionValidationJob(self.make_job())
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/runtime-cache/deploy.py')

        with (
            mock.patch('netbox_scripts.compat._CompatSourceFileLoader.get_data', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.validation', 'ERROR'),
            self.assertRaises(JobFailed),
        ):
            runner.run(revision_pk=revision.pk)

        messages = [entry['message'] for entry in runner.job.log_entries]
        self.assertIn(
            'Revision validation could not complete and needs another run: '
            f'The script file "deploy.py" failed to import. {IO_REASON}',
            messages,
        )
        self.assertNotIn('/srv/netbox/private', str(runner.job.log_entries))

    def test_a_storage_failure_while_activating_reaches_the_job_log_as_a_fixed_reason(self):
        self.declare('deploy.py')
        revision = validate_revision(self.stage(SCRIPT_FILES), job=self.job)
        runner = RevisionValidationJob(self.make_job())
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/netbox-scripts/deploy.py')

        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR') as logged,
            self.assertRaises(JobFailed),
        ):
            runner.run(revision_pk=revision.pk)

        messages = [entry['message'] for entry in runner.job.log_entries]
        self.assertIn(f'The revision validated but could not be activated: {STORAGE_REASON}', messages)
        self.assertNotIn('/srv/netbox/private', str(runner.job.log_entries))
        self.assertIs(logged.records[0].exc_info[1].__cause__, error)

    def test_an_activation_refusal_fails_the_job_with_a_fixed_message(self):
        self.declare('deploy.py')
        revision = validate_revision(self.stage(SCRIPT_FILES), job=self.job)
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(discovered_scripts={})
        ScriptProject.objects.filter(pk=self.project.pk).update(
            activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID
        )
        runner = RevisionValidationJob(self.make_job())

        with (
            self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'WARNING') as logs,
            self.assertRaises(JobFailed),
        ):
            runner.run(revision_pk=revision.pk)

        self.assertEqual(
            [entry['message'] for entry in runner.job.log_entries],
            [
                'The revision validated as valid.',
                'The revision validated but could not be activated. Check the server logs for details.',
            ],
        )
        self.assertEqual(
            logs.output,
            [
                (
                    f'WARNING:netbox.plugins.netbox_scripts.jobs:Revision {revision.pk} of Script Project '
                    f"{self.project.pk} cannot be activated: ActivationError('Revision {revision.pk} cannot be "
                    "activated, its recorded Scripts are unusable: The discovered scripts must be a list.')"
                )
            ],
        )
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)
        self.project.refresh_from_db()
        self.assertIsNone(self.project.active_revision_id)

    def test_a_missing_stored_tree_fails_the_job_with_a_fixed_message(self):
        self.declare('deploy.py')
        revision = validate_revision(self.stage(SCRIPT_FILES), job=self.job)
        ScriptProject.objects.filter(pk=self.project.pk).update(
            activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID
        )
        runner = RevisionValidationJob(self.make_job())

        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=FileNotFoundError),
            self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'WARNING') as logs,
            self.assertRaises(JobFailed),
        ):
            runner.run(revision_pk=revision.pk)

        self.assertEqual(
            [entry['message'] for entry in runner.job.log_entries],
            [
                'The revision validated as valid.',
                'The revision validated but could not be activated. Check the server logs for details.',
            ],
        )
        self.assertEqual(
            logs.output,
            [
                (
                    f'WARNING:netbox.plugins.netbox_scripts.jobs:Revision {revision.pk} of Script Project '
                    f"{self.project.pk} cannot be activated: RevisionCorruptError('The stored revision "
                    f"{revision.short_digest} is missing.')"
                )
            ],
        )
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)
        self.project.refresh_from_db()
        self.assertIsNone(self.project.active_revision_id)

    def test_an_invalid_verdict_completes_the_job(self):
        self.declare('deploy.py')
        revision = self.stage({'deploy.py': b'def broken(:\n'})
        runner = RevisionValidationJob(self.make_job())
        runner.run(revision_pk=revision.pk, job_id='x')
        self.assertIn('invalid', str(runner.job.log_entries))
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.INVALID)

    def test_the_job_timeout_stays_below_the_lease(self):
        self.assertLess(VALIDATION_JOB_TIMEOUT, VALIDATION_LEASE_SECONDS)
