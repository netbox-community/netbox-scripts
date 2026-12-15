import uuid
from datetime import timedelta
from unittest import mock

import django_rq
from django.test import TestCase
from django.utils import timezone
from redis.exceptions import RedisError
from rq.job import Job as RQJob

from core.choices import JobStatusChoices
from core.models import Job
from extras.models import EventRule, Script, ScriptModule
from netbox_scripts.choices import RevisionStatusChoices
from netbox_scripts.migration import cleanup, mapping, plan, references, verification
from netbox_scripts.models import MigrationRun, NetBoxScript, ScriptProject, ScriptProjectRevision
from netbox_scripts.tests.migration.test_cleanup import CleanupMixin
from netbox_scripts.tests.migration.test_staging import LEGACY_SCRIPT
from users.models import ObjectPermission
from utilities.testing.mixins import RQQueueTestMixin


class VerificationMixin(RQQueueTestMixin, CleanupMixin):
    """A migration taken as far as each case needs, and a way to read one check out of the report."""

    @staticmethod
    def named(report, name):
        """Return one check out of a report."""
        return next(check for check in report['checks'] if check['name'] == name)

    def rq_task(self, job):
        """Put a fetchable RQ task in place for one Job row, with no worker involved."""
        queue = django_rq.get_queue(job.queue_name or 'default')
        task = RQJob.create(
            func='netbox.jobs.JobRunner.handle',
            kwargs={},
            connection=queue.connection,
            id=str(job.job_id),
            timeout=600,
        )
        task.save()
        return task

    def waiting_schedule(self, run, *, name='nightly deploy', status=JobStatusChoices.STATUS_SCHEDULED):
        """Journal one captured schedule as recreated into a live Job, and return that Job."""
        job = Job.objects.create(name=name, job_id=uuid.uuid4(), status=status)
        run.journal['schedules'] = [{'job_pk': 4242, 'name': name}]
        run.journal['recreated_schedules'] = {'4242': job.pk}
        run.save(update_fields=('journal',))
        return job


class VerificationBeforeAnythingTestCase(VerificationMixin, TestCase):
    """What the report says when there is nothing to verify, which must not read as a pass."""

    def test_it_reports_rather_than_raising_when_no_migration_exists(self):
        MigrationRun.objects.all().delete()

        report = verification.verify()

        self.assertEqual(report['status'], plan.WARNING)
        self.assertIn('nothing to verify', str(self.named(report, verification.MODULES)['message']))

    def test_every_check_waits_for_the_step_it_verifies(self):
        # Before the cutover nothing is wrong, so nothing may report blocking.
        report = verification.verify(self.migration)

        self.assertEqual(report['status'], plan.WARNING)
        self.assertEqual({check['level'] for check in report['checks']}, {plan.WARNING})

    def test_an_unfinished_built_in_job_before_cutover_does_not_block(self):
        job = self.script_job(self.script)
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_PENDING)

        check = self.named(verification.verify(self.migration), verification.JOBS)

        self.assertEqual(check['level'], plan.WARNING)
        self.assertIn('not been repointed yet', str(check['message']))

    def test_it_reads_the_latest_run_rather_than_the_open_one(self):
        # A finished run is closed, and it is exactly the one worth verifying.
        run = self.repoint_all()
        cleanup.retire_legacy(run)
        self.assertIsNone(MigrationRun.current())

        report = verification.verify()

        self.assertNotIn('nothing to verify', str(self.named(report, verification.MODULES)['message']))


class VerificationAfterAFullRunTestCase(VerificationMixin, TestCase):
    """A migration that landed, and the proof that reading it changes nothing."""

    def setUp(self):
        super().setUp()
        # A source rule: moving one needs no host registry, so the green case is reachable.
        self.rule = self.source_rule()

    def test_only_the_modules_check_is_short_of_ready(self):
        # Every reference has moved and the modules are still there, so the report tracks that.
        run = self.repoint_all()

        report = verification.verify(run)

        self.assertEqual(len(report['checks']), 5)
        self.assertEqual(report['status'], plan.WARNING)
        modules = self.named(report, verification.MODULES)
        self.assertEqual(modules['level'], plan.WARNING)
        self.assertIn('not been retired yet', str(modules['message']))
        others = [check for check in report['checks'] if check['name'] != verification.MODULES]
        self.assertEqual({check['level'] for check in others}, {plan.READY})

    def test_each_check_names_what_it_read(self):
        run = self.repoint_all()

        report = verification.verify(run)

        for check in report['checks']:
            with self.subTest(check=check['name']):
                self.assertTrue(str(check['source']))

    def test_the_scripts_check_reads_the_built_in_rows_while_they_are_there(self):
        run = self.repoint_all()

        check = self.named(verification.verify(run), verification.SCRIPTS)

        self.assertIn('built-in', str(check['source']))

    def test_it_changes_nothing(self):
        run = self.repoint_all()
        before = self.snapshot()

        verification.verify(run)
        verification.verify(run)

        self.assertEqual(self.snapshot(), before)

    def test_an_unfinished_job_and_its_task_are_unchanged(self):
        run = self.repoint_all()
        job = self.script_job(self.script)
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_PENDING)
        task = self.rq_task(job)
        before = self.snapshot()
        job_before = Job.objects.filter(pk=job.pk).values().get()
        task_before = task.to_dict()

        report = verification.verify(run)

        self.assertEqual(self.named(report, verification.JOBS)['level'], plan.BLOCKING)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(Job.objects.filter(pk=job.pk).values().get(), job_before)
        self.assertEqual(RQJob.fetch(task.id, connection=task.connection).to_dict(), task_before)

    def snapshot(self):
        """Row counts plus the field values a migration moves, which is what a mutation would show."""
        return {
            'modules': ScriptModule.objects.count(),
            'scripts': Script.objects.count(),
            'jobs': Job.objects.count(),
            'rules': EventRule.objects.count(),
            'permissions': ObjectPermission.objects.count(),
            'netbox_scripts': NetBoxScript.objects.count(),
            'projects': ScriptProject.objects.count(),
            'runs': MigrationRun.objects.count(),
            'serving': sorted(ScriptProject.objects.values_list('key', 'active_revision_id')),
            'retired': sorted(NetBoxScript.objects.values_list('class_name', 'is_retired')),
            'enabled_rules': sorted(EventRule.objects.values_list('pk', 'enabled')),
            'enabled_permissions': sorted(ObjectPermission.objects.values_list('pk', 'enabled')),
            'journal': MigrationRun.objects.first().journal,
            'state': MigrationRun.objects.first().state,
        }


class VerificationFailureTestCase(VerificationMixin, TestCase):
    """Each check failing for its own reason."""

    def test_a_project_serving_nothing_blocks_the_modules_check(self):
        run = self.repoint_all()
        project = ScriptProject.objects.filter(active_revision__isnull=False).first()
        project.active_revision = None
        project.save(update_fields=('active_revision',))

        check = self.named(verification.verify(run), verification.MODULES)

        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(project.key, str(check['message']))

    def test_projects_recreated_under_migrated_keys_block_the_modules_check(self):
        run = self.repoint_all()
        for project in ScriptProject.objects.all():
            replacement = self.recreate_project(project)
            replacement.active_revision = ScriptProjectRevision.objects.create(
                project=replacement, digest='a' * 64, status=RevisionStatusChoices.ACTIVE
            )
            replacement.save(update_fields=('active_revision',))

        check = self.named(verification.verify(run), verification.MODULES)

        self.assertEqual(check['level'], plan.BLOCKING)
        for key in ScriptProject.objects.values_list('key', flat=True):
            self.assertIn(key, str(check['message']))

    def test_a_module_with_no_plugin_identity_blocks_the_modules_check(self):
        # build_map records these under 'unmapped', which until now nothing read.
        run = self.repoint_all()
        recorded = mapping.recorded(run)
        recorded['unmapped'] = [{'legacy_pk': 4242, 'path': 'weird-name.py', 'reason': 'not importable'}]
        run.journal['mapping'] = recorded
        run.save(update_fields=('journal',))

        check = self.named(verification.verify(run), verification.MODULES)

        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn('weird-name.py', str(check['message']))

    def test_a_retired_netbox_script_blocks_the_scripts_check(self):
        run = self.repoint_all()
        script = self.plugin_script()
        script.is_retired = True
        script.save(update_fields=('is_retired',))

        check = self.named(verification.verify(run), verification.SCRIPTS)

        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(script.class_name, str(check['message']))

    def test_a_soft_deleted_script_does_not_block_the_scripts_check(self):
        # It publishes nothing, so requiring a resolution would report blocking on every run.
        retired = Script.objects.create(module=self.synced, name='OldDeploy')
        Script.objects.filter(pk=retired.pk).update(is_executable=False)
        run = self.repoint_all()

        check = self.named(verification.verify(run), verification.SCRIPTS)

        self.assertEqual(check['level'], plan.READY)
        self.assertNotIn('OldDeploy', str(check['message']))

    def test_retired_scripts_sharing_a_class_name_are_each_named(self):
        # An upload stages into a Project of its own, beside the synced Deploy's.
        self.legacy_uploaded_module('deploy_again.py', LEGACY_SCRIPT)
        run = self.repoint_all()
        scripts = NetBoxScript.objects.filter(class_name='Deploy')
        synced, uploaded = scripts.order_by('module_path').values_list('project__key', flat=True)
        scripts.update(is_retired=True)

        check = self.named(verification.verify(run), verification.SCRIPTS)

        labels = ', '.join(sorted((f'{synced}:deploy.Deploy', f'{uploaded}:deploy_again.Deploy')))
        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(f'2 Script(s) that replace a built-in one are retired: {labels}.', str(check['message']))

    def test_unresolved_scripts_sharing_a_class_name_are_each_named(self):
        self.legacy_uploaded_module('deploy_again.py', LEGACY_SCRIPT)
        run = self.repoint_all()
        scripts = NetBoxScript.objects.filter(class_name='Deploy')
        synced, uploaded = scripts.order_by('module_path').values_list('project__key', flat=True)
        scripts.delete()

        check = self.named(verification.verify(run), verification.SCRIPTS)

        labels = ', '.join(sorted((f'{synced}:deploy.Deploy', f'{uploaded}:deploy_again.Deploy')))
        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(f'2 built-in Custom Script(s) resolve to no Script: {labels}.', str(check['message']))

    def test_a_permission_regranted_on_the_built_in_feature_blocks_its_check(self):
        run = self.repoint_all()
        regranted = ObjectPermission.objects.create(name='regranted by hand', actions=['run'])
        regranted.object_types.add(self.script_type)

        check = self.named(verification.verify(run), verification.PERMISSIONS)

        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(
            '1 permission(s) name the built-in feature and this migration never captured them: '
            f'"regranted by hand" (ID {regranted.pk}).',
            str(check['message']),
        )

    def test_a_permission_the_repoint_left_withdrawn_warns_rather_than_blocks(self):
        # Left untranslated on purpose, so it names the feature for good and is restated every run.
        self.permission(constraints={'name': 'Deploy'})
        run = self.repoint_all()

        check = self.named(verification.verify(run), verification.PERMISSIONS)

        self.assertEqual(check['level'], plan.WARNING)
        self.assertIn('built-in scripts', str(check['message']))
        self.assertIn('left withdrawn', str(check['message']))

    def test_permissions_sharing_a_name_left_withdrawn_are_each_named(self):
        first = self.permission(constraints={'name': 'Deploy'})
        second = self.permission(constraints={'name': 'Report'})
        run = self.repoint_all()

        check = self.named(verification.verify(run), verification.PERMISSIONS)

        labels = ', '.join(sorted(f'"built-in scripts" (ID {permission.pk})' for permission in (first, second)))
        self.assertEqual(check['level'], plan.WARNING)
        self.assertIn(
            '2 permission(s) could not be moved onto the plugin and were left withdrawn for you to recreate: '
            f'{labels}.',
            str(check['message']),
        )

    def test_an_event_rule_created_after_the_cutover_blocks_its_check(self):
        # Not in the journal, so the migration never saw it and it is a genuine fault.
        run = self.repoint_all()
        self.source_rule(name='granted after the fact')

        check = self.named(verification.verify(run), verification.EVENT_RULES)

        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn('never captured', str(check['message']))

    def test_a_job_naming_a_built_in_module_warns_rather_than_blocks(self):
        # The repoint leaves these on purpose, so the report must not read as a fault to fix.
        self.module_job(self.synced)
        run = self.repoint_all()

        check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.WARNING)
        self.assertIn('1 finished Job(s)', str(check['message']))

    def test_unfinished_built_in_jobs_block_even_when_history_remains(self):
        run = self.repoint_all()
        self.module_job(self.synced)
        jobs = [self.script_job(self.script), self.module_job(self.synced)]
        keys = [job.pk for job in jobs]
        # A recurring successor is unfinished work just like a one-off run.
        Job.objects.filter(pk=jobs[0].pk).update(interval=1440)

        for status in JobStatusChoices.ENQUEUED_STATE_CHOICES:
            with self.subTest(status=status):
                Job.objects.filter(pk__in=keys).update(
                    status=status,
                    scheduled=timezone.now() + timedelta(days=1)
                    if status == JobStatusChoices.STATUS_SCHEDULED
                    else None,
                )

                report = verification.verify(run)
                check = self.named(report, verification.JOBS)

                self.assertEqual(report['status'], plan.BLOCKING)
                self.assertEqual(check['level'], plan.BLOCKING)
                self.assertIn(
                    f'2 built-in Custom Script Job(s) are still waiting or running: {keys[0]}, {keys[1]}.',
                    str(check['message']),
                )
                self.assertIn('may still execute built-in Custom Scripts', str(check['message']))
                self.assertIn('built-in rows', str(check['source']))

    def test_an_unfinished_built_in_job_blocks_once_cutover_has_completed(self):
        self.cross_over()
        job = self.script_job(self.script, status=JobStatusChoices.STATUS_SCHEDULED)
        references.repoint_job_history(self.migration)

        report = verification.verify(self.migration)

        check = self.named(report, verification.JOBS)
        self.assertEqual(report['status'], plan.BLOCKING)
        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(f'1 built-in Custom Script Job(s) are still waiting or running: {job.pk}.', str(check['message']))

    def test_a_finished_recurring_built_in_job_is_history(self):
        run = self.repoint_all()
        job = self.script_job(self.script)
        Job.objects.filter(pk=job.pk).update(scheduled=timezone.now() - timedelta(days=1), interval=1440)

        for status in JobStatusChoices.TERMINAL_STATE_CHOICES:
            with self.subTest(status=status):
                Job.objects.filter(pk=job.pk).update(status=status)

                check = self.named(verification.verify(run), verification.JOBS)

                self.assertEqual(check['level'], plan.WARNING)
                self.assertIn('1 finished Job(s)', str(check['message']))

    def test_a_captured_schedule_with_no_live_counterpart_warns(self):
        # NetBox names every UI and REST run "Run Script", so only the Job IDs tell these apart.
        run = self.repoint_all()
        done = Job.objects.create(name='Run Script', job_id=uuid.uuid4(), status=JobStatusChoices.STATUS_COMPLETED)
        run.journal['schedules'] = [{'job_pk': pk, 'name': 'Run Script'} for pk in (4243, 4241, 4242)]
        run.journal['recreated_schedules'] = {'4241': done.pk}
        run.save(update_fields=('journal',))

        check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.WARNING)
        self.assertIn(
            '2 of the 3 captured schedule(s) were not recreated, or were recreated into a job that failed: '
            '"Run Script" (Job 4242), "Run Script" (Job 4243).',
            str(check['message']),
        )

    def test_a_recreated_schedule_with_a_live_job_reads_ready(self):
        run = self.repoint_all()
        self.rq_task(self.waiting_schedule(run))

        check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.READY)
        self.assertIn('live jobs', str(check['source']))

    def test_a_recreated_schedule_whose_recorded_job_aged_out_does_not_warn(self):
        # The journal names a number no row answers to, which is the ordinary end state.
        run = self.repoint_all()
        run.journal['schedules'] = [{'job_pk': 4242, 'name': 'nightly deploy'}]
        run.journal['recreated_schedules'] = {'4242': 999999}
        run.save(update_fields=('journal',))

        check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.READY)

    def test_a_recreated_schedule_the_queue_never_received_blocks(self):
        # The journal claims it and the row survives, so only the queue can say it will never fire.
        run = self.repoint_all()
        healthy = Job.objects.create(name='Run Script', job_id=uuid.uuid4(), status=JobStatusChoices.STATUS_SCHEDULED)
        lost = Job.objects.create(name='Run Script', job_id=uuid.uuid4(), status=JobStatusChoices.STATUS_SCHEDULED)
        self.rq_task(healthy)
        run.journal['schedules'] = [{'job_pk': pk, 'name': 'Run Script'} for pk in (4242, 4243)]
        run.journal['recreated_schedules'] = {'4242': healthy.pk, '4243': lost.pk}
        run.save(update_fields=('journal',))

        check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(
            f'so they will never run: "Run Script" (Job 4243, recreated as Job {lost.pk}). Recreate each one by hand.',
            str(check['message']),
        )
        self.assertIn('queue', str(check['source']))

    def test_a_recurrence_that_already_fired_is_not_reported(self):
        # The ordinary end state, and what the probe's waiting-rows scope exists for.
        run = self.repoint_all()
        self.waiting_schedule(run, status=JobStatusChoices.STATUS_COMPLETED)

        check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.READY)

    def test_a_lost_schedule_is_reported_ahead_of_finished_built_in_history(self):
        # The queueless one names work the operator can do. The lingering Job is left on purpose.
        self.module_job(self.synced)
        run = self.repoint_all()
        self.waiting_schedule(run)

        check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.BLOCKING)

    def test_an_unfinished_built_in_job_is_reported_ahead_of_a_lost_schedule(self):
        run = self.repoint_all()
        job = self.script_job(self.script)
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_PENDING)
        self.waiting_schedule(run)

        check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(f'still waiting or running: {job.pk}.', str(check['message']))

    def test_an_unfinished_built_in_job_is_reported_without_reading_the_queue(self):
        run = self.repoint_all()
        job = self.script_job(self.script)
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_PENDING)
        self.waiting_schedule(run)

        with mock.patch.object(RQJob, 'fetch') as fetch:
            check = self.named(verification.verify(run), verification.JOBS)

        fetch.assert_not_called()
        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(f'still waiting or running: {job.pk}.', str(check['message']))

    def test_a_queue_that_cannot_be_read_warns_rather_than_naming_every_schedule_lost(self):
        # No schedule is named: an unread queue says nothing about any one of them.
        run = self.repoint_all()
        self.rq_task(self.waiting_schedule(run))

        with mock.patch.object(RQJob, 'fetch', side_effect=RedisError('connection refused')):
            check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.WARNING)
        self.assertNotIn('nightly deploy', str(check['message']))
        self.assertIn('journal alone', str(check['source']))

    def test_a_recreated_schedule_whose_job_failed_warns(self):
        run = self.repoint_all()
        done = Job.objects.create(name='Run Script', job_id=uuid.uuid4(), status=JobStatusChoices.STATUS_COMPLETED)
        errored = Job.objects.create(name='Run Script', job_id=uuid.uuid4(), status=JobStatusChoices.STATUS_ERRORED)
        failed = Job.objects.create(name='Run Script', job_id=uuid.uuid4(), status=JobStatusChoices.STATUS_FAILED)
        run.journal['schedules'] = [{'job_pk': pk, 'name': 'Run Script'} for pk in (4244, 4243, 4242)]
        run.journal['recreated_schedules'] = {'4244': done.pk, '4243': errored.pk, '4242': failed.pk}
        run.save(update_fields=('journal',))

        check = self.named(verification.verify(run), verification.JOBS)

        self.assertEqual(check['level'], plan.WARNING)
        self.assertIn(
            '2 of the 3 captured schedule(s) were not recreated, or were recreated into a job that failed: '
            f'"Run Script" (Job 4242, recreated as Job {failed.pk}), '
            f'"Run Script" (Job 4243, recreated as Job {errored.pk}).',
            str(check['message']),
        )


class VerificationAfterCleanupTestCase(VerificationMixin, TestCase):
    """The report once the built-in rows are gone, which must not pass vacuously."""

    def setUp(self):
        super().setUp()
        self.rule = self.source_rule()

    def test_it_still_passes_and_says_the_built_in_rows_are_gone(self):
        run = self.repoint_all()
        cleanup.retire_legacy(run)
        run.refresh_from_db()
        self.assertFalse(ScriptModule.objects.exists())

        report = verification.verify(run)

        self.assertEqual(report['status'], plan.READY, [str(check['message']) for check in report['checks']])
        self.assertIn('gone', str(self.named(report, verification.SCRIPTS)['message']))

    def test_the_modules_check_counts_the_projects_the_journal_recorded(self):
        run = self.repoint_all()
        cleanup.retire_legacy(run)
        run.refresh_from_db()

        check = self.named(verification.verify(run), verification.MODULES)

        self.assertEqual(check['level'], plan.READY)
        self.assertIn('2', str(check['message']))

    def test_a_project_recreated_after_cleanup_does_not_count_as_publishing(self):
        run = self.repoint_all()
        cleanup.retire_legacy(run)
        run.refresh_from_db()
        replacement = self.recreate_project(ScriptProject.objects.get(key__startswith='automation'))
        NetBoxScript.objects.create(project=replacement, module_path='deploy', class_name='Deploy')

        check = self.named(verification.verify(run), verification.SCRIPTS)

        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn(replacement.key, str(check['message']))

    def test_a_migrated_helper_project_is_not_reported_as_barren(self):
        # It was never expected to publish: the map records no script for it, and staging
        # deliberately declared none. Reporting it would make a landed migration read BLOCKING.
        self.legacy_synced_module('shared/util.py', b'def describe():\n    return 1\n')
        run = self.repoint_all()
        cleanup.retire_legacy(run)
        run.refresh_from_db()

        check = self.named(verification.verify(run), verification.SCRIPTS)

        self.assertNotEqual(check['level'], plan.BLOCKING)

    def test_a_project_publishing_nothing_blocks_once_the_built_in_rows_are_gone(self):
        run = self.repoint_all()
        cleanup.retire_legacy(run)
        run.refresh_from_db()
        NetBoxScript.objects.all().delete()

        check = self.named(verification.verify(run), verification.SCRIPTS)

        self.assertEqual(check['level'], plan.BLOCKING)
        self.assertIn('publish no Script', str(check['message']))


class VerificationOfRepointedRulesTestCase(VerificationMixin, TestCase):
    """The half of the Event Rules check that only means something where the action registry exists."""

    def test_a_repointed_rule_that_is_enabled_again_passes(self):
        self.action_rule()
        run = self.repoint_all()

        check = self.named(verification.verify(run), verification.EVENT_RULES)

        self.assertEqual(check['level'], plan.READY)

    def test_a_rule_left_disabled_by_the_repoint_warns(self):
        rule = self.action_rule()
        run = self.repoint_all()
        rule.refresh_from_db()
        rule.enabled = False
        rule.save(update_fields=('enabled',))

        check = self.named(verification.verify(run), verification.EVENT_RULES)

        self.assertEqual(check['level'], plan.WARNING)
        self.assertIn(str(rule), str(check['message']))
