import uuid
from unittest import mock

from django.core.files.storage import storages
from django.test import TestCase

from core.choices import JobStatusChoices
from core.models import Job, ObjectType
from extras.models import EventRule, Script, ScriptModule
from netbox_scripts.choices import MigrationStateChoices
from netbox_scripts.jobs import MigrationCleanupJob
from netbox_scripts.migration import cleanup, cutover, references
from netbox_scripts.models import MigrationRun, ScriptProject
from netbox_scripts.tests.migration.test_references import ReferenceMigrationMixin
from netbox_scripts.tests.migration.test_staging import HELPER, LEGACY_SCRIPT


class CleanupMixin(ReferenceMigrationMixin):
    """A migration that has crossed the fence, activated, and moved its Job history."""

    def repointed(self):
        """Take the migration to the state cleanup is the next step from, every reference step done."""
        return self.repoint_all()

    def repoint_all(self):
        """Run every reference pass in the order the job runs them."""
        self.cross_over()
        references.repoint_event_rules(self.migration)
        references.repoint_permissions(self.migration)
        references.repoint_job_history(self.migration)
        references.recreate_schedules(self.migration)
        self.migration.refresh_from_db()
        return self.migration

    def module_type(self):
        return ObjectType.objects.get_for_model(ScriptModule, for_concrete_model=False)

    def module_job(self, module, *, status=JobStatusChoices.STATUS_COMPLETED):
        """One Job naming a built-in script module, which older NetBox versions created."""
        return Job.objects.create(
            name='sync',
            object_type=self.module_type(),
            object_id=module.pk,
            job_id=uuid.uuid4(),
            queue_name='default',
            status=status,
        )

    def blocked_module(self, module):
        """Hold one module back with something an operator can clear: live, unresolved history."""
        stranded = Script.objects.create(module=module, name='Removed')
        return self.script_job(stranded)

    def script_job(self, script, *, status=JobStatusChoices.STATUS_COMPLETED):
        """One Job naming a built-in Custom Script."""
        return Job.objects.create(
            name=script.name,
            object_type=self.script_type,
            object_id=script.pk,
            job_id=uuid.uuid4(),
            queue_name='default',
            status=status,
        )


class CleanupRefusalTestCase(CleanupMixin, TestCase):
    """What cleanup refuses, and why each refusal exists."""

    def test_it_refuses_when_no_migration_is_open(self):
        with self.assertRaises(cutover.CutoverRefused):
            cleanup.retire_legacy(None)

    def test_the_job_fails_when_no_migration_is_open(self):
        MigrationRun.objects.filter(pk=self.migration.pk).update(state=MigrationStateChoices.MIGRATED)

        job = MigrationCleanupJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIn('nothing left to retire', ' '.join(entry['message'] for entry in job.log_entries))

    def test_it_refuses_before_the_fence_has_been_recorded(self):
        with self.assertRaises(cutover.CutoverRefused):
            cleanup.retire_legacy(self.migration)

    def test_it_refuses_before_the_job_history_has_moved(self):
        # Deleting a Script takes its Job rows with it, so this ordering is the whole guarantee.
        self.cross_over()

        with self.assertRaises(cutover.CutoverRefused) as refused:
            cleanup.retire_legacy(self.migration)

        self.assertIn('Job history', str(refused.exception))

    def test_it_refuses_when_the_schedules_step_has_not_finished(self):
        # A schedule is recreated through the rows this pass deletes, so deleting first loses it.
        self.cross_over()
        references.repoint_event_rules(self.migration)
        references.repoint_permissions(self.migration)
        references.repoint_job_history(self.migration)
        self.migration.refresh_from_db()

        with self.assertRaises(cutover.CutoverRefused) as refused:
            cleanup.retire_legacy(self.migration)

        self.assertIn(references.SCHEDULES_STEP, str(refused.exception))

    def test_it_is_not_ready_until_every_reference_step_is_done(self):
        self.cross_over()
        self.assertFalse(cleanup.ready(self.migration))

        run = self.repoint_all()

        self.assertTrue(cleanup.ready(run))

    def test_a_refusal_deletes_nothing(self):
        self.cross_over()

        with self.assertRaises(cutover.CutoverRefused):
            cleanup.retire_legacy(self.migration)

        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertTrue(ScriptModule.objects.filter(pk=self.uploaded.pk).exists())


class CleanupDeletionTestCase(CleanupMixin, TestCase):
    """What a complete pass deletes, and what it deliberately leaves alone."""

    def test_it_deletes_every_mapped_module_and_its_scripts(self):
        run = self.repointed()

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['modules'], 2)
        self.assertEqual(counts['blocked'], 0)
        self.assertEqual(counts['retained'], 0)
        self.assertEqual(warnings, [])
        self.assertFalse(ScriptModule.objects.exists())
        self.assertFalse(Script.objects.exists())

    def test_the_stored_source_is_deleted_with_the_module(self):
        # Proves the instance path ran: QuerySet.delete() skips the delete() that removes the file.
        run = self.repointed()
        path = self.uploaded.file_path
        self.assertTrue(storages['scripts'].exists(path))

        cleanup.retire_legacy(run)

        self.assertFalse(storages['scripts'].exists(path))

    def test_it_reaches_the_migrated_state_and_records_when(self):
        run = self.repointed()

        cleanup.retire_legacy(run)

        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)
        self.assertIsNotNone(run.completed)
        self.assertTrue(run.step_done(cleanup.STEP))

    def test_an_interrupted_completion_leaves_the_run_open_for_a_retry(self):
        run = self.repointed()
        with (
            mock.patch.object(MigrationRun, 'record_step', side_effect=RuntimeError('stopped')),
            self.assertRaises(RuntimeError),
        ):
            cleanup.retire_legacy(run)

        retry = MigrationRun.current()
        self.assertEqual(retry.pk, run.pk)
        self.assertEqual(retry.state, MigrationStateChoices.CUTOVER)

        cleanup.retire_legacy(retry)

        retry.refresh_from_db()
        self.assertEqual(retry.state, MigrationStateChoices.MIGRATED)
        self.assertTrue(retry.step_done(cleanup.STEP))

    def test_a_second_pass_changes_nothing_and_returns_what_the_first_recorded(self):
        run = self.repointed()
        first = cleanup.retire_legacy(run)
        run.refresh_from_db()

        second, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(second, first)
        self.assertEqual(warnings, [])

    def test_a_module_this_migration_never_staged_is_left_alone(self):
        # The scope is the map the fence froze, so a module added afterwards is not in it.
        run = self.repointed()
        other = self.legacy_uploaded_module('unrelated.py', b'x = 1\n')

        counts = cleanup.retire_legacy(run)

        self.assertTrue(ScriptModule.objects.filter(pk=other.pk).exists())
        self.assertEqual(counts['unserved'], 0)

    def test_a_report_rooted_module_is_left_alone(self):
        # The built-in manager admits reports as well, and a migration never staged one.
        run = self.repointed()
        report = self.legacy_uploaded_module('audit.py', b'x = 1\n')
        ScriptModule.objects.filter(pk=report.pk).update(file_root='reports')

        cleanup.retire_legacy(run)

        self.assertTrue(ScriptModule.objects.filter(pk=report.pk).exists())

    def test_a_module_whose_project_serves_nothing_is_left_in_place(self):
        run = self.repointed()
        project = ScriptProject.objects.get(key__startswith='automation')
        project.active_revision = None
        project.save(update_fields=('active_revision',))

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['unserved'], 1)
        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertTrue(any('not' in warning and 'serving' in warning for warning in warnings))
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.CUTOVER)

    def test_a_deleted_project_lets_its_modules_go_and_the_run_close(self):
        # One migrated Project is gone, and one of its built-in modules publishes nothing.
        helper = self.legacy_synced_module('automation/util.py', HELPER)
        run = self.repointed()
        ScriptProject.objects.get(key__startswith='automation').delete()

        counts = cleanup.retire_legacy(run)

        self.assertEqual(counts['blocked'], 0)
        self.assertFalse(ScriptModule.objects.filter(pk=helper.pk).exists())
        self.assertFalse(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)

    def test_a_deleted_project_still_cannot_take_job_history_with_it(self):
        # Consent to delete the Project is not consent to destroy history the module carries.
        run = self.repointed()
        self.module_job(self.synced)
        ScriptProject.objects.get(key__startswith='automation').delete()

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['retained'], 1)
        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertTrue(any('Job history of its own' in warning for warning in warnings))

    def test_a_deleted_projects_history_does_not_hide_an_event_rule(self):
        run = self.repointed()
        ScriptProject.objects.get(key__startswith='automation').delete()
        self.script_job(self.script)
        rule = self.action_rule()

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual((counts['blocked'], counts['retained']), (1, 0))
        self.assertTrue(any('Repoint the rule' in warning for warning in warnings))
        rule.delete()
        self.assertEqual(cleanup.retire_legacy(run)['retained'], 1)
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)

    def test_projects_recreated_under_deleted_projects_keys_do_not_hold_their_modules(self):
        run = self.repointed()
        for project in ScriptProject.objects.all():
            self.recreate_project(project)

        counts = cleanup.retire_legacy(run)

        self.assertEqual(counts['unserved'], 0)
        self.assertEqual(counts['blocked'], 0)
        self.assertFalse(ScriptModule.objects.exists())
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)

    def test_the_plugin_still_serves_what_the_built_in_feature_did(self):
        run = self.repointed()
        script = self.plugin_script()

        cleanup.retire_legacy(run)

        script.refresh_from_db()
        self.assertFalse(script.is_retired)
        self.assertIsNotNone(script.project.active_revision)

    def test_the_sweep_reports_what_still_names_the_built_in_feature(self):
        run = self.repointed()

        counts = cleanup.retire_legacy(run)

        self.assertEqual(counts['jobs'], 0)
        self.assertIn('event_rules', counts)
        self.assertIn('permissions', counts)


class CleanupHistoryGuardTestCase(CleanupMixin, TestCase):
    """The per-module refusal, which is the safety net the whole ordering exists for."""

    def assert_unfinished_job_blocks(self, run, job):
        reference = (job.object_type_id, job.object_id, job.status)

        counts = cleanup.retire_legacy(run)

        self.assertEqual(counts['blocked'], 1)
        self.assertEqual(counts['retained'], 0)
        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertFalse(ScriptModule.objects.filter(pk=self.uploaded.pk).exists())
        self.assertTrue(storages['scripts'].exists(self.synced.file_path))
        job.refresh_from_db()
        self.assertEqual((job.object_type_id, job.object_id, job.status), reference)
        run.refresh_from_db()
        # The run keeps a repeated warning once, so a later status reads the first status's refusal.
        self.assertTrue(
            any('waiting or running' in warning and 'Clean up built-in modules' in warning for warning in run.warnings)
        )
        # A status missing from unfinished_script_jobs() would fall through to these refusals instead.
        self.assertFalse(any('The reference pass has completed' in warning for warning in run.warnings))
        self.assertEqual(run.state, MigrationStateChoices.CUTOVER)
        self.assertIsNone(run.completed)
        self.assertFalse(run.step_done(cleanup.STEP))
        self.assertEqual(MigrationRun.current(), run)

    def assert_retained_history_does_not_hide_unfinished_jobs(self, run):
        job = self.script_job(self.script)
        for status in JobStatusChoices.ENQUEUED_STATE_CHOICES:
            with self.subTest(status=status):
                job.status = status
                job.save(update_fields=('status',))
                self.assert_unfinished_job_blocks(run, job)

        job.status = JobStatusChoices.STATUS_COMPLETED
        job.save(update_fields=('status',))

        counts = cleanup.retire_legacy(run)

        self.assertEqual(counts['blocked'], 0)
        self.assertEqual(counts['retained'], 1)
        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertTrue(Job.objects.filter(pk=job.pk).exists())
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)
        self.assertTrue(run.step_done(cleanup.STEP))

    def test_module_history_does_not_hide_an_unfinished_script_job(self):
        run = self.repointed()
        history = self.module_job(self.synced)

        self.assert_retained_history_does_not_hide_unfinished_jobs(run)

        self.assertTrue(Job.objects.filter(pk=history.pk).exists())

    def test_retired_script_history_does_not_hide_an_unfinished_script_job(self):
        retired = Script.objects.create(module=self.synced, name='OldDeploy', is_executable=False)
        history = self.script_job(retired)
        run = self.repointed()

        self.assert_retained_history_does_not_hide_unfinished_jobs(run)

        self.assertTrue(Job.objects.filter(pk=history.pk).exists())

    def test_unfinished_module_jobs_block_cleanup(self):
        run = self.repointed()
        job = self.module_job(self.synced)

        for status in JobStatusChoices.ENQUEUED_STATE_CHOICES:
            with self.subTest(status=status):
                job.status = status
                job.save(update_fields=('status',))
                self.assert_unfinished_job_blocks(run, job)

    def test_unfinished_retired_script_jobs_block_cleanup(self):
        run = self.repointed()
        retired = Script.objects.create(module=self.synced, name='OldDeploy', is_executable=False)
        job = self.script_job(retired)

        for status in JobStatusChoices.ENQUEUED_STATE_CHOICES:
            with self.subTest(status=status):
                job.status = status
                job.save(update_fields=('status',))
                self.assert_unfinished_job_blocks(run, job)

    def test_unfinished_live_script_jobs_block_cleanup(self):
        run = self.repointed()
        job = self.script_job(self.script)

        for status in JobStatusChoices.ENQUEUED_STATE_CHOICES:
            with self.subTest(status=status):
                job.status = status
                job.save(update_fields=('status',))
                self.assert_unfinished_job_blocks(run, job)

    def test_a_module_whose_live_script_holds_history_blocks_and_its_sibling_is_deleted(self):
        run = self.repointed()
        stranded = Script.objects.create(module=self.synced, name='Removed')
        job = self.script_job(stranded)

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['blocked'], 1)
        self.assertEqual(counts['modules'], 1)
        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertFalse(ScriptModule.objects.filter(pk=self.uploaded.pk).exists())
        self.assertTrue(Job.objects.filter(pk=job.pk).exists())
        self.assertTrue(any('still has Custom Script Jobs' in warning for warning in warnings))

    def test_history_from_a_run_after_repointing_names_a_remedy_rather_than_the_pass(self):
        run = self.repointed()
        self.script_job(self.script)

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['blocked'], 1)
        self.assertTrue(
            any(
                'has completed and will not move them' in warning and 'before deleting them' in warning
                for warning in warnings
            )
        )
        self.assertFalse(any('Run that pass again' in warning for warning in warnings))

    def test_a_module_holding_its_own_job_history_is_retained_and_the_run_still_closes(self):
        # No plugin row can hold these, and JobsMixin.delete() would take them without the guard.
        run = self.repointed()
        jobs = [self.module_job(self.synced, status=status) for status in JobStatusChoices.TERMINAL_STATE_CHOICES]

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['retained'], 1)
        self.assertEqual(counts['blocked'], 0)
        self.assertEqual(Job.objects.filter(pk__in=[job.pk for job in jobs]).count(), len(jobs))
        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertTrue(any(self.synced.python_name in warning for warning in warnings))
        # Nothing an operator does clears this, so holding the run open would strand it forever.
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)

    def test_a_soft_deleted_script_does_not_hold_the_run_open(self):
        # The normal state of a long-lived installation, and nothing can take that history over.
        retired = Script.objects.create(module=self.synced, name='OldDeploy')
        Script.objects.filter(pk=retired.pk).update(is_executable=False)
        jobs = [self.script_job(retired, status=status) for status in JobStatusChoices.TERMINAL_STATE_CHOICES]
        run = self.repointed()

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['retained'], 1)
        self.assertEqual(counts['blocked'], 0)
        self.assertEqual(Job.objects.filter(pk__in=[job.pk for job in jobs]).count(), len(jobs))
        self.assertTrue(any('left the file' in warning for warning in warnings))
        # The reference pass has to have closed too, or this could never have been reached.
        self.assertTrue(run.step_done(references.HISTORY_STEP))
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)

    def test_a_module_publishing_an_unresolved_class_is_not_deleted(self):
        # Deleting it would leave a script that used to run unable to run at all.
        run = self.repointed()
        self.plugin_script().delete()

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['blocked'], 1)
        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertTrue(any('resolves to' in warning for warning in warnings))
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.CUTOVER)

    def test_a_module_whose_only_replacement_is_retired_is_not_deleted(self):
        # An older revision was activated, or a sync dropped the class, so the plugin row is retired.
        run = self.repointed()
        script = self.plugin_script()
        script.is_retired = True
        script.save(update_fields=('is_retired',))

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['blocked'], 1)
        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertTrue(any('retired' in warning for warning in warnings))
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.CUTOVER)

    def test_a_retired_replacement_clears_once_the_project_republishes(self):
        # synchronize_scripts writes is_retired False on every republish, so this is recoverable.
        run = self.repointed()
        script = self.plugin_script()
        script.is_retired = True
        script.save(update_fields=('is_retired',))
        cleanup.retire_legacy(run)

        script.is_retired = False
        script.save(update_fields=('is_retired',))
        counts = cleanup.retire_legacy(run)

        self.assertEqual(counts['blocked'], 0)
        self.assertFalse(ScriptModule.objects.filter(pk=self.synced.pk).exists())

    def test_a_blocked_pass_records_its_warnings_on_the_run(self):
        # The run page is where outstanding work is gathered, and this pass exists to leave some.
        run = self.repointed()
        self.blocked_module(self.synced)

        cleanup.retire_legacy(run)

        run.refresh_from_db()
        self.assertTrue(any(self.synced.python_name in warning for warning in run.warnings))

    def test_a_refusal_survives_a_later_failed_deletion(self):
        # The synced module sorts first by path, so its refusal is recorded before the upload is deleted.
        run = self.repointed()
        self.blocked_module(self.synced)

        with (
            mock.patch.object(ScriptModule, 'delete', side_effect=OSError('storage unavailable')),
            self.assertRaises(OSError),
        ):
            cleanup.retire_legacy(run)

        run.refresh_from_db()
        self.assertTrue(ScriptModule.objects.filter(pk=self.uploaded.pk).exists())
        self.assertTrue(
            any(
                self.synced.python_name in warning and 'still has Custom Script Jobs' in warning
                for warning in run.warnings
            )
        )

    def test_a_repeated_cleanup_job_logs_no_recorded_warning_again(self):
        self.repointed()
        self.module_job(self.synced)
        self.blocked_module(self.uploaded)
        retained = (
            '1 module(s) remain in place to preserve Job history that no replacement Script can own. The '
            "migration run's page records the reasons."
        )
        blocked = (
            '1 module(s) were left in place for now, and the migration remains open. Review the warnings recorded '
            "on the migration run's page, resolve the outstanding issues, then run this again."
        )

        first = MigrationCleanupJob.enqueue(immediate=True)
        retry = MigrationCleanupJob.enqueue(immediate=True)

        first.refresh_from_db()
        retry.refresh_from_db()
        first_warnings = [entry['message'] for entry in first.log_entries if entry['level'] == 'warning']
        self.assertTrue(any(self.synced.python_name in warning for warning in first_warnings))
        self.assertTrue(any(self.uploaded.python_name in warning for warning in first_warnings))
        self.assertFalse([entry for entry in retry.log_entries if entry['level'] == 'warning'])
        for pass_job in (first, retry):
            info = [entry['message'] for entry in pass_job.log_entries if entry['level'] == 'info']
            self.assertIn(retained, info)
            self.assertIn(blocked, info)

    def test_a_blocked_pass_stays_resumable(self):
        run = self.repointed()
        job = self.blocked_module(self.synced)

        cleanup.retire_legacy(run)

        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.CUTOVER)
        self.assertFalse(run.step_done(cleanup.STEP))
        self.assertEqual(MigrationRun.current(), run)

        job.delete()
        counts = cleanup.retire_legacy(run)

        self.assertEqual(counts['blocked'], 0)
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)

    def test_a_partial_pass_over_nested_folders_still_sees_what_it_skipped(self):
        # Deleting the shallower module changes what the deeper one would group into.
        deep = self.legacy_synced_module('automation/deep/b.py', LEGACY_SCRIPT)
        run = self.repointed()
        held = self.blocked_module(deep)

        first = cleanup.retire_legacy(run)
        self.assertEqual(first['blocked'], 1)
        self.assertTrue(ScriptModule.objects.filter(pk=deep.pk).exists())
        self.assertFalse(ScriptModule.objects.filter(pk=self.synced.pk).exists())

        held.delete()
        second = cleanup.retire_legacy(run)

        self.assertEqual(second['unserved'], 0)
        self.assertEqual(second['modules'], 1)
        self.assertFalse(ScriptModule.objects.filter(pk=deep.pk).exists())
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)

    def test_a_stranded_script_holding_history_is_named_by_what_the_operator_can_fix(self):
        # Both refusals apply to this module.
        run = self.repointed()
        self.script_job(self.script)
        self.plugin_script().delete()

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['blocked'], 1)
        self.assertTrue(any('stage it again' in str(warning) for warning in warnings))
        self.assertFalse(any('before deleting them' in str(warning) for warning in warnings))

    def test_a_helper_only_module_does_not_hold_the_migration_open(self):
        # Its Project declares nothing, so the revision is vacuously valid and can be activated,
        # which is what lets this module be deleted like any other.
        helper = self.legacy_synced_module('shared/util.py', b'def describe():\n    return 1\n')
        run = self.repointed()

        counts = cleanup.retire_legacy(run)

        self.assertEqual(counts['unserved'], 0)
        self.assertFalse(ScriptModule.objects.filter(pk=helper.pk).exists())
        run.refresh_from_db()
        self.assertEqual(run.state, MigrationStateChoices.MIGRATED)

    def test_the_stored_source_of_a_skipped_module_survives(self):
        run = self.repointed()
        self.blocked_module(self.uploaded)
        path = self.uploaded.file_path

        cleanup.retire_legacy(run)

        self.assertTrue(storages['scripts'].exists(path))


class LegacyFeatureStateTestCase(CleanupMixin, TestCase):
    """
    What an installation is left holding, read without any plugin code in the path.

    This is the honest form of "disabling the plugin does not reactivate the built-in feature": every
    closure the migration makes is a row in a core table, so the guarantee is whatever those rows say.
    """

    def test_every_closure_is_a_core_row_that_survives_the_plugin(self):
        # A source rule: moving one needs no host registry, and this has to hold on either line.
        permission = self.permission()
        rule = self.source_rule()
        run = self.repointed()
        references.repoint_event_rules(run)
        references.repoint_permissions(run)
        run.refresh_from_db()

        cleanup.retire_legacy(run)

        # Nothing left to discover, and nothing left to run.
        self.assertFalse(ScriptModule.objects.exists())
        self.assertFalse(Script.objects.exists())
        # Rows core reads on its own. What closes the feature is that none of them still names it.
        permission.refresh_from_db()
        self.assertNotIn(self.script_type.pk, permission.object_types.values_list('pk', flat=True))
        self.assertNotIn(self.script_type.pk, rule.object_types.values_list('pk', flat=True))

    def test_the_projects_the_migration_created_are_what_remains(self):
        run = self.repointed()

        cleanup.retire_legacy(run)

        self.assertTrue(ScriptProject.objects.exists())
        for project in ScriptProject.objects.all():
            self.assertIsNotNone(project.active_revision)


class CleanupAfterActionRepointTestCase(CleanupMixin, TestCase):
    """What cleanup does once an Event Rule's action has actually moved, which needs the registry."""

    def test_a_repointed_action_does_not_hold_its_module_back(self):
        # The rule has to exist before the fence, because the reference pass replays only the
        # journal the cutover froze.
        rule = self.action_rule()
        run = self.repointed()

        counts = cleanup.retire_legacy(run)

        self.assertEqual(counts['blocked'], 0)
        self.assertTrue(EventRule.objects.filter(pk=rule.pk).exists())
        self.assertFalse(ScriptModule.objects.filter(pk=self.synced.pk).exists())

    def test_a_rule_that_appeared_after_the_fence_holds_its_module_back(self):
        # Uncaptured, so no pass moved it, but an operator can repoint it, so it blocks rather than being retained.
        run = self.repointed()
        rule = self.action_rule()

        counts, warnings = self.warnings_added(cleanup.retire_legacy, run)

        self.assertEqual(counts['blocked'], 1)
        self.assertEqual(counts['retained'], 0)
        self.assertTrue(EventRule.objects.filter(pk=rule.pk).exists())
        self.assertTrue(ScriptModule.objects.filter(pk=self.synced.pk).exists())
        self.assertTrue(any('will not move it' in warning and 'Repoint the rule' in warning for warning in warnings))
        run.refresh_from_db()
        self.assertNotEqual(run.state, MigrationStateChoices.MIGRATED)
