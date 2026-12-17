import hashlib
import shutil
import tempfile
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock

import django_rq
import netaddr
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rq.job import Job as RQJob

from core.choices import JobStatusChoices, ManagedFileRootPathChoices
from core.events import JOB_COMPLETED, JOB_ERRORED, JOB_FAILED, OBJECT_UPDATED
from core.models import AutoSyncRecord, DataFile, DataSource, Job, ObjectType
from dcim.models import Site
from extras.jobs import ScriptJob
from extras.models import EventRule, Notification, Script, ScriptModule, Webhook
from netbox_scripts.choices import MigrationStateChoices, ProjectSourceTypeChoices, RevisionStatusChoices
from netbox_scripts.jobs import MigrationCutoverJob
from netbox_scripts.migration import cutover, mapping, plan, staging
from netbox_scripts.migration import source as legacy_source
from netbox_scripts.models import MigrationRun, ScriptProject, ScriptProjectRevision
from netbox_scripts.projects import activation
from netbox_scripts.tests.migration.test_staging import LEGACY_SCRIPT as SYNCED_SCRIPT
from netbox_scripts.tests.migration.test_staging import LegacySourceMixin
from users.models import ObjectPermission
from utilities.testing.mixins import RQQueueTestMixin

LEGACY_SCRIPT = b"""from extras.scripts import Script


class Deploy(Script):
    def run(self, data, commit):
        pass
"""


class CutoverTestCase(RQQueueTestMixin, TestCase):
    """Crossing the fence: what it refuses, what it records, and what it closes."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        scripts_root = tempfile.mkdtemp(prefix='legacy-scripts-')
        cls.addClassCleanup(shutil.rmtree, scripts_root, ignore_errors=True)
        cls.enterClassContext(
            override_settings(
                STORAGES={
                    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
                    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
                    'scripts': {
                        'BACKEND': 'django.core.files.storage.FileSystemStorage',
                        'OPTIONS': {'location': scripts_root, 'allow_overwrite': True},
                    },
                    'netbox_scripts': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
                }
            )
        )

    def setUp(self):
        super().setUp()
        self.migration = MigrationRun.objects.create(state=MigrationStateChoices.STAGING)
        self.source = DataSource.objects.create(name='Automation', type='local', source_url='file:///tmp/a')
        self.data_file = DataFile.objects.create(
            source=self.source,
            path='automation/deploy.py',
            size=len(LEGACY_SCRIPT),
            hash=hashlib.sha256(LEGACY_SCRIPT).hexdigest(),
            data=LEGACY_SCRIPT,
            last_updated=timezone.now(),
        )
        self.module = ScriptModule(
            file_root=ManagedFileRootPathChoices.SCRIPTS,
            data_file=self.data_file,
            auto_sync_enabled=True,
        )
        self.module.full_clean()
        self.module.save()
        # Saving a module runs the built-in feature's own discovery, which creates the Script row,
        # so this adopts that row rather than competing with it for the unique name.
        self.script, _created = Script.objects.get_or_create(module=self.module, name='Deploy')
        self.script_type = ObjectType.objects.get_for_model(Script, for_concrete_model=False)
        # The fence refuses unless what was staged can be served. The verdict is forced rather
        # than validated, because this suite covers what the crossing captures and closes.
        modules = legacy_source.legacy_modules()
        staged = staging.stage(plan.group(modules), modules, self.migration)
        ScriptProjectRevision.objects.filter(pk__in=[item['revision_pk'] for item in staged]).update(
            status=RevisionStatusChoices.VALID
        )

    def legacy_permission(self, *, actions=('view', 'run'), constraints=None, extra_type=None):
        permission = ObjectPermission.objects.create(
            name='built-in scripts',
            actions=list(actions),
            constraints=constraints,
        )
        permission.object_types.add(self.script_type)
        if extra_type is not None:
            permission.object_types.add(extra_type)
        return permission

    def legacy_action_rule(self):
        rule = EventRule.objects.create(
            name='on device change',
            event_types=[OBJECT_UPDATED],
            action_type='script',
            action_object_type=self.script_type,
            action_object_id=self.script.pk,
        )
        rule.object_types.add(ObjectType.objects.get_for_model(Site))
        return rule

    def legacy_source_rule(self):
        # A rule watching the built-in Scripts themselves, firing a webhook. Its action is not
        # legacy, so only its source content type has to move.
        webhook = Webhook.objects.create(name='notify', payload_url='http://localhost/hook')
        rule = EventRule.objects.create(
            name='on script change',
            event_types=[OBJECT_UPDATED],
            action_type='webhook',
            action_object_type=ObjectType.objects.get_for_model(Webhook),
            action_object_id=webhook.pk,
        )
        rule.object_types.add(self.script_type)
        return rule

    def legacy_job(self, *, status=JobStatusChoices.STATUS_SCHEDULED, task_kwargs=None, interval=None):
        job = Job.objects.create(
            name='Deploy',
            object_type=self.script_type,
            object_id=self.script.pk,
            job_id=uuid.uuid4(),
            status=status,
            queue_name='default',
            scheduled=timezone.now() if status == JobStatusChoices.STATUS_SCHEDULED else None,
            interval=interval,
        )
        if task_kwargs is not None:
            self.rq_task(job, task_kwargs)
        return job

    def rq_task(self, job, kwargs):
        """Put a fetchable RQ task in place for one Job row, with no worker involved."""
        queue = django_rq.get_queue(job.queue_name)
        task = RQJob.create(
            func='netbox.jobs.JobRunner.handle',
            kwargs=kwargs,
            connection=queue.connection,
            id=str(job.job_id),
            timeout=600,
        )
        task.save()
        return task

    def report_module(self, *, auto_sync_enabled=False):
        """Create a REPORTS-root module, which this migration does not cover."""
        data_file = DataFile.objects.create(
            source=self.source,
            path='audit.py',
            size=len(LEGACY_SCRIPT),
            hash=hashlib.sha256(LEGACY_SCRIPT).hexdigest(),
            data=LEGACY_SCRIPT,
            last_updated=timezone.now(),
        )
        report = ScriptModule(
            file_root=ManagedFileRootPathChoices.SCRIPTS,
            data_file=data_file,
            auto_sync_enabled=auto_sync_enabled,
        )
        # save() forces the root to scripts, so a report's root is set past it.
        report.full_clean()
        report.save()
        ScriptModule.objects.filter(pk=report.pk).update(file_root=ManagedFileRootPathChoices.REPORTS)
        return report

    def test_it_refuses_when_nothing_has_been_staged(self):
        with self.assertRaises(cutover.CutoverRefused):
            cutover.enter_cutover(None)

    def test_it_refuses_from_a_state_that_cannot_cross(self):
        self.migration.state = MigrationStateChoices.LEGACY
        self.migration.save(update_fields=('state',))

        with self.assertRaises(cutover.CutoverRefused):
            cutover.enter_cutover(self.migration)

    def test_it_refuses_while_a_built_in_script_job_is_running(self):
        # A hard block rather than a warning: a run mid-flight must not be cut out from under.
        running = self.legacy_job(status=JobStatusChoices.STATUS_RUNNING)

        with self.assertRaises(cutover.CutoverRefused) as caught:
            cutover.enter_cutover(self.migration)

        self.assertIn(str(running.pk), str(caught.exception))
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.STAGING)
        self.assertIsNone(self.migration.cutover_started)

    def test_a_captured_run_left_running_is_recorded_executed_once_its_row_is_deleted(self):
        job = self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_RUNNING, started=timezone.now())

        with self.assertRaises(cutover.CutoverRefused) as caught:
            cutover.enter_cutover(self.migration)

        self.assertIn('"Stale running Jobs"', str(caught.exception))
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['schedules'][0].get('cancellation'), 'running')

        job.delete()
        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['schedules'][0]['cancellation'], 'executed')
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_the_refusal_records_only_the_cancelled_run_that_started_anyway(self):
        # Otherwise a run that started anyway is replayed once its Job is deleted.
        started = self.legacy_job(task_kwargs={})
        cancelled = self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        for entry in self.migration.journal['schedules']:
            entry['cancellation'] = 'cancelled'
        self.migration.save(update_fields=('journal',))
        Job.objects.filter(pk=started.pk).update(status=JobStatusChoices.STATUS_RUNNING, started=timezone.now())

        with self.assertRaises(cutover.CutoverRefused):
            cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        outcomes = {entry['job_pk']: entry['cancellation'] for entry in self.migration.journal['schedules']}
        self.assertEqual(outcomes, {started.pk: 'running', cancelled.pk: 'cancelled'})

    def test_it_refuses_while_a_second_worker_could_take_a_built_in_run(self):
        # One worker covering every queue runs them one at a time, which is what closes the window.
        # A second can start a built-in run beside the pass, so the pass refuses rather than race it.
        workers = mock.patch.object(cutover, 'get_all_workers', return_value={'worker-a', 'worker-b'})
        with workers, self.assertRaises(cutover.CutoverRefused) as caught:
            cutover.enter_cutover(self.migration)

        self.assertIn('worker-a', str(caught.exception))
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.STAGING)

    def test_one_worker_does_not_refuse(self):
        # Without this the precondition could pass by refusing everything.
        with mock.patch.object(cutover, 'get_all_workers', return_value={'worker-a'}):
            cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.CUTOVER)

    def test_an_accepted_risk_crosses_and_records_which_workers_were_running(self):
        with mock.patch.object(cutover, 'get_all_workers', return_value={'worker-a', 'worker-b'}):
            cutover.enter_cutover(self.migration, accept_concurrent_workers=True)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.CUTOVER)
        self.assertEqual(self.migration.journal['concurrent_workers_accepted'], ['worker-a', 'worker-b'])

    def test_a_permission_is_captured_with_who_holds_it_and_what_else_it_names(self):
        site_type = ObjectType.objects.get_for_model(Site)
        permission = self.legacy_permission(actions=('view', 'run'), extra_type=site_type)

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        captured = self.migration.journal['permissions']
        self.assertEqual([entry['pk'] for entry in captured], [permission.pk])
        self.assertEqual(captured[0]['actions'], ['view', 'run'])
        self.assertTrue(captured[0]['enabled'])
        self.assertEqual(captured[0]['legacy_object_types'], ['extras.script'])
        self.assertEqual(captured[0]['other_object_types'], ['dcim.site'])

    def test_an_action_rule_and_a_source_rule_are_captured_separately(self):
        action_rule = self.legacy_action_rule()
        source_rule = self.legacy_source_rule()

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        captured = {entry['pk']: entry for entry in self.migration.journal['event_rules']}
        self.assertEqual(captured[action_rule.pk]['action_object_id'], self.script.pk)
        self.assertEqual(captured[action_rule.pk]['legacy_source_types'], [])
        self.assertIsNone(captured[source_rule.pk]['action_object_id'])
        self.assertEqual(captured[source_rule.pk]['legacy_source_types'], ['extras.script'])

    def test_a_rule_needing_both_changes_records_both(self):
        rule = self.legacy_action_rule()
        rule.object_types.add(self.script_type)

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        entry = next(item for item in self.migration.journal['event_rules'] if item['pk'] == rule.pk)
        self.assertEqual(entry['action_object_id'], self.script.pk)
        self.assertEqual(entry['legacy_source_types'], ['extras.script'])

    def test_a_schedule_is_captured_with_the_input_read_out_of_the_queue(self):
        # Input lives only in the RQ task, so the row alone cannot say what the run would do.
        job = self.legacy_job(interval=60, task_kwargs={'data': {'name': 'core'}, 'commit': False})

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        captured = self.migration.journal['schedules']
        self.assertEqual([entry['job_pk'] for entry in captured], [job.pk])
        self.assertEqual(captured[0]['data'], {'name': 'core'})
        self.assertFalse(captured[0]['commit'])
        self.assertEqual(captured[0]['interval'], 60)
        self.assertEqual(captured[0]['legacy_script_pk'], self.script.pk)
        self.assertEqual(captured[0]['job_timeout'], 600)

    @override_settings(QUEUE_MAPPINGS={'script': 'high'})
    def test_a_job_saved_without_a_queue_name_is_captured_from_its_mapped_queue(self):
        legacy = self.legacy_job(task_kwargs={'data': {}, 'commit': True})
        named = self.legacy_job(task_kwargs={'data': {}, 'commit': True})
        # NetBox v4.5.2 added the field without a backfill.
        Job.objects.filter(pk=legacy.pk).update(queue_name='')

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        outcomes = {
            entry['job_pk']: (entry['queue_name'], entry['cancellation'])
            for entry in self.migration.journal['schedules']
        }
        # A recorded name still wins over the mapping.
        self.assertEqual(outcomes, {legacy.pk: ('high', 'cancelled'), named.pk: ('default', 'cancelled')})
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_a_model_instance_in_the_input_is_captured_as_its_key(self):
        site = Site.objects.create(name='HQ', slug='hq')
        self.legacy_job(task_kwargs={'data': {'site': site, 'others': [site]}, 'commit': True})

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        data = self.migration.journal['schedules'][0]['data']
        self.assertEqual(data['site'], site.pk)
        self.assertEqual(data['others'], [site.pk])

    def test_decimal_and_ip_input_is_captured_as_text_its_form_field_reads_back(self):
        self.legacy_job(
            task_kwargs={
                'data': {
                    'amount': Decimal('1.25'),
                    'address': netaddr.IPAddress('192.0.2.1'),
                    'network': netaddr.IPNetwork('192.0.2.0/24'),
                    'interface': netaddr.IPNetwork('192.0.2.1/24'),
                },
                'commit': True,
            }
        )

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        entry = self.migration.journal['schedules'][0]
        self.assertEqual(
            entry['data'],
            {'amount': '1.25', 'address': '192.0.2.1', 'network': '192.0.2.0/24', 'interface': '192.0.2.1/24'},
        )
        self.assertEqual(entry['dropped'], [])

    def test_input_that_cannot_be_recorded_is_reported_and_left_out(self):
        # An uploaded file is gone once the request ended, so it can never be replayed.
        self.legacy_job(task_kwargs={'data': {'name': 'core', 'upload': object()}, 'commit': True})

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['schedules'][0]['data'], {'name': 'core'})
        self.assertEqual(self.migration.journal['schedules'][0]['dropped'], ['upload'])
        self.assertTrue(any('upload' in warning for warning in self.migration.warnings))

    def test_a_job_saved_before_its_task_is_queued_holds_the_step_until_its_task_is_read(self):
        # Holding the publish leaves the gap between Job.enqueue()'s save and its queued task.
        due = timezone.now() + timedelta(hours=1)
        with self.captureOnCommitCallbacks() as publish:
            job = Job.enqueue(
                ScriptJob.handle,
                instance=self.script,
                name=self.script.name,
                schedule_at=due,
                interval=60,
                data={'site': 'east'},
                commit=False,
            )

        for attempt in ('first', 'retry'):
            with self.subTest(attempt=attempt):
                cutover.enter_cutover(self.migration)
                self.migration.refresh_from_db()
                self.assertFalse(self.migration.step_done(cutover.STEP))
                self.assertEqual(self.migration.journal['schedules'], [])
                job.refresh_from_db()
                self.assertEqual(job.status, JobStatusChoices.STATUS_SCHEDULED)
        # After both passes, because the run keeps a repeated warning only once.
        self.assertTrue(
            any(
                str(job.pk) in warning
                and 'still shows Pending or Scheduled' in warning
                and '"Missing queue tasks"' in warning
                for warning in self.migration.warnings
            )
        )

        for callback in publish:
            callback()
        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        entries = self.migration.journal['schedules']
        self.assertEqual([entry['job_pk'] for entry in entries], [job.pk])
        self.assertEqual(entries[0]['cancellation'], 'cancelled')
        self.assertEqual(entries[0]['data'], {'site': 'east'})
        self.assertFalse(entries[0]['commit'])
        self.assertEqual(entries[0]['interval'], 60)
        self.assertEqual(datetime.fromisoformat(entries[0]['scheduled']), due)
        self.assertTrue(self.migration.step_done(cutover.STEP))
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)

    def test_a_job_an_earlier_version_recorded_as_unreadable_is_captured_once_readable(self):
        # An earlier version excluded this key from every later capture.
        job = self.legacy_job(task_kwargs={'data': {'site': 'east'}, 'commit': True})
        self.migration.journal['schedules_unreadable'] = [job.pk]
        self.migration.save(update_fields=('journal',))

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        outcomes = [(entry['job_pk'], entry['cancellation']) for entry in self.migration.journal['schedules']]
        self.assertEqual(outcomes, [(job.pk, 'cancelled')])
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_deleting_a_job_whose_task_is_lost_lets_the_cutover_complete(self):
        job = self.legacy_job(task_kwargs=None)
        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(cutover.STEP))

        job.delete()
        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(cutover.STEP))
        self.assertEqual(self.migration.journal['schedules'], [])

    def test_a_terminal_job_is_not_captured(self):
        self.legacy_job(status=JobStatusChoices.STATUS_COMPLETED)

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['schedules'], [])

    def test_the_permission_is_withdrawn(self):
        permission = self.legacy_permission()

        counts = cutover.enter_cutover(self.migration)

        permission.refresh_from_db()
        self.assertFalse(permission.enabled)
        self.assertEqual(counts['permissions'], 1)

    def test_every_captured_rule_stops_firing(self):
        action_rule = self.legacy_action_rule()
        source_rule = self.legacy_source_rule()

        counts = cutover.enter_cutover(self.migration)

        action_rule.refresh_from_db()
        source_rule.refresh_from_db()
        self.assertFalse(action_rule.enabled)
        self.assertFalse(source_rule.enabled)
        self.assertEqual(counts['event_rules'], 2)

    def test_no_captured_rule_is_live_when_a_run_is_cancelled(self):
        webhook = Webhook.objects.create(name='on completion', payload_url='http://localhost/done')
        rule = EventRule.objects.create(
            name='on script completion',
            event_types=[JOB_COMPLETED],
            action_type='webhook',
            action_object_type=ObjectType.objects.get_for_model(Webhook),
            action_object_id=webhook.pk,
        )
        rule.object_types.add(self.script_type)
        self.legacy_job(task_kwargs={})
        live = []
        original = cutover._fail_closed

        def observe(job, error):
            live.append(EventRule.objects.filter(pk=rule.pk, enabled=True).exists())
            return original(job, error)

        with mock.patch.object(cutover, '_fail_closed', observe):
            cutover.enter_cutover(self.migration)

        self.assertEqual(live, [False])

    def test_a_job_still_waiting_at_the_fence_cannot_execute_after_it(self):
        # Security-relevant rather than tidy, which is why the queue is asserted on as well as the row.
        job = self.legacy_job(task_kwargs={'data': {}, 'commit': True})
        queue = django_rq.get_queue(job.queue_name)

        counts = cutover.enter_cutover(self.migration)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertNotIn(job.status, JobStatusChoices.ENQUEUED_STATE_CHOICES)
        self.assertFalse(RQJob.exists(str(job.job_id), connection=queue.connection))
        self.assertIn('migration', job.error)
        self.assertEqual(counts['schedules'], 1)

    def test_a_job_that_started_during_the_capture_is_not_cancelled_underneath_itself(self):
        # The capture excludes a running job on purpose. With a task, or it is skipped and proves nothing.
        job = self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        self.assertEqual(len(self.migration.journal['schedules']), 1)
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_RUNNING)

        counts = cutover._close(self.migration)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        self.assertEqual(counts['schedules'], 0)
        # Skipping is the deliberate half, recording it is the fix: the replay has to know.
        self.assertEqual(self.migration.journal['schedules'][0]['cancellation'], 'running')
        self.assertTrue(any(str(job.pk) in warning for warning in self.migration.warnings))
        self.assertTrue(any('"Stale running Jobs"' in warning for warning in self.migration.warnings))

    def test_a_resumed_close_reports_what_is_closed_not_what_it_changed(self):
        # Counting the delta made a resumed pass report zeroes for what the first attempt closed.
        permission = self.legacy_permission()
        rule = self.legacy_action_rule()
        cutover._capture(self.migration, mapping.build_map())
        first = cutover._close(self.migration)

        second = cutover._close(self.migration)

        self.assertEqual(first['permissions'], second['permissions'])
        self.assertEqual(first['event_rules'], second['event_rules'])
        self.assertEqual(first['auto_sync'], 1)
        self.assertEqual(second['auto_sync'], 1)
        self.assertGreaterEqual(second['permissions'], 1)
        permission.refresh_from_db()
        rule.refresh_from_db()
        self.assertFalse(permission.enabled)
        self.assertFalse(rule.enabled)

    def test_a_re_run_does_not_downgrade_the_cancellation_it_already_made(self):
        # After the first pass the row is failed, which reads exactly like one a worker took, so a
        # second close must not reclassify its own work and withhold the replay for ever.
        self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())

        first = cutover._close(self.migration)
        second = cutover._close(self.migration)

        self.assertEqual(first['schedules'], 1)
        self.assertEqual(second['schedules'], 1)
        self.assertEqual(self.migration.journal['schedules'][0]['cancellation'], 'cancelled')

    def test_a_deleted_row_reads_as_executed_only_for_a_run_a_worker_took(self):
        taken = self.legacy_job(task_kwargs={})
        interrupted = self.legacy_job(task_kwargs={})
        unrecorded = self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        entries = {entry['job_pk']: entry for entry in self.migration.journal['schedules']}
        # Interrupted mid-cancellation, before any outcome was recorded.
        entries[interrupted.pk]['cancellation'] = 'cancelling'
        self.migration.save(update_fields=('journal',))
        Job.objects.filter(pk__in=[interrupted.pk, unrecorded.pk]).delete()
        Job.objects.filter(pk=taken.pk).update(status=JobStatusChoices.STATUS_RUNNING, started=timezone.now())
        cutover._close(self.migration)
        Job.objects.filter(pk=taken.pk).delete()
        expected = {taken.pk: 'executed', interrupted.pk: 'vanished', unrecorded.pk: 'vanished'}

        # Other work can hold the step open once the row is gone, so the retry starts from executed.
        for attempt in ('first', 'retry'):
            with self.subTest(attempt=attempt):
                cutover._close(self.migration)
                outcomes = {entry['job_pk']: entry['cancellation'] for entry in self.migration.journal['schedules']}
                self.assertEqual(outcomes, expected)

    def test_an_interrupted_cancellation_is_not_read_back_as_an_execution(self):
        # The row is failed and the pass stopped before recording that it failed it. Nothing ran,
        # so a retry must still replace the run rather than report it as already executed.
        self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        original = cutover._fail_closed

        def interrupt(job, error):
            original(job, error)
            raise RuntimeError('stopped before the outcome was recorded')

        with mock.patch.object(cutover, '_fail_closed', interrupt), self.assertRaises(RuntimeError):
            cutover._close(self.migration)

        reloaded = MigrationRun.objects.get(pk=self.migration.pk)
        counts = cutover._close(reloaded)

        self.assertEqual(counts['schedules'], 1)
        self.assertEqual(reloaded.journal['schedules'][0]['cancellation'], 'cancelled')

    def test_a_job_a_worker_took_while_cancelling_is_not_replaced(self):
        job = self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        original = cutover._fail_closed

        def interrupt(failed, error):
            original(failed, error)
            raise RuntimeError('stopped before the outcome was recorded')

        with mock.patch.object(cutover, '_fail_closed', interrupt), self.assertRaises(RuntimeError):
            cutover._close(self.migration)
        # A worker's start after the cancellation failed the row, so the pass lost the race.
        Job.objects.filter(pk=job.pk).update(started=timezone.now())

        reloaded = MigrationRun.objects.get(pk=self.migration.pk)
        counts = cutover._close(reloaded)

        self.assertEqual(counts['schedules'], 0)
        self.assertEqual(reloaded.journal['schedules'][0]['cancellation'], 'executed')
        self.assertIn('taken by a worker', ' '.join(reloaded.warnings))

    def test_a_taken_job_is_warned_before_its_outcome_is_journalled(self):
        job = self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        original = cutover._fail_closed

        def interrupt(failed, error):
            original(failed, error)
            raise RuntimeError('stopped before the outcome was recorded')

        with mock.patch.object(cutover, '_fail_closed', interrupt), self.assertRaises(RuntimeError):
            cutover._close(self.migration)
        Job.objects.filter(pk=job.pk).update(started=timezone.now())
        reloaded = MigrationRun.objects.get(pk=self.migration.pk)

        with (
            mock.patch.object(MigrationRun, 'record_journal', side_effect=RuntimeError('stopped')),
            self.assertRaises(RuntimeError),
        ):
            cutover._close(reloaded)

        reloaded.refresh_from_db()
        self.assertIn('taken by a worker', ' '.join(reloaded.warnings))

    def test_a_cancellation_warning_survives_a_later_failure(self):
        waiting = self.legacy_job(task_kwargs={})
        started = self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        self.assertEqual([entry['job_pk'] for entry in self.migration.journal['schedules']], [started.pk, waiting.pk])
        Job.objects.filter(pk=started.pk).update(status=JobStatusChoices.STATUS_RUNNING)

        with (
            mock.patch.object(cutover, '_fail_closed', side_effect=RuntimeError('queue unavailable')),
            self.assertRaises(RuntimeError),
        ):
            cutover._close(self.migration)

        self.migration.refresh_from_db()
        self.assertTrue(
            any(f'Job {started.pk} ("Deploy") started before' in warning for warning in self.migration.warnings)
        )

    def test_a_run_a_worker_starts_while_it_is_cancelled_is_left_to_run(self):
        # In the cancellation, RQJob.fetch runs after the row is read and before it is failed.
        owner = get_user_model().objects.create_user(username='owner')
        job = self.legacy_job(task_kwargs={})
        Job.objects.filter(pk=job.pk).update(user=owner)
        cutover._capture(self.migration, mapping.build_map())
        carried = Job.objects.get(pk=job.pk)
        fetch = RQJob.fetch

        def start_in_the_gap(*args, **kwargs):
            carried.start()
            return fetch(*args, **kwargs)

        with mock.patch.object(RQJob, 'fetch', side_effect=start_in_the_gap):
            counts = cutover._close(self.migration)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)
        self.assertEqual(counts['schedules'], 0)
        self.assertEqual(self.migration.journal['schedules'][0]['cancellation'], 'running')
        self.assertFalse(Notification.objects.filter(user=owner, object_id=job.pk).exists())

    def test_a_run_deleted_while_it_is_cancelled_is_recorded_vanished(self):
        self.legacy_job(task_kwargs={})
        self.legacy_job(task_kwargs={})
        deleted = []
        original = cutover._fail_closed

        def delete_first(job, error):
            if not deleted:
                deleted.append(job.pk)
                # Another request's delete, landing between the cancellation's read and its update.
                Job.objects.get(pk=job.pk).delete()
            return original(job, error)

        with mock.patch.object(cutover, '_fail_closed', delete_first):
            counts = cutover.enter_cutover(self.migration)

        reloaded = MigrationRun.objects.get(pk=self.migration.pk)
        outcomes = {entry['job_pk']: entry['cancellation'] for entry in reloaded.journal['schedules']}
        self.assertEqual(outcomes.pop(deleted[0]), 'vanished')
        self.assertEqual(list(outcomes.values()), ['cancelled'])
        self.assertEqual(counts['schedules'], 1)
        self.assertTrue(reloaded.step_done(cutover.STEP))

    def test_the_owner_of_a_cancelled_run_is_notified(self):
        owner = get_user_model().objects.create_user(username='owner')
        job = self.legacy_job(task_kwargs={})
        Job.objects.filter(pk=job.pk).update(user=owner)

        cutover.enter_cutover(self.migration)

        self.assertTrue(Notification.objects.filter(user=owner, object_id=job.pk).exists())

    def test_the_owner_of_a_cancelled_run_is_notified_after_an_interrupted_pass(self):
        owner = get_user_model().objects.create_user(username='owner')
        job = self.legacy_job(task_kwargs={})
        Job.objects.filter(pk=job.pk).update(user=owner)

        with (
            mock.patch.object(Notification, 'save', side_effect=RuntimeError('stopped')),
            self.assertRaises(RuntimeError),
        ):
            cutover.enter_cutover(self.migration)
        # A failed notification save leaves the Job waiting for the next pass.
        self.assertEqual(Job.objects.get(pk=job.pk).status, JobStatusChoices.STATUS_SCHEDULED)
        reloaded = MigrationRun.objects.get(pk=self.migration.pk)
        self.assertEqual(reloaded.journal['schedules'][0]['cancellation'], 'cancelling')

        counts = cutover.enter_cutover(reloaded)

        self.assertEqual(counts['schedules'], 1)
        self.assertEqual(reloaded.journal['schedules'][0]['cancellation'], 'cancelled')
        self.assertEqual(Notification.objects.get(user=owner, object_id=job.pk).event_type, JOB_FAILED)

    def test_cancelling_a_retried_run_reissues_its_notice_once(self):
        owner = get_user_model().objects.create_user(username='owner')
        job = self.legacy_job(task_kwargs={})
        Job.objects.filter(pk=job.pk).update(user=owner)
        # A retried Job is waiting again and keeps the notice its first attempt sent.
        old = timezone.now() - timedelta(days=1)
        earlier = Notification.objects.create(user=owner, object=job, event_type=JOB_ERRORED, read=old)
        Notification.objects.filter(pk=earlier.pk).update(created=old, object_repr='stale')
        original = cutover._fail_closed

        def interrupt(job, error):
            original(job, error)
            raise RuntimeError('stopped before the outcome was recorded')

        with mock.patch.object(cutover, '_fail_closed', interrupt), self.assertRaises(RuntimeError):
            cutover.enter_cutover(self.migration)

        job.refresh_from_db()
        notice = Notification.objects.get(user=owner, object_id=job.pk)
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertEqual(notice.pk, earlier.pk)
        self.assertEqual(
            (notice.event_type, notice.object_repr, notice.read, notice.created),
            (JOB_FAILED, Notification.get_object_repr(job), None, job.completed),
        )
        # Resuming must preserve the notification's timestamp and read state.
        Notification.objects.filter(pk=notice.pk).update(read=timezone.now())
        notice.refresh_from_db()
        reloaded = MigrationRun.objects.get(pk=self.migration.pk)

        cutover.enter_cutover(reloaded)

        self.assertEqual(reloaded.journal['schedules'][0]['cancellation'], 'cancelled')
        self.assertEqual(
            Notification.objects.values_list('pk', 'created', 'read').get(user=owner, object_id=job.pk),
            (notice.pk, notice.created, notice.read),
        )

    def test_a_capture_replayed_before_any_close_records_nothing_twice(self):
        # A crash before the closures leaves every job enqueued, so a second capture sees them all.
        job = self.legacy_job(task_kwargs={})
        self.legacy_job(task_kwargs=None)

        cutover._capture(self.migration, mapping.build_map())
        cutover._capture(self.migration, mapping.build_map())

        self.assertEqual([entry['job_pk'] for entry in self.migration.journal['schedules']], [job.pk])

    def test_a_second_capture_keeps_the_storage_keys_the_first_recorded(self):
        cutover._capture(self.migration, mapping.build_map())
        staged = ScriptProject.objects.get()
        staged.delete()
        ScriptProject.objects.create(
            name='Recreated',
            key=staged.key,
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=self.source,
            data_path=staged.data_path,
        )

        cutover._capture(self.migration, mapping.build_map())

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['mapping']['storage_keys'], {staged.key: str(staged.storage_key)})

    def test_a_job_that_starts_after_the_capture_leaves_the_step_open(self):
        # The window the fence could not see: the up-front running check passes, then a worker
        # takes the occurrence before the closures reach it.
        job = self.legacy_job(task_kwargs={})
        captured = cutover._capture

        def start_it(run, project_map):
            captured(run, project_map)
            Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_RUNNING)

        with mock.patch.object(cutover, '_capture', start_it):
            counts = cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['schedules'][0]['cancellation'], 'running')
        self.assertEqual(counts['schedules'], 0)
        self.assertFalse(self.migration.step_done(cutover.STEP))
        self.assertTrue(any(str(job.pk) in warning for warning in self.migration.warnings))

    def test_a_run_a_worker_took_before_the_capture_holds_the_step_until_it_ends(self):
        # Already running when the capture reads, so only the read after the closures sees it.
        job = self.legacy_job(task_kwargs={})
        capture = cutover._capture

        def take_it_first(run, project_map):
            Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_RUNNING, started=timezone.now())
            capture(run, project_map)

        with mock.patch.object(cutover, '_capture', take_it_first):
            cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(cutover.STEP))
        self.assertNotIn(job.pk, [entry['job_pk'] for entry in self.migration.journal['schedules']])
        self.assertTrue(
            any(str(job.pk) in warning and 'still waiting or running' in warning for warning in self.migration.warnings)
        )
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_RUNNING)

        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_COMPLETED)
        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_a_job_that_finished_after_the_capture_does_not_hold_the_step(self):
        # It has already had its effect, so there is nothing left to wait for. Recording it is what
        # keeps the replay from running it a second time.
        job = self.legacy_job(task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_COMPLETED)

        counts = cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['schedules'][0]['cancellation'], 'executed')
        self.assertEqual(counts['schedules'], 0)
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_a_successor_enqueued_after_the_first_capture_is_still_captured(self):
        # A capture that skips its own journal key never sees the successor a recurring run makes.
        first = self.legacy_job(interval=60, task_kwargs={})
        cutover._capture(self.migration, mapping.build_map())
        Job.objects.filter(pk=first.pk).update(status=JobStatusChoices.STATUS_COMPLETED)
        successor = self.legacy_job(interval=60, task_kwargs={})

        counts = cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        entries = {entry['job_pk']: entry for entry in self.migration.journal['schedules']}
        self.assertEqual(entries[successor.pk]['cancellation'], 'cancelled')
        self.assertEqual(entries[first.pk]['cancellation'], 'executed')
        self.assertEqual(counts['schedules'], 1)
        self.assertTrue(self.migration.step_done(cutover.STEP))
        successor.refresh_from_db()
        self.assertEqual(successor.status, JobStatusChoices.STATUS_FAILED)

    def test_a_successor_queued_while_closing_holds_the_step_until_captured(self):
        # Queued by a run another worker finished during the last closure.
        owner = get_user_model().objects.create_user(username='owner')
        drop_auto_sync = cutover._drop_auto_sync
        queued = []

        def queue_a_successor(run):
            successor = self.legacy_job(interval=60, task_kwargs={'data': {'site': 'east'}, 'commit': True})
            Job.objects.filter(pk=successor.pk).update(user=owner)
            queued.append(successor)
            return drop_auto_sync(run)

        with mock.patch.object(cutover, '_drop_auto_sync', queue_a_successor):
            first = cutover.enter_cutover(self.migration)

        successor = queued[0]
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(cutover.STEP))
        self.assertEqual(first['auto_sync'], 1)
        self.assertTrue(
            any(
                str(successor.pk) in warning and 'still waiting or running' in warning
                for warning in self.migration.warnings
            )
        )
        successor.refresh_from_db()
        self.assertEqual(successor.status, JobStatusChoices.STATUS_SCHEDULED)

        counts = cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        entries = [entry for entry in self.migration.journal['schedules'] if entry['job_pk'] == successor.pk]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]['cancellation'], 'cancelled')
        self.assertEqual(entries[0]['data'], {'site': 'east'})
        self.assertEqual(entries[0]['user_pk'], owner.pk)
        self.assertEqual(entries[0]['interval'], 60)
        successor.refresh_from_db()
        self.assertEqual(successor.status, JobStatusChoices.STATUS_FAILED)
        self.assertTrue(self.migration.step_done(cutover.STEP))
        self.assertEqual(counts['auto_sync'], 1)
        self.assertEqual(self.migration.recorded_counts(cutover.STEP)['auto_sync'], 1)

    def test_a_cancelled_run_that_starts_anyway_holds_the_step_and_is_named(self):
        # A requeued run starting after the cancellation, which its journal entry cannot show.
        job = self.legacy_job(task_kwargs={})
        drop_auto_sync = cutover._drop_auto_sync

        def start_a_requeued_run(run):
            Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_RUNNING, started=timezone.now())
            return drop_auto_sync(run)

        with mock.patch.object(cutover, '_drop_auto_sync', start_a_requeued_run):
            cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['schedules'][0]['cancellation'], 'cancelled')
        self.assertFalse(self.migration.step_done(cutover.STEP))
        self.assertTrue(
            any(str(job.pk) in warning and 'still waiting or running' in warning for warning in self.migration.warnings)
        )

    def test_the_deregistered_records_are_journalled(self):
        # The only closure with no record of what it removed, so a manual restore had nothing to read.
        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['auto_sync'], [self.module.pk])

    def test_a_report_keeps_its_synchronization(self):
        # A report is not this migration's, so dropping its record would silently stop it updating.
        report = self.report_module(auto_sync_enabled=True)
        concrete = ObjectType.objects.get_for_model(ScriptModule)

        counts = cutover.enter_cutover(self.migration)

        self.assertTrue(AutoSyncRecord.objects.filter(object_type=concrete, object_id=report.pk).exists())
        self.assertEqual(counts['auto_sync'], 1)

    def test_the_fence_leaves_a_report_job_alone(self):
        audit = Script.objects.create(module=self.report_module(), name='Audit')
        job = Job.objects.create(
            name='Audit',
            object_type=self.script_type,
            object_id=audit.pk,
            job_id=uuid.uuid4(),
            status=JobStatusChoices.STATUS_SCHEDULED,
            queue_name='default',
            scheduled=timezone.now(),
        )
        # The task matters: cancellation replays what the capture recorded, and a job whose task
        # the queue lost is only warned about, so without one this would pass unscoped.
        self.rq_task(job, {'data': {}, 'commit': True})

        cutover.enter_cutover(self.migration)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_SCHEDULED)
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['schedules'], [])

    def test_the_fence_leaves_an_event_rule_on_a_report_alone(self):
        audit = Script.objects.create(module=self.report_module(), name='Audit')
        rule = EventRule.objects.create(
            name='on report',
            event_types=[OBJECT_UPDATED],
            action_type='script',
            action_object_type=self.script_type,
            action_object_id=audit.pk,
        )
        rule.object_types.add(ObjectType.objects.get_for_model(Site))

        cutover.enter_cutover(self.migration)

        rule.refresh_from_db()
        self.assertTrue(rule.enabled)

    def test_a_running_report_does_not_block_the_fence(self):
        audit = Script.objects.create(module=self.report_module(), name='Audit')
        Job.objects.create(
            name='Audit',
            object_type=self.script_type,
            object_id=audit.pk,
            job_id=uuid.uuid4(),
            status=JobStatusChoices.STATUS_RUNNING,
            queue_name='default',
        )

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.CUTOVER)
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_the_source_directory_is_deregistered_from_synchronization(self):
        concrete = ObjectType.objects.get_for_model(ScriptModule)
        self.assertTrue(AutoSyncRecord.objects.filter(object_type=concrete, object_id=self.module.pk).exists())

        counts = cutover.enter_cutover(self.migration)

        self.assertFalse(AutoSyncRecord.objects.filter(object_type=concrete, object_id=self.module.pk).exists())
        self.assertEqual(counts['auto_sync'], 1)

    def test_a_resumed_close_keeps_the_auto_sync_it_first_recorded(self):
        # A pod killed between the deregistration and the step record replays _close, and the
        # journal is the only record an operator restoring by hand would have.
        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        recorded = self.migration.journal['auto_sync']
        self.assertEqual(recorded, [self.module.pk])

        cutover._close(self.migration)

        self.assertEqual(self.migration.journal['auto_sync'], recorded)

    def test_a_crash_before_the_step_record_still_leaves_the_auto_sync_readable(self):
        # The registrations are gone and their journal entry survives, but completion was not recorded.
        cutover._capture(self.migration, mapping.build_map())
        cutover._drop_auto_sync(self.migration)
        self.migration.refresh_from_db()
        self.assertNotIn('steps', self.migration.journal)

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['auto_sync'], [self.module.pk])

    def test_a_retry_after_capture_still_removes_the_auto_sync_registration(self):
        cutover._capture(self.migration, mapping.build_map())
        self.migration.advance(MigrationStateChoices.CUTOVER)
        self.migration.record_journal(auto_sync=[self.module.pk])
        records = legacy_source.legacy_auto_sync_records(module_pks=[self.module.pk])
        self.assertTrue(records.exists())

        counts = cutover.enter_cutover(self.migration)

        self.assertFalse(records.exists())
        self.assertEqual(counts['auto_sync'], 1)

    def test_a_cutover_without_auto_sync_registrations_reports_zero(self):
        legacy_source.legacy_auto_sync_records(module_pks=[self.module.pk]).delete()

        counts = cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['auto_sync'], [])
        self.assertEqual(counts['auto_sync'], 0)
        self.assertEqual(self.migration.recorded_counts(cutover.STEP)['auto_sync'], 0)

    def test_nothing_that_carries_history_is_deleted(self):
        completed = self.legacy_job(status=JobStatusChoices.STATUS_COMPLETED)

        cutover.enter_cutover(self.migration)

        self.assertTrue(Script.objects.filter(pk=self.script.pk).exists())
        self.assertTrue(ScriptModule.objects.filter(pk=self.module.pk).exists())
        self.assertTrue(Job.objects.filter(pk=completed.pk).exists())

    def test_crossing_records_the_state_the_time_and_the_step(self):
        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.CUTOVER)
        self.assertIsNotNone(self.migration.cutover_started)
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_the_state_moves_before_anything_closes(self):
        # An operator reads this state to decide whether the backup is still needed.
        permission = self.legacy_permission()
        seen = {}

        def observe(captured):
            # A fresh query rather than refresh_from_db, which would overwrite the journal the
            # object under test is still holding.
            seen['state'] = MigrationRun.objects.values_list('state', flat=True).get(pk=self.migration.pk)
            return 0

        with mock.patch.object(cutover, '_disable_permissions', side_effect=observe):
            cutover.enter_cutover(self.migration)

        self.assertEqual(seen['state'], MigrationStateChoices.CUTOVER)
        self.assertTrue(ObjectPermission.objects.filter(pk=permission.pk, enabled=True).exists())

    def test_a_capture_that_fails_leaves_the_run_where_staging_can_take_it_back(self):
        # Advancing before the capture stranded a run: nothing is closed, but unservable_projects()
        # can still refuse it and the staging job will not accept the cutover state.
        with (
            mock.patch.object(cutover, '_capture', side_effect=RuntimeError('pod evicted')),
            self.assertRaises(RuntimeError),
        ):
            cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.STAGING)
        self.assertIsNone(self.migration.cutover_started)
        self.assertFalse(self.migration.step_done(cutover.STEP))

    def test_a_second_run_changes_nothing_and_returns_the_recorded_counts(self):
        # Later steps re-enable what the fence disabled, so a repeat must not undo them.
        permission = self.legacy_permission()
        rule = self.legacy_action_rule()
        first = cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        ObjectPermission.objects.filter(pk=permission.pk).update(enabled=True)
        EventRule.objects.filter(pk=rule.pk).update(enabled=True)

        second = cutover.enter_cutover(self.migration)

        self.assertEqual(second, first)
        permission.refresh_from_db()
        rule.refresh_from_db()
        self.assertTrue(permission.enabled)
        self.assertTrue(rule.enabled)

    def test_the_pass_job_reports_what_the_cutover_closed(self):
        self.legacy_job(task_kwargs={})

        job = MigrationCutoverJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn('cancelled 1 queued job(s), and deregistered 1 synchronization record(s)', messages)

    def test_the_pass_job_reports_a_step_an_earlier_version_completed(self):
        # Recorded before the unreadable and uncaptured counts were dropped.
        self.migration.advance(MigrationStateChoices.CUTOVER)
        self.migration.record_step(
            cutover.STEP,
            counts={
                'permissions': 1,
                'event_rules': 0,
                'schedules': 2,
                'unreadable': 1,
                'uncaptured': 0,
                'auto_sync': 1,
            },
        )

        job = MigrationCutoverJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn('cancelled 2 queued job(s), and deregistered 1 synchronization record(s)', messages)

    def test_the_pass_job_logs_only_the_warnings_its_pass_added(self):
        self.migration.record_warnings(['Recorded by an earlier pass.'])
        job = self.legacy_job(task_kwargs=None)
        incomplete = (
            "The cutover is incomplete. Review the warnings recorded on the migration run's page, resolve any "
            'outstanding issues, then run this job again. Keep built-in Script submissions stopped in the meantime.'
        )

        first = MigrationCutoverJob.enqueue(immediate=True)
        retry = MigrationCutoverJob.enqueue(immediate=True)

        first.refresh_from_db()
        retry.refresh_from_db()
        first_warnings = [entry['message'] for entry in first.log_entries if entry['level'] == 'warning']
        retry_warnings = [entry['message'] for entry in retry.log_entries if entry['level'] == 'warning']
        self.assertNotIn('Recorded by an earlier pass.', first_warnings)
        self.assertTrue(
            any(f'Job {job.pk} ' in warning and 'not in the queue' in warning for warning in first_warnings)
        )
        self.assertIn(incomplete, first_warnings)
        self.assertEqual(retry_warnings, [incomplete])

    def test_an_interrupted_fence_finishes_the_closures_without_recapturing(self):
        permission = self.legacy_permission()
        # What a crash between the capture and the closures leaves behind.
        self.migration.journal['permissions'] = [
            {
                'pk': permission.pk,
                'name': permission.name,
                'description': '',
                'enabled': True,
                'actions': ['view'],
                'constraints': None,
                'users': [],
                'groups': [],
                'legacy_object_types': ['extras.script'],
                'other_object_types': [],
            }
        ]
        self.migration.journal['event_rules'] = []
        self.migration.journal['schedules'] = []
        self.migration.save(update_fields=('journal',))

        counts = cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        permission.refresh_from_db()
        self.assertFalse(permission.enabled)
        self.assertEqual(counts['permissions'], 1)
        # The recorded actions are the captured ones, not a re-read of the row it just closed.
        self.assertEqual(self.migration.journal['permissions'][0]['actions'], ['view'])

    def test_require_staged_refuses_until_the_fence_is_recorded(self):
        with self.assertRaises(cutover.CutoverRefused):
            cutover.require_staged(self.migration)

        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()

        self.assertEqual(cutover.require_staged(self.migration), self.migration)


class CutoverServabilityTestCase(LegacySourceMixin, TestCase):
    """The fence refuses unless every Project this migration mapped can serve something past it."""

    def setUp(self):
        super().setUp()
        self.migration = MigrationRun.objects.create(state=MigrationStateChoices.STAGING)

    def refuse_project(self, status):
        """Put one staged Project's revisions into a status activation would not accept."""
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        ScriptProjectRevision.objects.filter(project=project).update(status=status)
        return project

    def crash_after_closing(self, state):
        """Leave the run as a crash between the closures and the step record would leave it."""
        self.migration.journal['steps'].pop(cutover.STEP)
        MigrationRun.objects.filter(pk=self.migration.pk).update(state=state, journal=self.migration.journal)
        self.migration.refresh_from_db()

    def test_a_project_whose_revision_was_refused_stops_the_fence(self):
        self.stage_and_validate()
        project = self.refuse_project(RevisionStatusChoices.INVALID)

        with self.assertRaises(cutover.CutoverRefused) as caught:
            cutover.enter_cutover(self.migration)

        self.assertIn(project.key, str(caught.exception))
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.STAGING)
        self.assertFalse(self.migration.step_done(cutover.STEP))

    def test_a_retired_revision_does_not_count_as_servable(self):
        # ACTIVATABLE_REVISION_STATUSES admits retired and activation refuses it, so the guard
        # cannot be written against that tuple without passing a project it would then refuse.
        self.stage_and_validate()
        project = self.refuse_project(RevisionStatusChoices.RETIRED)

        with self.assertRaises(cutover.CutoverRefused) as caught:
            cutover.enter_cutover(self.migration)

        self.assertIn(project.key, str(caught.exception))

    def test_a_revision_still_awaiting_a_verdict_says_so(self):
        # The common case: the page is opened before the worker validates what staging created.
        self.stage_all()

        blocked = cutover.unservable_projects(self.migration)

        self.assertEqual(len(blocked), 2)
        for entry in blocked:
            self.assertIn('awaiting a verdict', entry['reason'])
            self.assertNotIn('no valid revision', entry['reason'])

    def test_a_revision_that_cannot_be_validated_names_the_reason(self):
        # The revision carries a recorded reason and no lease, which is how validation leaves
        # one it could not judge.
        self.stage_all()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        revision = project.revisions.order_by('-created').first()
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            last_validation_failure='ModuleNotFoundError: No module named "vendor_sdk"'
        )

        entry = next(item for item in cutover.unservable_projects(self.migration) if item['project_key'] == project.key)

        self.assertIn('vendor_sdk', entry['reason'])
        self.assertNotIn('awaiting', entry['reason'])

    def test_a_project_already_serving_its_newest_revision_is_servable(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        activation.activate_revision(project.revisions.get())

        # Its only revision is active rather than valid, so a status test alone would refuse it.
        self.assertEqual(project.revisions.get().status, RevisionStatusChoices.ACTIVE)
        self.assertEqual(cutover.unservable_projects(self.migration), [])

    def test_a_project_serving_an_older_revision_is_servable(self):
        # It keeps serving that revision across the fence, which is what the guard asks.
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        activation.activate_revision(project.revisions.get())
        ScriptProjectRevision.objects.create(project=project, digest='b' * 64, status=RevisionStatusChoices.INVALID)

        project.refresh_from_db()
        self.assertNotEqual(project.active_revision_id, project.revisions.order_by('-created').first().pk)
        self.assertEqual(cutover.unservable_projects(self.migration), [])

    def test_a_project_deleted_after_the_fence_leaves_the_serving_gate(self):
        # The operator deletes one migrated Project after activation put both into service.
        self.stage_and_validate()
        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        cutover.activate_staged(self.migration)
        self.assertEqual(cutover.projects_not_serving(self.migration), [])

        self.project_for(ProjectSourceTypeChoices.UPLOAD).delete()

        self.assertEqual(cutover.projects_not_serving(self.migration), [])

    def test_projects_recreated_after_the_fence_do_not_hold_the_serving_gate(self):
        self.stage_and_validate()
        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        cutover.activate_staged(self.migration)

        for project in ScriptProject.objects.all():
            self.recreate_project(project)

        self.assertEqual(cutover.projects_not_serving(self.migration), [])

    def test_a_project_that_exists_and_serves_nothing_still_holds_the_gate(self):
        # The narrowing above must not swallow the case the gate exists for.
        self.stage_and_validate()
        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        cutover.activate_staged(self.migration)
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        project.active_revision = None
        project.save(update_fields=('active_revision',))

        self.assertEqual(cutover.projects_not_serving(self.migration), [project.key])

    def test_a_module_staging_never_covered_stops_the_fence(self):
        self.stage_and_validate()
        # Added after staging, so the map names a project key no Project row answers to.
        self.legacy_synced_module('reporting/audit.py', SYNCED_SCRIPT)
        added = next(key for key in mapping.project_keys(mapping.build_map()) if key.startswith('reporting'))

        with self.assertRaises(cutover.CutoverRefused) as caught:
            cutover.enter_cutover(self.migration)

        self.assertIn(added, str(caught.exception))
        self.assertIn('has not been staged', str(caught.exception))

    def test_an_unrelated_project_holding_an_upload_key_stops_the_fence(self):
        # A valid revision of its own, which would otherwise carry it past the guard.
        project = self.unrelated_upload_project()
        ScriptProjectRevision.objects.create(project=project, digest='a' * 64, status=RevisionStatusChoices.VALID)
        self.stage_all()

        blocked = {entry['project_key']: entry['reason'] for entry in cutover.unservable_projects(self.migration)}

        self.assertIn('because another Project holds its key', blocked.get(project.key, ''))

    def test_an_unrelated_project_serving_an_upload_key_stops_the_fence_too(self):
        project = self.unrelated_upload_project()
        project.active_revision = ScriptProjectRevision.objects.create(
            project=project, digest='a' * 64, status=RevisionStatusChoices.ACTIVE
        )
        project.save(update_fields=('active_revision',))
        self.stage_all()

        blocked = {entry['project_key']: entry['reason'] for entry in cutover.unservable_projects(self.migration)}

        self.assertIn('because another Project holds its key', blocked.get(project.key, ''))

    def test_a_module_sharing_the_owners_key_stops_the_fence(self):
        real = plan._key

        def shared_upload_key(stem, identity):
            return 'shared-key' if identity[0] == ProjectSourceTypeChoices.UPLOAD else real(stem, identity)

        with mock.patch.object(plan, '_key', shared_upload_key):
            self.stage_and_validate()
            self.assertEqual(cutover.unservable_projects(self.migration), [])
            # Sorts before provision.py, so the Project's owner is the key's last proposal.
            self.legacy_uploaded_module('aaa.py', SYNCED_SCRIPT)
            proposals = [item.name for item in plan.group(legacy_source.legacy_modules()) if item.key == 'shared-key']
            blocked = {entry['project_key']: entry['reason'] for entry in cutover.unservable_projects(self.migration)}

        self.assertEqual(proposals, ['aaa', 'provision'])
        self.assertIn('because another Project holds its key', blocked.get('shared-key', ''))

    def test_an_unrelated_project_holding_a_data_source_key_stops_the_fence(self):
        project = self.unrelated_data_source_key_holder()
        ScriptProjectRevision.objects.create(project=project, digest='a' * 64, status=RevisionStatusChoices.VALID)
        self.stage_all()

        blocked = {entry['project_key']: entry['reason'] for entry in cutover.unservable_projects(self.migration)}

        self.assertIn('because another Project holds its key', blocked.get(project.key, ''))

    def test_a_project_on_another_data_source_holding_the_key_stops_the_fence(self):
        other = DataSource.objects.create(name='Other', type='local', source_url='file:///tmp/other')
        project = self.unrelated_data_source_key_holder(
            source_type=ProjectSourceTypeChoices.DATA_SOURCE, data_source=other, data_path='automation'
        )
        ScriptProjectRevision.objects.create(project=project, digest='a' * 64, status=RevisionStatusChoices.VALID)
        self.stage_all()

        blocked = {entry['project_key']: entry['reason'] for entry in cutover.unservable_projects(self.migration)}

        self.assertIn('because another Project holds its key', blocked.get(project.key, ''))

    def test_a_staged_project_moved_to_another_directory_stops_the_fence(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.DATA_SOURCE)
        ScriptProject.objects.filter(pk=project.pk).update(data_path='elsewhere')

        with self.assertRaises(cutover.CutoverRefused) as caught:
            cutover.enter_cutover(self.migration)

        self.assertIn(
            f'{project.key} has not been staged, because another Project holds its key', str(caught.exception)
        )
        self.migration.refresh_from_db()
        self.assertIsNone(mapping.recorded(self.migration))

    def test_a_project_holding_the_directory_crosses_under_its_own_key(self):
        ScriptProject.objects.create(
            name='Existing automation',
            key='existing-automation',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=self.data_source,
            data_path='automation',
        )
        self.unrelated_data_source_key_holder()
        self.stage_and_validate()

        self.assertEqual(cutover.unservable_projects(self.migration), [])

    def test_a_directory_held_under_another_proposals_key_crosses(self):
        audit = self.legacy_synced_module('reporting/audit.py', SYNCED_SCRIPT)
        proposals = plan.group(legacy_source.legacy_modules())
        automation = ScriptProject.objects.create(
            name='Automation',
            key=next(item.key for item in proposals if item.data_path == 'reporting'),
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=self.data_source,
            data_path='automation',
        )
        reporting = ScriptProject.objects.create(
            name='Reporting',
            key='reporting',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=self.data_source,
            data_path='reporting',
        )
        self.stage_and_validate()

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(cutover.STEP))
        keys = {entry['legacy_pk']: entry['project_key'] for entry in mapping.recorded(self.migration)['modules']}
        self.assertEqual(keys[self.synced.pk], automation.key)
        self.assertEqual(keys[audit.pk], reporting.key)

    def test_the_fence_crosses_once_every_project_can_be_served(self):
        self.stage_and_validate()

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.CUTOVER)
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_projects_recreated_after_the_check_are_not_recorded(self):
        self.stage_and_validate()
        staged = {project.key: str(project.storage_key) for project in ScriptProject.objects.all()}
        check = cutover._check_projects

        def check_then_recreate(run):
            checked = check(run)
            for project in ScriptProject.objects.all():
                self.recreate_project(project)
            return checked

        with mock.patch.object(cutover, '_check_projects', check_then_recreate):
            cutover.enter_cutover(self.migration)

        self.assertFalse(ScriptProject.objects.filter(storage_key__in=staged.values()).exists())
        self.migration.refresh_from_db()
        self.assertEqual(mapping.recorded(self.migration)['storage_keys'], staged)

    def test_a_data_source_project_recreated_during_the_check_stops_the_fence(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.DATA_SOURCE)
        build_map = mapping.build_map

        def build_then_recreate(modules, resolve_existing):
            project_map = build_map(modules, resolve_existing=resolve_existing)
            replacement = self.recreate_project(project)
            ScriptProjectRevision.objects.create(
                project=replacement, digest='a' * 64, status=RevisionStatusChoices.VALID
            )
            return project_map

        with (
            mock.patch.object(mapping, 'build_map', build_then_recreate),
            self.assertRaises(cutover.CutoverRefused) as caught,
        ):
            cutover.enter_cutover(self.migration)

        self.assertIn(
            f'{project.key} has not been staged, because another Project holds its key', str(caught.exception)
        )
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.STAGING)
        self.assertIsNone(mapping.recorded(self.migration))

    def test_a_resumed_crossing_is_not_refused_by_the_guard(self):
        # record_step() is the last statement, so a crash before it leaves the closures done and
        # the map frozen. Re-checking servability there would refuse a fence already half crossed.
        self.stage_and_validate()
        cutover.enter_cutover(self.migration)
        self.crash_after_closing(MigrationStateChoices.CUTOVER)
        self.refuse_project(RevisionStatusChoices.INVALID)

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_a_crossing_that_closed_without_advancing_is_not_refused(self):
        # A version that advanced after the closures could leave this, so an upgraded install can
        # still hold it. The frozen map is what tells the two apart rather than the state.
        self.stage_and_validate()
        cutover.enter_cutover(self.migration)
        self.crash_after_closing(MigrationStateChoices.STAGING)
        self.refuse_project(RevisionStatusChoices.INVALID)

        cutover.enter_cutover(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.CUTOVER)
        self.assertTrue(self.migration.step_done(cutover.STEP))

    def test_a_crossing_left_without_the_record_still_resumes_and_activates(self):
        # A cutover captured by a build that recorded no Project ownership.
        self.stage_and_validate()
        cutover.enter_cutover(self.migration)
        self.migration.journal.pop('created_upload_projects')
        self.crash_after_closing(MigrationStateChoices.CUTOVER)
        self.assertNotIn('created_upload_projects', MigrationRun.objects.get(pk=self.migration.pk).journal)

        cutover.enter_cutover(self.migration)
        results = cutover.activate_staged(self.migration)

        self.assertTrue(self.migration.step_done(cutover.STEP))
        self.assertEqual(sorted(result['outcome'] for result in results), ['activated', 'activated'])

    def test_a_map_recorded_without_storage_keys_still_resolves_by_key(self):
        self.stage_and_validate()
        cutover.enter_cutover(self.migration)
        self.migration.journal['mapping'].pop('storage_keys')
        MigrationRun.objects.filter(pk=self.migration.pk).update(journal=self.migration.journal)
        self.migration.refresh_from_db()

        results = cutover.activate_staged(self.migration)

        self.assertEqual(sorted(result['outcome'] for result in results), ['activated', 'activated'])
