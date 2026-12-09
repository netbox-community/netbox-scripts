import json
import pickle
import tempfile
import unittest
import uuid
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import django_rq
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile, TemporaryUploadedFile
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from redis.exceptions import ConnectionError as RedisConnectionError
from rq.timeouts import JobTimeoutException

from core.choices import JobNotificationChoices, JobStatusChoices
from core.events import OBJECT_CREATED
from core.exceptions import JobFailed
from core.models import Job, ObjectChange, ObjectType
from core.signals import clear_events
from extras.choices import EventRuleActionChoices, LogLevelChoices
from extras.models import EventRule, Tag, Webhook
from netbox.context import current_request
from netbox.context_managers import event_tracking
from netbox.registry import registry
from netbox_scripts.execution.context import PostCommitError, ScriptNotExecutableError, run_script, script_class_context
from netbox_scripts.jobs import NetBoxScriptJob
from netbox_scripts.models import (
    NetBoxScript,
    ScriptFile,
    ScriptProject,
    ScriptProjectRevision,
)
from netbox_scripts.projects.activation import activate_revision, deactivate_revision
from netbox_scripts.projects.validation import validate_revision
from netbox_scripts.runtime.exceptions import LocalCacheError, ScriptResolutionError
from netbox_scripts.runtime.loader import unload_revision
from netbox_scripts.runtime.naming import PRIVATE_ROOT, revision_module_name
from netbox_scripts.scripts import AbortScript, Script
from netbox_scripts.storage import config, service
from netbox_scripts.storage.exceptions import RevisionCorruptError, StorageConfigurationError, StorageError
from netbox_scripts.tests.plugin_testing import IN_MEMORY_STORAGES, discard_tree, purge_namespace
from netbox_scripts.tests.projects.test_validation import IO_REASON, STORAGE_REASON
from netbox_scripts.tests.storage.test_manifest import NATIVE_EXTENSION_REFUSAL
from netbox_scripts.tests.test_branching import branching_installed, fake_branching, fake_contextvars
from utilities.datetime import local_now
from utilities.exceptions import AbortScript as LegacyAbortScript
from utilities.request import NetBoxFakeRequest
from utilities.testing.mixins import RQQueueTestMixin


class Creating(Script):
    """Creates one tag, so a caller can see whether the run committed."""

    def run(self, data, commit):
        Tag.objects.create(name='Created By Script', slug='created-by-script')
        self.saw_commit = commit
        self.log_success('The tag was created.')
        return 'created'


class Aborting(Script):
    """Aborts through this plugin's own AbortScript."""

    def run(self, data, commit):
        raise AbortScript('Nothing left to do.')


class AbortingLegacy(Script):
    """Aborts through the abort exception a script written for the built-in runner raises."""

    def run(self, data, commit):
        raise LegacyAbortScript('Nothing left to do.')


class Failing(Script):
    """Raises an ordinary exception."""

    def run(self, data, commit):
        raise ValueError('the value was wrong')


class CatchingADatabaseError(Script):
    """Catches a duplicate tag's error and carries on, leaving its transaction unable to commit."""

    def run(self, data, commit):
        Tag.objects.create(name='Fresh', slug='fresh')
        try:
            Tag.objects.create(name='Existing', slug='existing')
        except IntegrityError:
            self.log_warning('Tag Existing is already there.')
        return 'done'


class CatchingInASavepoint(Script):
    """Catches the same error around its own atomic block, so its transaction can still commit."""

    def run(self, data, commit):
        Tag.objects.create(name='Fresh', slug='fresh')
        try:
            with transaction.atomic():
                Tag.objects.create(name='Existing', slug='existing')
        except IntegrityError:
            self.log_warning('Tag Existing is already there.')
        return 'done'


class MarkingForRollback(Script):
    """Sets only Django's rollback flag, so PostgreSQL's transaction stays healthy."""

    def run(self, data, commit):
        Tag.objects.create(name='Fresh', slug='fresh')
        transaction.set_rollback(True)
        return 'done'


def fake_request(user):
    """
    Return the shape a queued run carries, which is what copy_safe_request() produces.

    The user is not decoration. Event tracking makes this the current request, and change
    logging then reads the user off it for every object the script touches.
    """
    return NetBoxFakeRequest(
        {
            'META': {},
            'COOKIES': {},
            'POST': {},
            'GET': {},
            'FILES': {},
            'user': user,
            'method': 'POST',
            'path': '/plugins/netbox-scripts/scripts/1/run/',
            'path_info': '/plugins/netbox-scripts/scripts/1/run/',
            'id': uuid.uuid4(),
        }
    )


@contextmanager
def unroutable_probe(*, branch=None):
    """Install branching with the probe model no longer branch-aware, and a branch set or not."""
    # No deactivate_branch on the fake, which is the one state main_schema_only() leaves a branch
    # active in, and therefore the only way a run reaches _execute inside one.
    modules = {**fake_branching(supports_branching=lambda model: False), **fake_contextvars(branch)}
    with branching_installed(modules):
        yield


class ExecutionTestMixin:
    def run_one(self, script_class, *, commit=True, request=None):
        instance = script_class()
        run_script(instance, data={}, commit=commit, request=request)
        return instance

    def levels(self, instance):
        return [record['status'] for record in instance.messages]

    def messages(self, instance):
        return '\n'.join(record['message'] for record in instance.messages)


class CommitBehaviourTestCase(ExecutionTestMixin, TestCase):
    def test_a_committed_run_persists_what_the_script_created(self):
        instance = self.run_one(Creating, commit=True)

        self.assertTrue(Tag.objects.filter(slug='created-by-script').exists())
        self.assertEqual(instance.output, 'created')
        self.assertFalse(instance.failed)

    def test_a_dry_run_leaves_the_database_unchanged(self):
        self.run_one(Creating, commit=False)

        self.assertFalse(Tag.objects.filter(slug='created-by-script').exists())

    def test_a_dry_run_still_hands_the_script_the_commit_flag(self):
        instance = self.run_one(Creating, commit=False)

        self.assertIs(instance.saw_commit, False)

    def test_a_dry_run_still_records_the_log_and_the_output(self):
        instance = self.run_one(Creating, commit=False)

        self.assertEqual(instance.output, 'created')
        self.assertIn('The tag was created.', self.messages(instance))
        self.assertFalse(instance.failed)

    def test_a_dry_run_says_the_changes_were_reverted(self):
        instance = self.run_one(Creating, commit=False)

        self.assertIn('reverted', self.messages(instance))
        # A reverted dry run is not a failed run.
        self.assertFalse(instance.failed)

    def test_a_committed_run_does_not_claim_anything_was_reverted(self):
        instance = self.run_one(Creating, commit=True)

        self.assertNotIn('reverted', self.messages(instance))

    def test_a_database_error_caught_around_a_savepoint_keeps_the_other_changes(self):
        Tag.objects.create(name='Existing', slug='existing')

        instance = self.run_one(CatchingInASavepoint, commit=True)

        self.assertTrue(Tag.objects.filter(slug='fresh').exists())
        self.assertFalse(instance.failed)
        logged = self.messages(instance)
        self.assertIn('Tag Existing is already there.', logged)
        self.assertNotIn('reverted', logged)


class AbortTestCase(ExecutionTestMixin, TestCase):
    def test_an_abort_is_logged_as_a_failure_and_propagates(self):
        instance = Aborting()

        with self.assertRaises(AbortScript):
            run_script(instance, data={}, commit=True)

        self.assertTrue(instance.failed)
        self.assertIn('Nothing left to do.', self.messages(instance))

    def test_an_abort_carries_no_traceback(self):
        instance = Aborting()

        with self.assertRaises(AbortScript):
            run_script(instance, data={}, commit=True)

        self.assertNotIn('Traceback', self.messages(instance))

    def test_the_legacy_abort_is_treated_the_same_way(self):
        # The built-in runner matches its own abort with an exact type check, so the two classes
        # are not interchangeable. A script carried over unchanged raises the other one.
        instance = AbortingLegacy()

        with self.assertRaises(LegacyAbortScript):
            run_script(instance, data={}, commit=True)

        self.assertTrue(instance.failed)
        self.assertIn('Nothing left to do.', self.messages(instance))
        self.assertNotIn('Traceback', self.messages(instance))


class FailureTestCase(ExecutionTestMixin, TestCase):
    def test_an_unexpected_exception_records_its_type_and_traceback(self):
        instance = Failing()

        with self.assertRaises(ValueError):
            run_script(instance, data={}, commit=True)

        self.assertTrue(instance.failed)
        logged = self.messages(instance)
        self.assertIn('ValueError', logged)
        self.assertIn('the value was wrong', logged)
        self.assertIn('Traceback', logged)

    def test_an_unexpected_exception_reverts_what_the_script_wrote(self):
        class PartiallyFailing(Script):
            def run(self, data, commit):
                Tag.objects.create(name='Half Done', slug='half-done')
                raise ValueError('too late')

        with self.assertRaises(ValueError):
            run_script(PartiallyFailing(), data={}, commit=True)

        self.assertFalse(Tag.objects.filter(slug='half-done').exists())

    def test_a_failed_run_says_the_changes_were_reverted(self):
        instance = Failing()

        with self.assertRaises(ValueError):
            run_script(instance, data={}, commit=True)

        self.assertIn('reverted', self.messages(instance))

    def test_a_caught_database_error_fails_the_run_and_reverts_it(self):
        Tag.objects.create(name='Existing', slug='existing')
        instance = CatchingADatabaseError()

        with self.assertRaises(transaction.TransactionManagementError):
            run_script(instance, data={}, commit=True)

        self.assertFalse(Tag.objects.filter(slug='fresh').exists())
        self.assertTrue(instance.failed)
        logged = self.messages(instance)
        self.assertIn('Tag Existing is already there.', logged)
        self.assertIn('unable to commit', logged)
        self.assertIn('reverted', logged)

    def test_a_dry_run_that_caught_a_database_error_fails_too(self):
        Tag.objects.create(name='Existing', slug='existing')
        instance = CatchingADatabaseError()

        with self.assertRaises(transaction.TransactionManagementError):
            run_script(instance, data={}, commit=False)

        self.assertTrue(instance.failed)
        self.assertNotIn('this was a dry run', self.messages(instance))

    def test_a_run_that_marked_its_transaction_for_rollback_fails_and_reverts_it(self):
        instance = MarkingForRollback()

        with self.assertRaises(transaction.TransactionManagementError):
            run_script(instance, data={}, commit=True)

        self.assertFalse(Tag.objects.filter(slug='fresh').exists())
        self.assertTrue(instance.failed)
        logged = self.messages(instance)
        self.assertIn('unable to commit', logged)
        self.assertIn('reverted', logged)


class RequestProcessorTestCase(ExecutionTestMixin, TestCase):
    def processors(self, entered):
        """Return two sentinel processors, the second standing in for event tracking."""

        def plain(request):
            @contextmanager
            def _entered():
                entered.append('plain')
                yield

            return _entered()

        def tracking(request):
            @contextmanager
            def _entered():
                entered.append('tracking')
                yield

            return _entered()

        return plain, tracking

    def run_with_processors(self, entered, *, commit):
        plain, tracking = self.processors(entered)
        with (
            patch('netbox_scripts.execution.context.event_tracking', new=tracking),
            patch.dict('netbox.registry.registry', {'request_processors': [plain, tracking]}, clear=False),
        ):
            run_script(Creating(), data={}, commit=commit, request=None)

    def test_every_processor_runs_for_a_committed_run(self):
        entered = []

        self.run_with_processors(entered, commit=True)

        self.assertEqual(entered, ['plain', 'tracking'])

    def test_event_tracking_is_skipped_for_a_dry_run(self):
        entered = []

        self.run_with_processors(entered, commit=False)

        # A dry run rolls back, so queueing events only to discard them would be wasted work,
        # and any that escaped the discard would describe changes that never happened.
        self.assertEqual(entered, ['plain'])

    def test_a_processor_that_cannot_start_does_not_end_the_run(self):
        entered = []
        plain, tracking = self.processors(entered)

        def broken(request):
            raise RuntimeError('this processor belongs to another plugin')

        instance = Creating()
        with (
            patch('netbox_scripts.execution.context.event_tracking', new=tracking),
            patch.dict('netbox.registry.registry', {'request_processors': [broken, plain]}, clear=False),
            self.assertLogs('netbox.plugins.netbox_scripts.execution', 'WARNING') as logged,
        ):
            run_script(instance, data={}, commit=True)

        self.assertEqual(entered, ['plain'])
        self.assertEqual(instance.output, 'created')
        self.assertIn('broken', logged.output[0])

    def test_event_tracking_failing_to_start_does_end_a_committed_run(self):
        def broken_tracking(request):
            raise RuntimeError('event tracking is unavailable')

        with (
            patch('netbox_scripts.execution.context.event_tracking', new=broken_tracking),
            patch.dict('netbox.registry.registry', {'request_processors': [broken_tracking]}, clear=False),
            self.assertRaises(RuntimeError),
        ):
            run_script(Creating(), data={}, commit=True)

        # A committed run that silently emitted no events would look successful and be wrong.
        self.assertFalse(Tag.objects.filter(slug='created-by-script').exists())

    def test_event_tracking_failing_to_flush_raises_post_commit_error(self):
        @contextmanager
        def failing_flush(request):
            yield
            raise ConnectionError('the queue refused the events')

        instance = Creating()
        with (
            patch('netbox_scripts.execution.context.event_tracking', new=failing_flush),
            patch.dict('netbox.registry.registry', {'request_processors': [failing_flush]}, clear=False),
            self.assertRaises(PostCommitError) as raised,
        ):
            run_script(instance, data={}, commit=True)

        self.assertIsInstance(raised.exception.__cause__, ConnectionError)
        self.assertEqual(str(raised.exception), 'the queue refused the events')
        self.assertTrue(Tag.objects.filter(slug='created-by-script').exists())
        self.assertNotIn('reverted', self.messages(instance))


class RequestContextTestCase(ExecutionTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user(username='runner')
        self.received = []
        clear_events.connect(self.record, dispatch_uid='execution-test')
        self.addCleanup(clear_events.disconnect, self.record, dispatch_uid='execution-test')

    def record(self, sender, **kwargs):
        self.received.append(sender)

    def test_a_committed_run_attributes_its_changes_to_the_requesting_user(self):
        self.run_one(Creating, commit=True, request=fake_request(self.user))

        change = ObjectChange.objects.get(changed_object_id=Tag.objects.get(slug='created-by-script').pk)
        self.assertEqual(change.user, self.user)

    def test_pending_events_are_cleared_when_the_script_raises(self):
        request = fake_request(self.user)

        with self.assertRaises(ValueError):
            run_script(Failing(), data={}, commit=True, request=request)

        self.assertEqual(self.received, [request])

    def test_nothing_is_cleared_when_the_run_succeeds(self):
        self.run_one(Creating, commit=True, request=fake_request(self.user))

        self.assertEqual(self.received, [])

    def test_a_run_without_a_request_clears_nothing_and_still_raises(self):
        with self.assertRaises(ValueError):
            run_script(Failing(), data={}, commit=True, request=None)

        self.assertEqual(self.received, [])

    def test_a_failed_run_leaves_no_current_request_behind(self):
        # A worker outlives the run. Left set, this run's request would attribute every later
        # change in that process to a user who was not there.
        with self.assertRaises(ValueError):
            run_script(Failing(), data={}, commit=True, request=fake_request(self.user))

        self.assertIsNone(current_request.get())

    def test_a_run_nested_in_a_request_gives_that_request_back(self):
        outer = fake_request(self.user)
        current_request.set(outer)
        self.addCleanup(current_request.set, None)

        self.run_one(Creating, commit=True, request=fake_request(self.user))

        self.assertIs(current_request.get(), outer)


class ScriptJobTestMixin:
    """Builds a project that is actually serving a revision, so a script can be run."""

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(STORAGES=IN_MEMORY_STORAGES))
        self.cache_root = Path(tempfile.mkdtemp())
        self.enterContext(
            override_settings(PLUGINS_CONFIG={'netbox_scripts': {'runtime_cache_root': str(self.cache_root)}})
        )
        self.addCleanup(discard_tree, self.cache_root)
        self.addCleanup(purge_namespace)
        self.user = get_user_model().objects.create_user(username='runner')
        self.project = ScriptProject.objects.create(name='Runnable', key='runnable')

    def publish(self, files, script_files=('deploy.py',), activate=True):
        """Stage, validate and optionally activate one tree, returning the revision."""
        for path in script_files:
            ScriptFile.objects.get_or_create(project=self.project, source_path=path, defaults={'enabled': True})
        revision, _ = service.stage_revision(self.project, files)
        revision = validate_revision(revision, job=Job.objects.create(name='validation', job_id=uuid.uuid4()))
        if activate:
            activate_revision(revision)
            self.project.refresh_from_db()
        return revision

    def script(self):
        return NetBoxScript.objects.get(project=self.project)

    def run_job(self, script=None, *, data=None, commit=True, request=None, event=None):
        """Enqueue a run immediately and return the finished Job."""
        return NetBoxScriptJob.enqueue_run(
            script or self.script(),
            data=data if data is not None else {},
            commit=commit,
            request=request,
            user=self.user,
            event=event,
            immediate=True,
        )


MAKES_A_TAG = (
    b'from netbox_scripts.scripts import Script\n'
    b'from extras.models import Tag\n\n\n'
    b'class MakeTag(Script):\n'
    b'    class Meta:\n'
    b"        name = 'Make One Tag'\n\n"
    b'    def run(self, data, commit):\n'
    b"        Tag.objects.create(name='From Revision', slug='from-revision')\n"
    b"        self.log_success('The tag was created.')\n"
    b"        return 'done'\n"
)

RAISES = (
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class Boom(Script):\n'
    b'    def run(self, data, commit):\n'
    b"        raise RuntimeError('the script broke')\n"
)

TIMES_OUT = (
    b'from rq.timeouts import JobTimeoutException\n'
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class TimedOutDeploy(Script):\n'
    b'    def run(self, data, commit):\n'
    b"        raise JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')\n"
)

FAILS_AFTER_ITS_COMMIT = (
    b'from django.db import transaction\n'
    b'from extras.models import Tag\n'
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'def fail():\n'
    b"    raise RuntimeError('the cache write failed after the commit')\n\n\n"
    b'class CommitThenFail(Script):\n'
    b'    def run(self, data, commit):\n'
    b"        Tag.objects.create(name='Kept By Commit', slug='kept-by-commit')\n"
    b'        transaction.on_commit(fail)\n'
    b"        return 'done'\n"
)

# PostgreSQL checks these foreign keys at the commit, so run() returns and the commit fails.
FAILS_AT_ITS_COMMIT = (
    b'from extras.models import Tag, TaggedItem\n'
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class DanglingReference(Script):\n'
    b'    def run(self, data, commit):\n'
    b"        Tag.objects.create(name='Undone At Commit', slug='undone-at-commit')\n"
    b'        TaggedItem.objects.create(tag_id=2147483647, content_type_id=2147483647, object_id=1)\n'
    b"        self.log_info('The Script reached the end of run().')\n"
    b"        return 'done'\n"
)

CATCHES_A_DATABASE_ERROR = (
    b'from django.db import IntegrityError\n'
    b'from extras.models import Tag\n'
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class CatchesADatabaseError(Script):\n'
    b'    def run(self, data, commit):\n'
    b"        Tag.objects.create(name='Fresh', slug='fresh')\n"
    b'        try:\n'
    b"            Tag.objects.create(name='Existing', slug='existing')\n"
    b'        except IntegrityError:\n'
    b"            self.log_warning('Tag Existing is already there.')\n"
    b"        return 'done'\n"
)

# PostgreSQL aborts the transaction at the failed lookup, which Django does not mark for rollback.
CATCHES_A_FAILED_QUERY = (
    b'from django.db import DatabaseError\n'
    b'from extras.models import Tag\n'
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class CatchesAFailedQuery(Script):\n'
    b'    def run(self, data, commit):\n'
    b"        Tag.objects.create(name='Fresh', slug='fresh')\n"
    b'        try:\n'
    b"            Tag.objects.filter(name__regex='(').exists()\n"
    b'        except DatabaseError:\n'
    b"            self.log_warning('The lookup failed.')\n"
    b"        return 'done'\n"
)

# Returns what it was handed, so the binding is asserted through a real run rather than
# by reaching into the instance.
REPORTS_ITS_EVENT = (
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class ReportEvent(Script):\n'
    b'    def run(self, data, commit):\n'
    b'        if self.event is None:\n'
    b"            return 'no event'\n"
    b"        return '{} {}'.format(self.event['event_type'], self.event['object_id'])\n"
)

# One Tag per run, so each run leaves a change to attribute.
REPORTS_ITS_USER = (
    b'from extras.models import Tag\n'
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class ReportUser(Script):\n'
    b'    def run(self, data, commit):\n'
    b'        count = Tag.objects.count()\n'
    b"        Tag.objects.create(name=f'Run {count}', slug=f'run-{count}')\n"
    b'        if self.request is None:\n'
    b"            return 'no request'\n"
    b'        return self.request.user.username\n'
)

CHANGES_ITS_INPUTS = (
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class ChangesInputs(Script):\n'
    b'    def run(self, data, commit):\n'
    b"        data['colours'].append('green')\n"
    b"        data['tag'].name += '!'\n"
    b"        for tag in data['tags']:\n"
    b"            tag.name += '?'\n"
    b"        tags = ', '.join(tag.name for tag in data['tags'])\n"
    b"        return ' / '.join((', '.join(data['colours']), data['tag'].name, tags))\n"
)

READS_A_FILE = (
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class ReadsFile(Script):\n'
    b'    def run(self, data, commit):\n'
    b"        return data['attachment'].read().decode()\n"
)

RETURNS_ITS_PAYLOAD = (
    b'from netbox_scripts.scripts import Script\n\n\n'
    b'class ReturnsPayload(Script):\n'
    b'    def run(self, data, commit):\n'
    b"        return data['blob'].payload.decode()\n"
)


A_SUMMARY = {'version': 1, 'fields': [{'name': 'label', 'label': 'Label', 'state': 'redacted'}]}


# TODO: Remove together with the check in NetBoxScriptJob._run_now().
HAS_JOB_CLASSIFICATION = hasattr(Job, 'source')


class PicklesAtProtocolFiveOnly:
    """An input value only pickle protocol 5 can serialize, which rq uses."""

    def __init__(self, payload):
        self.payload = bytes(payload)

    def __reduce_ex__(self, protocol):
        return PicklesAtProtocolFiveOnly, (pickle.PickleBuffer(self.payload),)


class LoadScriptClassTestCase(ScriptJobTestMixin, TestCase):
    """What script_class_context refuses, and what it refuses to disclose while doing it."""

    def test_a_project_serving_nothing_is_refused_rather_than_dereferenced(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        deactivate_revision(self.project.active_revision)
        script.refresh_from_db()

        with self.assertRaises(ScriptResolutionError) as caught, script_class_context(script):
            pass

        self.assertEqual(caught.exception.code, 'not_serving')

    def test_a_cache_failure_keeps_its_paths_out_of_the_message(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        storage_key = str(self.project.storage_key)
        leaky = f'/var/cache/{storage_key}/{revision.digest}/deploy.py could not be read'

        with (
            patch('netbox_scripts.execution.context.resolve_script_class', side_effect=LocalCacheError(leaky)),
            self.assertRaises(ScriptResolutionError) as caught,
            script_class_context(script),
        ):
            pass

        message = str(caught.exception)
        self.assertNotIn(storage_key, message)
        self.assertNotIn(revision.digest, message)
        self.assertIn('could not be read', message)

    def test_an_error_raised_inside_the_context_escapes_unchanged(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        error = FileNotFoundError(2, 'No such file or directory', '/does/not/exist')

        with self.assertRaises(FileNotFoundError) as caught, script_class_context(self.script()):
            raise error

        self.assertIs(caught.exception, error)
        self.assertEqual(unload_revision(str(self.project.storage_key), revision.digest), ())

    def test_an_os_error_while_resolving_is_still_a_load_failure(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        error = PermissionError(13, 'Permission denied', '/var/cache/netbox-scripts')

        with (
            patch('netbox_scripts.execution.context.resolve_script_class', side_effect=error),
            self.assertRaises(ScriptResolutionError) as caught,
            script_class_context(self.script()),
        ):
            pass

        self.assertEqual(caught.exception.code, 'load_failed')
        self.assertIs(caught.exception.__cause__, error)

    def test_relative_imports_remain_available_during_construction_and_form_building(self):
        source = (
            b'from netbox_scripts.scripts import Script\n'
            b'class Imports(Script):\n'
            b'    def __init__(self, *args, **kwargs):\n'
            b'        from .helper import VALUE\n'
            b'        super().__init__(*args, **kwargs)\n'
            b'        self.value = VALUE\n'
            b'    def as_form(self, *args, **kwargs):\n'
            b'        from .helper import VALUE\n'
            b'        return super().as_form(*args, **kwargs)\n'
        )
        self.publish({'deploy.py': source, 'helper.py': b'VALUE = 42\n'})
        with script_class_context(self.script()) as script_class:
            instance = script_class()
            self.assertEqual(instance.value, 42)
            self.assertIsNotNone(instance.as_form())

    def test_a_job_timeout_while_importing_escapes_unwrapped(self):
        self.publish({'deploy.py': b'import time\ntime.sleep(0)\n' + MAKES_A_TAG})
        script = self.script()
        timeout = JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')

        with (
            patch('time.sleep', side_effect=timeout) as pause,
            self.assertRaises(JobTimeoutException) as caught,
            script_class_context(script),
        ):
            pass

        pause.assert_called_once_with(0)
        self.assertIs(caught.exception, timeout)

    def test_any_other_exception_while_importing_is_still_a_load_failure(self):
        self.publish({'deploy.py': b'import time\ntime.sleep(0)\n' + MAKES_A_TAG})
        script = self.script()
        error = RuntimeError('the module broke')

        with (
            patch('time.sleep', side_effect=error) as pause,
            self.assertRaises(ScriptResolutionError) as caught,
            script_class_context(script),
        ):
            pass

        pause.assert_called_once_with(0)
        self.assertEqual(caught.exception.code, 'load_failed')
        self.assertIs(caught.exception.__cause__.__cause__, error)


class EnqueueRunTestCase(RQQueueTestMixin, ScriptJobTestMixin, TestCase):
    def test_enqueue_pins_the_active_revision_on_the_job(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()

        job = NetBoxScriptJob.enqueue_run(script, data={}, commit=True, user=self.user)

        self.assertEqual(job.object, script)
        self.assertEqual(job.data['revision_id'], revision.pk)
        self.assertEqual(job.data['revision_digest'], revision.digest)
        self.assertEqual(job.data['module_path'], 'deploy')
        self.assertEqual(job.data['class_name'], 'MakeTag')
        self.assertIs(job.data['commit'], True)

    def test_enqueue_is_refused_for_a_script_that_cannot_run(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        script.enabled = False
        script.save()

        with self.assertRaises(ScriptNotExecutableError) as caught:
            NetBoxScriptJob.enqueue_run(script, data={}, commit=True, user=self.user)

        self.assertIn('It is disabled.', str(caught.exception))
        self.assertFalse(Job.objects.filter(object_id=script.pk).exists())

    def test_enqueue_is_refused_when_the_project_serves_no_revision(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        deactivate_revision(revision)
        script.refresh_from_db()

        with self.assertRaises(ScriptNotExecutableError) as caught:
            NetBoxScriptJob.enqueue_run(script, data={}, commit=True, user=self.user)

        # Deactivation retires the script too, so retirement is the condition that holds first.
        self.assertIn('It is retired', str(caught.exception))

    def test_the_notification_policy_comes_from_the_script_metadata(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()

        job = NetBoxScriptJob.enqueue_run(script, data={}, commit=True, user=self.user)

        self.assertEqual(job.notifications, script.notifications_default)

    def test_a_supplied_notification_policy_wins(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        job = NetBoxScriptJob.enqueue_run(
            self.script(),
            data={},
            commit=True,
            user=self.user,
            notifications=JobNotificationChoices.NOTIFICATION_ON_FAILURE,
        )

        self.assertEqual(job.notifications, JobNotificationChoices.NOTIFICATION_ON_FAILURE)

    def test_an_event_payload_is_recorded_on_the_job(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        event = {'event_type': 'object_created', 'object_type': 'dcim.device', 'object_id': 7}

        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user, event=event)

        self.assertEqual(job.data['event'], event)

    def test_a_run_no_event_drove_records_none(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user)

        self.assertIsNone(job.data['event'])

    def test_a_queued_run_records_its_input_summary(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        with self.captureOnCommitCallbacks(execute=True):
            job = NetBoxScriptJob.enqueue_run(
                self.script(), data={}, commit=True, user=self.user, input_summary=A_SUMMARY
            )
        job.refresh_from_db()

        self.assertEqual(job.data['input_summary'], A_SUMMARY)
        self.assertEqual(django_rq.get_queue('default').jobs[0].kwargs['input_summary'], A_SUMMARY)

    def test_a_failed_immediate_run_keeps_its_input_summary(self):
        self.publish({'deploy.py': RAISES})

        job = NetBoxScriptJob.enqueue_run(
            self.script(), data={}, commit=True, user=self.user, input_summary=A_SUMMARY, immediate=True
        )
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(job.data['input_summary'], A_SUMMARY)

    def test_an_immediate_run_never_reaches_the_queue(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        queue = django_rq.get_queue('default')

        # Core queues every non-immediate job from a transaction.on_commit hook, so an
        # implementation reaching that branch would hand the finished run to a worker as well.
        with self.captureOnCommitCallbacks(execute=True):
            job = self.run_job()

        self.assertEqual(queue.count, 0)
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(Tag.objects.filter(slug='from-revision').count(), 1)

    def test_an_immediate_run_starts_from_a_pinned_row(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        seen = {}

        # The pin has to be on the row before the handler starts. Snapshot it there rather
        # than reading call_args later, which holds a reference the pin write mutates.
        def capture(job, *args, **kwargs):
            row = Job.objects.get(pk=job.pk)
            seen['data'] = row.data or {}
            seen['status'] = row.status

        with patch.object(NetBoxScriptJob, 'handle', side_effect=capture):
            self.run_job()

        self.assertEqual(seen['data'].get('revision_id'), revision.pk)
        self.assertEqual(seen['data'].get('revision_digest'), revision.digest)
        self.assertEqual(seen['status'], JobStatusChoices.STATUS_PENDING)

    def test_an_immediate_row_matches_a_queued_row(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        # The immediate branch builds its own row, so parity with the queued construction is
        # pinned rather than trusted.
        queued = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user)
        with patch.object(NetBoxScriptJob, 'handle'):
            immediate = self.run_job()

        own = {'id', 'job_id', 'created'}
        for field in (f.name for f in Job._meta.concrete_fields if f.name not in own):
            self.assertEqual(getattr(immediate, field), getattr(queued, field), field)

    @unittest.skipUnless(HAS_JOB_CLASSIFICATION, 'this NetBox records no Job classification')
    def test_an_immediate_run_records_a_requested_classification(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        seen = {}

        with patch.object(NetBoxScriptJob, 'run', lambda runner, **kwargs: seen.update(kwargs)):
            job = NetBoxScriptJob.enqueue_run(
                self.script(), data={}, commit=True, user=self.user, immediate=True, source='custom', is_system=True
            )
        job.refresh_from_db()

        self.assertEqual(job.source, 'custom')
        self.assertIs(job.is_system, True)
        self.assertEqual(seen['module_path'], 'deploy')
        # As for a queued run, neither reaches run().
        self.assertFalse({'source', 'is_system'} & seen.keys())

    @unittest.skipUnless(HAS_JOB_CLASSIFICATION, 'this NetBox records no Job classification')
    def test_an_immediate_run_of_a_registered_system_job_is_marked_as_one(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        with (
            patch.dict(registry['system_jobs'], {NetBoxScriptJob: {'interval': 60}}),
            patch.object(NetBoxScriptJob, 'handle'),
        ):
            job = self.run_job()
        job.refresh_from_db()

        self.assertIs(job.is_system, True)

    @unittest.skipUnless(HAS_JOB_CLASSIFICATION, 'this NetBox records no Job classification')
    def test_an_immediate_run_keeps_a_requested_classification_over_the_registry(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        with (
            patch.dict(registry['system_jobs'], {NetBoxScriptJob: {'interval': 60}}),
            patch.object(NetBoxScriptJob, 'handle'),
        ):
            job = NetBoxScriptJob.enqueue_run(
                self.script(), data={}, commit=True, user=self.user, immediate=True, is_system=False
            )
        job.refresh_from_db()

        self.assertIs(job.is_system, False)

    def test_an_interrupted_immediate_run_leaves_a_terminated_row(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        # handle() terminates the row for every Exception, so only a torn-down process reaches
        # this path. It starts the row first, which is the state a stopped run is caught in.
        def interrupt(job, *args, **kwargs):
            job.start()
            raise KeyboardInterrupt

        with patch.object(NetBoxScriptJob, 'handle', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.run_job()

        (job,) = Job.objects.filter(object_id=self.script().pk)
        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, 'The run was interrupted.')
        self.assertIsNotNone(job.completed)
        self.assertEqual(job.data['revision_id'], self.project.active_revision.pk)

    def test_an_immediate_recurrence_is_refused(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        for deferral in ({'interval': 60}, {'schedule_at': local_now() + timedelta(hours=1)}):
            with self.subTest(**deferral), self.assertRaises(ValueError):
                NetBoxScriptJob.enqueue_run(
                    self.script(), data={}, commit=True, user=self.user, immediate=True, **deferral
                )

        self.assertFalse(Job.objects.filter(object_id=self.script().pk).exists())

    def test_a_declared_timeout_reaches_the_queued_run(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        script.job_timeout_override = 300
        script.save()

        with patch.object(NetBoxScriptJob, 'enqueue', wraps=NetBoxScriptJob.enqueue) as enqueue:
            NetBoxScriptJob.enqueue_run(script, data={}, commit=True, user=self.user)

        self.assertEqual(enqueue.call_args.kwargs['job_timeout'], 300)

    def test_an_immediate_run_discards_the_declared_timeout(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        script.job_timeout_override = 300
        script.save()
        seen = {}

        with patch.object(NetBoxScriptJob, 'run', lambda runner, **kwargs: seen.update(kwargs)):
            NetBoxScriptJob.enqueue_run(script, data={}, commit=True, user=self.user, immediate=True)

        self.assertEqual(seen['module_path'], 'deploy')
        self.assertNotIn('job_timeout', seen)

    def test_an_immediate_run_inside_an_open_transaction_is_refused(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        with self.assertRaises(RuntimeError), transaction.atomic():
            NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user, immediate=True)

        self.assertFalse(Job.objects.filter(object_id=self.script().pk).exists())


# TransactionTestCase: a second session can only observe rows this one has committed, and under
# TestCase the save is a savepoint a real commit is indistinguishable from.
class ImmediateRunCommitTestCase(ScriptJobTestMixin, TransactionTestCase):
    """Immediate runs commit the Job before execution and Script changes before the request processors exit."""

    @staticmethod
    def visible_to_another_session(pk):
        """Report whether a separate session can see one Job row, which only a commit allows."""
        connection = connections.create_connection(DEFAULT_DB_ALIAS)
        connection.ensure_connection()
        try:
            with connection.cursor() as cursor:
                cursor.execute('SELECT COUNT(*) FROM core_job WHERE id = %s', (pk,))
                return cursor.fetchone()[0] == 1
        finally:
            connection.close()

    def test_the_row_is_visible_to_another_session_while_the_run_executes(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        observed = {}

        def observe(runner, **kwargs):
            observed['visible'] = self.visible_to_another_session(runner.job.pk)

        with patch.object(NetBoxScriptJob, 'run', observe):
            job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=False, user=self.user, immediate=True)

        self.assertTrue(observed['visible'])
        self.assertTrue(self.visible_to_another_session(job.pk))

    def test_a_run_whose_events_cannot_be_queued_reports_its_committed_changes(self):
        refused = 'Error 111 connecting to localhost:6379. Connection refused.'
        self.publish({'deploy.py': MAKES_A_TAG})
        webhook = Webhook.objects.create(name='Tag hook', payload_url='http://localhost:9/hook')
        rule = EventRule.objects.create(
            name='On a new tag',
            event_types=[OBJECT_CREATED],
            action_type=EventRuleActionChoices.WEBHOOK,
            action_object=webhook,
        )
        rule.object_types.set([ObjectType.objects.get_for_model(Tag)])
        queue = MagicMock()
        queue.enqueue.side_effect = RedisConnectionError(refused)

        with patch('extras.event_rules.get_queue', return_value=queue):
            job = self.run_job(request=fake_request(self.user))
        job.refresh_from_db()

        self.assertEqual(queue.enqueue.call_count, 1)
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn(
            'The Script finished and its database changes were committed, but post-commit processing failed: '
            f'{refused}',
            job_log,
        )
        self.assertNotIn('The Script run failed', job_log)
        script_log = '\n'.join(record['message'] for record in job.data['log'])
        self.assertIn('The tag was created.', script_log)
        self.assertIn(f'The database changes were committed, but post-commit processing failed: {refused}', script_log)
        self.assertNotIn('reverted', script_log)
        self.assertTrue(Tag.objects.filter(slug='from-revision').exists())

    def test_a_run_whose_request_processor_fails_on_exit_reports_its_committed_changes(self):
        @contextmanager
        def fails_on_exit(request):
            yield
            raise ValueError('the other processor failed on exit')

        self.publish({'deploy.py': MAKES_A_TAG})

        with patch.dict(
            'netbox.registry.registry', {'request_processors': [event_tracking, fails_on_exit]}, clear=False
        ):
            job = self.run_job(request=fake_request(self.user))
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn(
            'The Script finished and its database changes were committed, but post-commit processing failed: '
            'the other processor failed on exit',
            job_log,
        )
        self.assertNotIn('The Script run failed', job_log)
        script_log = '\n'.join(record['message'] for record in job.data['log'])
        self.assertIn('The tag was created.', script_log)
        self.assertIn(
            'The database changes were committed, but post-commit processing failed: '
            'the other processor failed on exit',
            script_log,
        )
        self.assertNotIn('reverted', script_log)
        self.assertTrue(Tag.objects.filter(slug='from-revision').exists())

    def test_a_failed_commit_callback_keeps_the_changes_and_publishes_their_events(self):
        self.publish({'deploy.py': FAILS_AFTER_ITS_COMMIT})
        webhook = Webhook.objects.create(name='Tag hook', payload_url='http://localhost:9/hook')
        rule = EventRule.objects.create(
            name='On a new tag',
            event_types=[OBJECT_CREATED],
            action_type=EventRuleActionChoices.WEBHOOK,
            action_object=webhook,
        )
        rule.object_types.set([ObjectType.objects.get_for_model(Tag)])
        queue = MagicMock()

        with patch('extras.event_rules.get_queue', return_value=queue):
            job = self.run_job(request=fake_request(self.user))
        job.refresh_from_db()

        tag = Tag.objects.get(slug='kept-by-commit')
        self.assertEqual(queue.enqueue.call_count, 1)
        enqueued = queue.enqueue.call_args.kwargs
        self.assertEqual(enqueued['event_rule'], rule)
        self.assertEqual(enqueued['event_type'], OBJECT_CREATED)
        self.assertEqual(enqueued['data']['id'], tag.pk)
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        script_log = '\n'.join(record['message'] for record in job.data['log'])
        self.assertIn('RuntimeError: the cache write failed after the commit', script_log)
        self.assertIn(
            'The database changes were committed, but post-commit processing failed: '
            'the cache write failed after the commit',
            script_log,
        )
        self.assertNotIn('reverted', script_log)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn(
            'The Script finished and its database changes were committed, but post-commit processing failed: '
            'the cache write failed after the commit',
            job_log,
        )
        self.assertNotIn('The Script run failed', job_log)

    def test_a_refused_commit_is_reported_as_reverted(self):
        self.publish({'deploy.py': FAILS_AT_ITS_COMMIT})

        with patch('netbox.context_managers.flush_events') as flush:
            job = self.run_job(request=fake_request(self.user))
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertFalse(Tag.objects.filter(slug='undone-at-commit').exists())
        script_log = '\n'.join(record['message'] for record in job.data['log'])
        self.assertIn('The Script reached the end of run().', script_log)
        self.assertIn('IntegrityError', script_log)
        self.assertIn('reverted', script_log)
        self.assertNotIn('were committed', script_log)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('The Script run failed: ', job_log)
        self.assertNotIn('were committed', job_log)
        flush.assert_not_called()

    def test_a_callback_and_event_processing_failure_are_both_logged(self):
        self.publish({'deploy.py': FAILS_AFTER_ITS_COMMIT})

        with patch(
            'netbox.context_managers.flush_events',
            side_effect=RuntimeError('event processing failed'),
        ) as flush:
            job = self.run_job(request=fake_request(self.user))
        job.refresh_from_db()

        self.assertTrue(Tag.objects.filter(slug='kept-by-commit').exists())
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        flush.assert_called_once()
        script_log = '\n'.join(record['message'] for record in job.data['log'])
        self.assertIn('RuntimeError: the cache write failed after the commit', script_log)
        self.assertIn('post-commit processing failed: event processing failed', script_log)
        self.assertNotIn('reverted', script_log)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('post-commit processing failed: event processing failed', job_log)
        self.assertNotIn('The Script run failed', job_log)

    def test_a_run_that_caught_a_database_error_fails_and_publishes_nothing(self):
        self.publish({'deploy.py': CATCHES_A_DATABASE_ERROR})
        Tag.objects.create(name='Existing', slug='existing')
        webhook = Webhook.objects.create(name='Tag hook', payload_url='http://localhost:9/hook')
        rule = EventRule.objects.create(
            name='On a new tag',
            event_types=[OBJECT_CREATED],
            action_type=EventRuleActionChoices.WEBHOOK,
            action_object=webhook,
        )
        rule.object_types.set([ObjectType.objects.get_for_model(Tag)])
        queue = MagicMock()

        with patch('extras.event_rules.get_queue', return_value=queue):
            job = self.run_job(request=fake_request(self.user))
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertFalse(Tag.objects.filter(slug='fresh').exists())
        queue.enqueue.assert_not_called()
        script_log = '\n'.join(record['message'] for record in job.data['log'])
        self.assertIn('Tag Existing is already there.', script_log)
        self.assertIn('unable to commit', script_log)
        self.assertIn('reverted', script_log)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('The Script run failed: ', job_log)

    def test_a_run_that_caught_a_failed_query_fails_and_publishes_nothing(self):
        self.publish({'deploy.py': CATCHES_A_FAILED_QUERY})

        with patch('netbox.context_managers.flush_events') as flush:
            job = self.run_job(request=fake_request(self.user))
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertFalse(Tag.objects.filter(slug='fresh').exists())
        flush.assert_not_called()
        script_log = '\n'.join(record['message'] for record in job.data['log'])
        self.assertIn('The lookup failed.', script_log)
        self.assertIn('unable to commit', script_log)


class ScheduledRunTestCase(RQQueueTestMixin, ScriptJobTestMixin, TestCase):
    """
    Deferred and recurring runs, the revision each of them executes, and the inputs each occurrence starts from.

    A one-shot run pins at enqueue, so it executes the source the operator was looking at. A
    recurring run pins nothing, because JobRunner.handle() re-enqueues a periodic job with the
    same kwargs, and a pin carried forward would run one frozen revision forever.
    """

    def occurrence(self, job):
        """Run one occurrence of a recurring job's body and return the runner."""
        # The runner records its result on self.job without saving, because JobRunner.handle()
        # is what terminates and persists. Calling run() directly means reading it in memory.
        runner = NetBoxScriptJob(job)
        runner.run(
            revision_id=None,
            revision_digest=None,
            module_path='deploy',
            class_name='MakeTag',
            data={},
            commit=True,
        )
        return runner

    def schedule_changing_inputs(self, input_summary=None):
        """Publish a Script that changes its inputs and queue it to recur, returning the first Job."""
        self.publish({'deploy.py': CHANGES_ITS_INPUTS})
        Tag.objects.create(name='Beta', slug='beta')
        data = {
            'colours': ['red'],
            'tag': Tag.objects.create(name='Alpha', slug='alpha'),
            'tags': Tag.objects.filter(slug='beta'),
        }
        with self.captureOnCommitCallbacks(execute=True):
            job = NetBoxScriptJob.enqueue_run(
                self.script(), data=data, commit=True, user=self.user, interval=60, input_summary=input_summary
            )
        return job

    def run_queued(self, job):
        """Run the task stored for a Job, so its input crosses rq's pickling, and return the Job as saved."""
        task = django_rq.get_queue(job.queue_name).fetch_job(str(job.job_id))
        with self.captureOnCommitCallbacks(execute=True):
            task.func(*task.args, **task.kwargs)
        job.refresh_from_db()
        return job

    def test_a_deferred_run_reaches_the_worker_with_its_scheduled_time(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        when = local_now() + timedelta(hours=1)

        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user, schedule_at=when)

        self.assertEqual(job.scheduled, when)
        self.assertEqual(job.status, JobStatusChoices.STATUS_SCHEDULED)

    def test_a_deferred_run_still_pins_its_revision(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})

        job = NetBoxScriptJob.enqueue_run(
            self.script(), data={}, commit=True, user=self.user, schedule_at=local_now() + timedelta(hours=1)
        )

        self.assertEqual(job.data['revision_id'], revision.pk)

    def test_a_recurring_run_records_its_interval(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        job = NetBoxScriptJob.enqueue_run(
            self.script(),
            data={},
            commit=True,
            user=self.user,
            schedule_at=local_now() + timedelta(minutes=5),
            interval=60,
        )

        self.assertEqual(job.interval, 60)

    def test_a_recurrence_keeps_a_supplied_notification_policy(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        job = NetBoxScriptJob.enqueue_run(
            self.script(),
            data={},
            commit=True,
            user=self.user,
            schedule_at=local_now() + timedelta(minutes=5),
            interval=60,
            notifications=JobNotificationChoices.NOTIFICATION_ON_FAILURE,
        )

        self.assertEqual(job.notifications, JobNotificationChoices.NOTIFICATION_ON_FAILURE)

    def test_a_recurring_run_pins_no_revision(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        job = NetBoxScriptJob.enqueue_run(
            self.script(),
            data={},
            commit=True,
            user=self.user,
            schedule_at=local_now() + timedelta(minutes=5),
            interval=60,
        )

        self.assertIsNone(job.data['revision_id'])
        self.assertIsNone(job.data['revision_digest'])

    def test_a_recurring_occurrence_runs_the_revision_active_at_the_time(self):
        # The behaviour the absent pin exists to produce: a project that activates new source
        # between occurrences runs the new source on the next one.
        self.publish({'deploy.py': MAKES_A_TAG})
        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user, interval=60)
        replacement = self.publish({'deploy.py': MAKES_A_TAG.replace(b'From Revision', b'From Replacement')})

        runner = self.occurrence(job)

        self.assertEqual(runner.job.data['revision_digest'], replacement.digest)
        self.assertTrue(Tag.objects.filter(name='From Replacement').exists())

    def test_a_recurring_occurrence_fails_when_the_project_serves_nothing(self):
        # Failing loudly beats silently running whatever was last active.
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user, interval=60)
        deactivate_revision(revision)

        with self.assertRaises(JobFailed):
            self.occurrence(job)

    def test_a_recurring_occurrence_records_its_revision_before_importing_it(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user, interval=60)

        with self.assertRaises(JobFailed):
            NetBoxScriptJob(job).run(
                revision_id=None,
                revision_digest=None,
                module_path='deploy',
                class_name='Vanished',
                data={},
                commit=True,
            )
        job.refresh_from_db()

        self.assertEqual(job.data['revision_id'], revision.pk)
        self.assertEqual(job.data['revision_digest'], revision.digest)

    def test_the_core_recurring_successor_keeps_its_envelope_and_refreshes_timeout(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        script.job_timeout_override = 300
        script.save()
        with patch('core.models.jobs.django_rq.get_queue') as get_queue:
            with self.captureOnCommitCallbacks(execute=True):
                job = NetBoxScriptJob.enqueue_run(script, data={}, commit=False, user=self.user, interval=60)
            NetBoxScript.objects.filter(
                pk=script.pk,
            ).update(job_timeout_override=900, notifications_default_override='never')
            with self.captureOnCommitCallbacks(execute=True):
                NetBoxScriptJob.handle(
                    job=job,
                    revision_id=None,
                    revision_digest=None,
                    module_path='deploy',
                    class_name='MakeTag',
                    data={},
                    commit=False,
                    event=None,
                )
            job.refresh_from_db()
            self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
            successor = Job.objects.filter(object_id=script.pk, object_type=job.object_type).exclude(pk=job.pk).get()
            self.assertEqual(successor.data['module_path'], 'deploy')
            self.assertEqual(successor.data['class_name'], 'MakeTag')
            self.assertFalse(successor.data['commit'])
            self.assertIn('event', successor.data)
            self.assertIsNone(successor.data['revision_id'])
            self.assertEqual(get_queue.return_value.enqueue_at.call_args.kwargs['job_timeout'], 900)
            self.assertEqual(job.notifications, 'always')
            self.assertEqual(successor.notifications, 'never')

    def test_the_core_recurring_successor_keeps_an_explicit_notification_policy(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        with patch('core.models.jobs.django_rq.get_queue'):
            with self.captureOnCommitCallbacks(execute=True):
                job = NetBoxScriptJob.enqueue_run(
                    script,
                    data={},
                    commit=False,
                    user=self.user,
                    interval=60,
                    notifications=JobNotificationChoices.NOTIFICATION_ON_FAILURE,
                )
            NetBoxScript.objects.filter(pk=script.pk).update(notifications_default_override='never')
            with self.captureOnCommitCallbacks(execute=True):
                NetBoxScriptJob.handle(
                    job=job,
                    revision_id=None,
                    revision_digest=None,
                    module_path='deploy',
                    class_name='MakeTag',
                    data={},
                    commit=False,
                    event=None,
                    # The queue delivers what enqueue() recorded, so the test has to supply it too.
                    notifications_inherited=False,
                )
            successor = Job.objects.filter(object_id=script.pk, object_type=job.object_type).exclude(pk=job.pk).get()
            self.assertEqual(job.notifications, JobNotificationChoices.NOTIFICATION_ON_FAILURE)
            self.assertEqual(successor.notifications, JobNotificationChoices.NOTIFICATION_ON_FAILURE)

    def test_a_successor_of_a_schedule_queued_without_a_summary_records_none(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        with patch('core.models.jobs.django_rq.get_queue'):
            with self.captureOnCommitCallbacks(execute=True):
                job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user, interval=60)
            with self.captureOnCommitCallbacks(execute=True):
                NetBoxScriptJob.handle(
                    job=job,
                    revision_id=None,
                    revision_digest=None,
                    module_path='deploy',
                    class_name='MakeTag',
                    data={},
                    commit=True,
                    event=None,
                )
        successor = NetBoxScriptJob.get_jobs(self.script()).exclude(pk=job.pk).get()

        self.assertIsNone(successor.data['input_summary'])

    def test_the_core_recurring_successor_is_declined_when_the_recorded_settings_went_bad(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        with patch('core.models.jobs.django_rq.get_queue'):
            with self.captureOnCommitCallbacks(execute=True):
                job = NetBoxScriptJob.enqueue_run(script, data={}, commit=False, user=self.user, interval=60)
            NetBoxScript.objects.filter(pk=script.pk).update(
                metadata={**script.metadata, 'job_timeout': 'not-a-duration'}
            )
            with self.captureOnCommitCallbacks(execute=True), self.assertLogs('netbox.jobs', level='ERROR') as logs:
                NetBoxScriptJob.handle(
                    job=job,
                    revision_id=None,
                    revision_digest=None,
                    module_path='deploy',
                    class_name='MakeTag',
                    data={},
                    commit=False,
                    event=None,
                )
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertTrue(any('not rescheduled' in line for line in logs.output))
        self.assertFalse(
            Job.objects.filter(object_id=script.pk, object_type=job.object_type).exclude(pk=job.pk).exists()
        )

    def test_a_recurrence_carrying_an_upload_in_its_input_is_refused(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        before = Job.objects.count()

        with self.assertRaises(ValidationError):
            NetBoxScriptJob.enqueue_run(
                self.script(),
                data={'attachment': SimpleUploadedFile('notes.txt', b'hello')},
                commit=True,
                user=self.user,
                interval=60,
            )

        self.assertEqual(Job.objects.count(), before)

    def test_a_recurrence_carrying_an_upload_in_a_plain_request_mapping_is_refused(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        request = fake_request(self.user)
        request.FILES = {'attachment': SimpleUploadedFile('notes.txt', b'hello')}
        before = Job.objects.count()

        with self.assertRaises(ValidationError):
            NetBoxScriptJob.enqueue_run(
                self.script(), data={}, commit=True, user=self.user, request=request, interval=60
            )

        self.assertEqual(Job.objects.count(), before)

    def test_the_core_recurring_successor_is_declined_when_it_would_carry_an_upload(self):
        # Only a schedule queued before this refusal existed can hand its successor an upload.
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        with patch('core.models.jobs.django_rq.get_queue'):
            with self.captureOnCommitCallbacks(execute=True):
                job = NetBoxScriptJob.enqueue_run(script, data={}, commit=False, user=self.user, interval=60)
            with self.captureOnCommitCallbacks(execute=True), self.assertLogs('netbox.jobs', level='ERROR') as logs:
                NetBoxScriptJob.handle(
                    job=job,
                    revision_id=None,
                    revision_digest=None,
                    module_path='deploy',
                    class_name='MakeTag',
                    data={'attachment': SimpleUploadedFile('notes.txt', b'hello')},
                    commit=False,
                    event=None,
                )
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertTrue(any('not supported for recurring runs' in line for line in logs.output))
        self.assertFalse(
            Job.objects.filter(object_id=script.pk, object_type=job.object_type).exclude(pk=job.pk).exists()
        )

    def test_each_occurrence_starts_from_the_submitted_inputs(self):
        job = self.schedule_changing_inputs()
        outputs = []
        for _occurrence in range(3):
            job = self.run_queued(job)
            outputs.append(job.data['output'])
            job = NetBoxScriptJob.get_jobs(self.script()).get(status=JobStatusChoices.STATUS_SCHEDULED)

        self.assertEqual(outputs, ['red, green / Alpha! / Beta?'] * 3)

    def test_a_selection_reaches_the_run_as_it_was_queued(self):
        job = self.schedule_changing_inputs()
        Tag.objects.filter(slug='beta').update(name='Renamed')

        job = self.run_queued(job)

        self.assertEqual(job.data['output'], 'red, green / Alpha! / Beta?')

    def test_each_occurrence_records_the_summary_its_schedule_was_queued_with(self):
        job = self.schedule_changing_inputs(input_summary=A_SUMMARY)
        for _occurrence in range(2):
            job = self.run_queued(job)
            self.assertEqual(job.data['input_summary'], A_SUMMARY)
            job = NetBoxScriptJob.get_jobs(self.script()).get(status=JobStatusChoices.STATUS_SCHEDULED)
            self.assertEqual(job.data['input_summary'], A_SUMMARY)

    def test_an_input_only_protocol_five_pickles_still_reaches_the_run(self):
        self.publish({'deploy.py': RETURNS_ITS_PAYLOAD})
        with self.captureOnCommitCallbacks(execute=True):
            job = NetBoxScriptJob.enqueue_run(
                self.script(),
                data={'blob': PicklesAtProtocolFiveOnly(b'queued')},
                commit=True,
                user=self.user,
                interval=60,
            )

        job = self.run_queued(job)

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['output'], 'queued')

    def test_each_occurrence_queued_without_a_request_is_attributed_to_its_owner(self):
        self.publish({'deploy.py': REPORTS_ITS_USER})
        # Queued as the migration recreates a schedule, with an owner and no request.
        with self.captureOnCommitCallbacks(execute=True):
            job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user, interval=60)
        outputs = []
        for _occurrence in range(2):
            job = self.run_queued(job)
            outputs.append(job.data['output'])
            job = NetBoxScriptJob.get_jobs(self.script()).get(status=JobStatusChoices.STATUS_SCHEDULED)
        changes = ObjectChange.objects.filter(changed_object_type=ObjectType.objects.get_for_model(Tag))

        self.assertEqual(outputs, ['runner', 'runner'])
        self.assertEqual([change.user for change in changes], [self.user, self.user])
        self.assertEqual(len({change.request_id for change in changes}), 2)

    def test_a_schedule_queued_without_a_request_ends_when_its_owner_is_deleted(self):
        self.publish({'deploy.py': REPORTS_ITS_USER})
        owner = get_user_model().objects.create_user(username='departed')
        with self.captureOnCommitCallbacks(execute=True):
            job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=owner, interval=60)
        owner.delete()

        job = self.run_queued(job)

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIsNone(job.user_id)
        self.assertEqual(job.interval, 60)
        self.assertFalse(Tag.objects.filter(slug='run-0').exists())
        logged = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('The user who requested this run no longer exists', logged)
        self.assertIn('The user who requested this schedule no longer exists', logged)
        self.assertFalse(NetBoxScriptJob.get_jobs(self.script()).exclude(pk=job.pk).exists())

    def test_a_disabled_schedule_whose_owner_is_deleted_queues_no_successor(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        owner = get_user_model().objects.create_user(username='departed')
        with self.captureOnCommitCallbacks(execute=True):
            job = NetBoxScriptJob.enqueue_run(script, data={}, commit=True, user=owner, interval=60)
        NetBoxScript.objects.filter(pk=script.pk).update(enabled=False)
        owner.delete()

        job = self.run_queued(job)

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIsNone(job.user_id)
        logged = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('The user who requested this run no longer exists', logged)
        self.assertNotIn('was disabled after this run was requested', logged)
        self.assertIn('The user who requested this schedule no longer exists', logged)
        self.assertFalse(NetBoxScriptJob.get_jobs(script).exclude(pk=job.pk).exists())

    def test_a_deferred_run_whose_owner_is_deleted_fails_without_its_owner(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        owner = get_user_model().objects.create_user(username='departed')
        with self.captureOnCommitCallbacks(execute=True):
            job = NetBoxScriptJob.enqueue_run(
                self.script(), data={}, commit=True, user=owner, schedule_at=local_now() + timedelta(hours=1)
            )
        owner.delete()

        job = self.run_queued(job)

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIsNone(job.user_id)
        self.assertFalse(Tag.objects.filter(slug='from-revision').exists())
        logged = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('The user who requested this run no longer exists', logged)

    def test_an_ownerless_schedule_still_runs_and_recurs(self):
        self.publish({'deploy.py': REPORTS_ITS_USER})
        with self.captureOnCommitCallbacks(execute=True):
            job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, interval=60)

        job = self.run_queued(job)

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['output'], 'no request')
        successor = NetBoxScriptJob.get_jobs(self.script()).get(status=JobStatusChoices.STATUS_SCHEDULED)
        self.assertIsNone(successor.user_id)

    def test_a_stale_task_for_a_deleted_job_is_skipped_when_its_owner_is_gone(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        owner = get_user_model().objects.create_user(username='departed')
        with self.captureOnCommitCallbacks(execute=True):
            job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=owner, interval=60)
        task = django_rq.get_queue(job.queue_name).fetch_job(str(job.job_id))
        # A queryset delete keeps the task, as a worker can still receive one after the Job is gone.
        Job.objects.filter(pk=job.pk).delete()
        owner.delete()

        with self.assertLogs('netbox.jobs', level='WARNING'):
            task.func(*task.args, **task.kwargs)

        self.assertFalse(NetBoxScriptJob.get_jobs(self.script()).exists())
        self.assertFalse(Tag.objects.filter(slug='from-revision').exists())


class ScheduledRunCommitTestCase(RQQueueTestMixin, ScriptJobTestMixin, TransactionTestCase):
    """Test queued execution with foreign-key checks enforced at commit time."""

    def test_a_schedule_queued_with_a_request_ends_failed_when_its_owner_is_deleted(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        owner = get_user_model().objects.create_user(username='departed')
        job = NetBoxScriptJob.enqueue_run(
            self.script(), data={}, commit=True, user=owner, request=fake_request(owner), interval=60
        )
        owner.delete()

        self.run_rq_jobs(job.queue_name)

        job = Job.objects.get(pk=job.pk)
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIsNotNone(job.completed)
        self.assertIsNone(job.user_id)
        self.assertEqual(job.interval, 60)
        self.assertFalse(Tag.objects.filter(slug='from-revision').exists())
        self.assertNotIn('output', job.data)
        logged = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('The user who requested this run no longer exists', logged)
        self.assertIn('The user who requested this schedule no longer exists', logged)
        self.assertFalse(NetBoxScriptJob.get_jobs(self.script()).exclude(pk=job.pk).exists())


class RunJobTestCase(ScriptJobTestMixin, TestCase):
    def test_a_run_executes_the_script_and_records_its_log(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})

        job = self.run_job()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertTrue(Tag.objects.filter(slug='from-revision').exists())
        self.assertEqual(job.data['output'], 'done')
        self.assertEqual(job.data['revision_digest'], revision.digest)
        self.assertIn('The tag was created.', [record['message'] for record in job.data['log']])

    def test_a_dry_run_changes_nothing_and_still_records(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        job = self.run_job(commit=False)

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertFalse(Tag.objects.filter(slug='from-revision').exists())
        self.assertEqual(job.data['output'], 'done')

    def test_the_event_reaches_the_running_script(self):
        self.publish({'deploy.py': REPORTS_ITS_EVENT})

        job = self.run_job(event={'event_type': 'object_updated', 'object_id': 3})

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['output'], 'object_updated 3')

    def test_a_script_nobody_triggered_sees_no_event(self):
        self.publish({'deploy.py': REPORTS_ITS_EVENT})

        job = self.run_job()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['output'], 'no event')

    def test_an_event_driven_run_without_a_request_stays_unattributed(self):
        self.publish({'deploy.py': REPORTS_ITS_USER})

        # Arrives as a Job lifecycle Event Rule's run does, with the Job's user and no request.
        job = self.run_job(event={'event_type': 'job_completed', 'object_id': 3})

        self.assertEqual(job.data['output'], 'no request')
        self.assertFalse(ObjectChange.objects.filter(changed_object_id=Tag.objects.get(slug='run-0').pk).exists())

    def test_the_pinned_revision_runs_even_when_a_newer_one_is_active(self):
        first = self.publish({'deploy.py': MAKES_A_TAG})
        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user)
        # A second revision replaces the first between the enqueue and the run.
        second = self.publish({'deploy.py': MAKES_A_TAG + b'\n# a later revision\n'})
        self.assertNotEqual(first.digest, second.digest)
        self.assertEqual(self.project.active_revision_id, second.pk)

        NetBoxScriptJob.handle(job, **job.data, data={}, request=None)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['revision_digest'], first.digest)

    def test_a_run_whose_revision_was_deleted_fails_the_job(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user)
        payload = dict(job.data)
        ScriptProjectRevision.objects.filter(pk=revision.pk).delete()

        NetBoxScriptJob.handle(job, **payload, data={}, request=None)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)

    def test_a_run_whose_class_is_no_longer_published_fails_the_job(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user)
        payload = dict(job.data, class_name='Vanished')

        NetBoxScriptJob.handle(job, **payload, data={}, request=None)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        logged = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('cannot supply deploy.Vanished', logged)
        self.assertNotIn('The Script run failed', logged)

    def test_a_script_that_raises_fails_the_job_and_keeps_its_log(self):
        sources = (
            ('RuntimeError', RAISES),
            ('OSError', RAISES.replace(b'RuntimeError', b'OSError')),
            ('ConnectionRefusedError', RAISES.replace(b'RuntimeError', b'ConnectionRefusedError')),
            ('FileNotFoundError', RAISES.replace(b'RuntimeError', b'FileNotFoundError')),
            (
                'ConnectionError',
                b'from requests.exceptions import ConnectionError\n'
                + RAISES.replace(b'RuntimeError', b'ConnectionError'),
            ),
        )
        for exception, source in sources:
            with self.subTest(exception=exception):
                revision = self.publish({'deploy.py': source})

                job = self.run_job()
                job.refresh_from_db()

                self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
                logged = '\n'.join(record['message'] for record in job.data['log'])
                self.assertIn(f'{exception}: the script broke', logged)
                self.assertIn('Traceback (most recent call last)', logged)
                job_log = '\n'.join(entry['message'] for entry in job.log_entries)
                self.assertIn('The Script run failed: the script broke', job_log)
                self.assertNotIn('could not reach the source', job_log)
                self.assertEqual(unload_revision(str(self.project.storage_key), revision.digest), ())

    def test_a_post_commit_error_the_script_raises_is_reported_as_unfinished(self):
        self.publish(
            {
                'deploy.py': (
                    b'from extras.models import Tag\n'
                    b'from netbox_scripts.execution.context import PostCommitError\n'
                    b'from netbox_scripts.scripts import Script\n\n\n'
                    b'class Forges(Script):\n'
                    b'    def run(self, data, commit):\n'
                    b"        Tag.objects.create(name='Forged', slug='forged')\n"
                    b"        raise PostCommitError('raised by the Script')\n"
                )
            }
        )

        for commit in (True, False):
            with self.subTest(commit=commit):
                job = self.run_job(commit=commit, request=fake_request(self.user))
                job.refresh_from_db()

                self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
                job_log = '\n'.join(entry['message'] for entry in job.log_entries)
                self.assertIn('The Script run failed: raised by the Script', job_log)
                script_log = '\n'.join(record['message'] for record in job.data['log'])
                self.assertIn('reverted', script_log)
                self.assertNotIn('were committed', script_log)
                self.assertFalse(Tag.objects.filter(slug='forged').exists())

    def test_a_source_access_failure_is_reported_as_a_source_failure(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        failures = (
            ('config.get_storage', StorageConfigurationError, STORAGE_REASON),
            ('resolve_script_class', StorageError, STORAGE_REASON),
            ('resolve_script_class', LocalCacheError, STORAGE_REASON),
            ('resolve_script_class', OSError, IO_REASON),
        )
        for target, exception, reason in failures:
            error = exception('the source is unavailable')
            with (
                self.subTest(exception=exception.__name__),
                patch(f'netbox_scripts.jobs.scripts.{target}', side_effect=error),
                self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR') as logged,
            ):
                job = self.run_job()
                job.refresh_from_db()

                self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
                job_log = '\n'.join(entry['message'] for entry in job.log_entries)
                self.assertIn(f'The run could not reach the source it was pinned to: {reason}', job_log)
                self.assertNotIn('the source is unavailable', job_log)
                self.assertNotIn('The Script run failed', job_log)
                self.assertFalse(Tag.objects.filter(slug='from-revision').exists())
                self.assertIs(logged.records[0].exc_info[1], error)

    def test_a_backend_read_failure_reaches_the_job_log_as_a_fixed_reason(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        empty_cache = Path(tempfile.mkdtemp())
        self.addCleanup(discard_tree, empty_cache)
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/netbox-scripts/deploy.py')

        with (
            override_settings(PLUGINS_CONFIG={'netbox_scripts': {'runtime_cache_root': str(empty_cache)}}),
            patch.object(config.get_storage(), 'open', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR') as logged,
        ):
            job = self.run_job()
            job.refresh_from_db()

            self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
            self.assertIn(
                f'The run could not reach the source it was pinned to: {STORAGE_REASON}',
                [entry['message'] for entry in job.log_entries],
            )
            serialized = json.dumps(job.data) + str(job.log_entries)
            for private in ('/srv/netbox/private', str(self.project.storage_key)):
                self.assertNotIn(private, serialized)
        self.assertIs(logged.records[0].exc_info[1].__cause__, error)

    def test_a_job_timeout_while_reading_the_source_is_logged_as_the_timeout(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        empty_cache = Path(tempfile.mkdtemp())
        self.addCleanup(discard_tree, empty_cache)
        timeout = JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')

        with (
            override_settings(PLUGINS_CONFIG={'netbox_scripts': {'runtime_cache_root': str(empty_cache)}}),
            patch.object(config.get_storage(), 'open', side_effect=timeout),
        ):
            job = self.run_job()
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn(f'The Script run failed: {timeout}', job_log)
        self.assertNotIn('could not reach the source', job_log)
        self.assertNotIn(revision.digest, job_log)
        self.assertFalse(Tag.objects.filter(slug='from-revision').exists())
        storage_key = str(self.project.storage_key)
        serialized = json.dumps(job.data) + job_log
        for private in (storage_key, uuid.UUID(storage_key).hex, PRIVATE_ROOT, str(empty_cache)):
            self.assertNotIn(private, serialized)

    def test_a_job_timeout_inside_the_script_fails_the_run_without_storage_identities(self):
        revision = self.publish({'deploy.py': TIMES_OUT})

        job = self.run_job()
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        job_log = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('The Script run failed: Task exceeded maximum timeout value (300 seconds)', job_log)
        run_log = '\n'.join(record['message'] for record in job.data['log'])
        self.assertIn('JobTimeoutException: Task exceeded maximum timeout value (300 seconds)', run_log)
        self.assertIn('Traceback (most recent call last)', run_log)
        self.assertNotIn(revision.digest, run_log + job_log)
        storage_key = str(self.project.storage_key)
        serialized = json.dumps(job.data) + job_log
        for private in (storage_key, uuid.UUID(storage_key).hex, PRIVATE_ROOT, str(self.cache_root)):
            self.assertNotIn(private, serialized)

    def test_a_corrupt_revision_is_reported_as_a_resolution_failure(self):
        self.publish({'deploy.py': MAKES_A_TAG})

        with patch(
            'netbox_scripts.jobs.scripts.resolve_script_class', side_effect=RevisionCorruptError('the tree is damaged')
        ):
            job = self.run_job()
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        logged = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn('cannot supply deploy.MakeTag: the tree is damaged', logged)
        self.assertNotIn('could not reach the source', logged)

    def test_a_revision_holding_a_native_extension_module_no_longer_runs(self):
        with patch('netbox_scripts.storage.paths._NATIVE_EXTENSION_SUFFIXES', ()):
            self.publish({'deploy.py': MAKES_A_TAG, 'helper.so': b'\x7fELF'})

        job = self.run_job()
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        logged = '\n'.join(entry['message'] for entry in job.log_entries)
        self.assertIn(f'cannot supply deploy.MakeTag: {NATIVE_EXTENSION_REFUSAL}', logged)
        self.assertNotIn('could not reach the source', logged)
        self.assertFalse(Tag.objects.filter(slug='from-revision').exists())

    def test_the_job_log_carries_no_storage_identities(self):
        # An unhandled exception records its traceback, and the frame is a file in the runtime
        # cache, so the raw text names the storage key, the digest and the local cache path.
        self.publish({'deploy.py': RAISES})

        job = self.run_job()

        serialized = json.dumps(job.data) + str(job.log_entries)
        self.assertIn('the script broke', serialized)
        storage_key = str(self.project.storage_key)
        for private in (storage_key, uuid.UUID(storage_key).hex, PRIVATE_ROOT, str(self.cache_root)):
            self.assertNotIn(private, serialized)
        # The digest is deliberately not on that list. It is the pin, and a finished Job has to
        # say which revision it ran.
        self.assertEqual(job.data['revision_digest'], self.project.active_revision.digest)

    def test_the_revision_is_unloaded_after_a_run(self):
        import sys

        revision = self.publish({'deploy.py': MAKES_A_TAG})
        prefix = revision_module_name(str(self.project.storage_key), revision.digest)

        self.run_job()

        # Each run imports fresh, so module-level state cannot carry from one run to the next.
        self.assertFalse([name for name in sys.modules if name == prefix or name.startswith(f'{prefix}.')])

    def test_uploaded_files_reach_the_script_data(self):
        self.publish({'deploy.py': READS_A_FILE})
        request = fake_request(self.user)
        request.FILES = {'attachment': SimpleUploadedFile('notes.txt', b'file content')}

        job = self.run_job(request=request)

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['output'], 'file content')

    def test_an_immediate_run_still_reads_a_disk_backed_upload(self):
        self.publish({'deploy.py': READS_A_FILE})
        upload = TemporaryUploadedFile('notes.txt', 'text/plain', 12, 'utf-8')
        self.addCleanup(upload.close)
        upload.write(b'file content')
        upload.seek(0)

        job = self.run_job(data={'attachment': upload})

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['output'], 'file content')

    def test_a_script_disabled_after_the_enqueue_does_not_run(self):
        self.publish({'deploy.py': MAKES_A_TAG})
        script = self.script()
        job = NetBoxScriptJob.enqueue_run(script, data={}, commit=True, user=self.user)
        # Enabled is the administrator's field, so it has to reach a run already in the queue.
        NetBoxScript.objects.filter(pk=script.pk).update(enabled=False)

        NetBoxScriptJob.handle(job, **job.data, data={}, request=None)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertFalse(Tag.objects.filter(slug='from-revision').exists())

    def test_a_deactivated_project_still_runs_a_pinned_revision(self):
        revision = self.publish({'deploy.py': MAKES_A_TAG})
        job = NetBoxScriptJob.enqueue_run(self.script(), data={}, commit=True, user=self.user)
        # Pinning means the run executes what was requested, so deactivation does not undo it.
        deactivate_revision(revision)

        NetBoxScriptJob.handle(job, **job.data, data={}, request=None)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(job.data['revision_digest'], revision.digest)


class RoutingProbeTestCase(ExecutionTestMixin, TestCase):
    """What a run does once the model it probes can no longer report the routing."""

    def test_a_run_still_inside_a_branch_is_refused(self):
        # Nothing this run wrote could be rolled back with the branch, so it must not start.
        with unroutable_probe(branch='fixing-hq'), self.assertRaises(ImproperlyConfigured) as refusal:
            self.run_one(Creating)

        self.assertIn('dcim.device', str(refusal.exception))
        self.assertIn('fixing-hq', str(refusal.exception))
        self.assertFalse(Tag.objects.filter(slug='created-by-script').exists())

    def test_a_run_outside_a_branch_says_so_in_its_log_and_still_commits(self):
        with unroutable_probe():
            instance = self.run_one(Creating)

        self.assertIn('dcim.device', self.messages(instance))
        self.assertIn(LogLevelChoices.LOG_WARNING, self.levels(instance))
        self.assertTrue(Tag.objects.filter(slug='created-by-script').exists())

    def test_an_ordinary_run_carries_no_such_warning(self):
        # A guard that fired here would put a line on every run of every script.
        instance = self.run_one(Creating)

        self.assertNotIn(LogLevelChoices.LOG_WARNING, self.levels(instance))
