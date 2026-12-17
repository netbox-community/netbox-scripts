from datetime import timedelta
from unittest import mock

from django.test import TestCase
from rq.timeouts import JobTimeoutException

from core.choices import JobStatusChoices
from extras.models import ScriptModule
from netbox_scripts.choices import MigrationStateChoices, ProjectSourceTypeChoices, RevisionStatusChoices
from netbox_scripts.jobs import MigrationActivationJob
from netbox_scripts.migration import cutover, mapping
from netbox_scripts.models import MigrationRun, NetBoxScript, ScriptProject, ScriptProjectRevision
from netbox_scripts.projects import activation
from netbox_scripts.storage import config, service
from netbox_scripts.storage.exceptions import ActivationError, ProjectVanishedError, RevisionCorruptError
from netbox_scripts.tests.migration.test_staging import LegacySourceMixin


class ActivateStagedTestCase(LegacySourceMixin, TestCase):
    """Putting the staged Projects into service, end to end from the built-in rows."""

    def setUp(self):
        super().setUp()
        self.migration = MigrationRun.objects.create(state=MigrationStateChoices.CUTOVER)
        self.migration.record_step(cutover.STEP, counts={})

    def stage_and_validate(self):
        """Stage and validate, then pin that this suite starts from nothing activated."""
        super().stage_and_validate()
        # Capture the mapping after staging, as cutover does.
        self.migration.record_journal(mapping=mapping.build_map())
        self.assertFalse(ScriptProject.objects.filter(active_revision__isnull=False).exists())

    def serving_project(self):
        """Stage, validate and activate, returning the first Project by key that now serves."""
        self.stage_and_validate()
        cutover.activate_staged(self.migration)
        return ScriptProject.objects.filter(active_revision__isnull=False).order_by('key').first()

    def staged(self, project, files, status):
        """Stage a tree as the project's latest source and force its verdict."""
        revision = service.stage_revision(project, files).revision
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(status=status)
        return ScriptProjectRevision.objects.get(pk=revision.pk)

    def outcome(self, results, project):
        return next(result['outcome'] for result in results if result['project_key'] == project.key)

    def test_it_refuses_before_the_fence_has_been_recorded(self):
        # Only one run may be open, so the fenced one goes before the fresh one is created.
        MigrationRun.objects.filter(pk=self.migration.pk).delete()
        fresh = MigrationRun.objects.create(state=MigrationStateChoices.STAGING)

        with self.assertRaises(cutover.CutoverRefused):
            cutover.activate_staged(fresh)

    def test_it_refuses_when_no_migration_is_open(self):
        with self.assertRaises(cutover.CutoverRefused):
            cutover.activate_staged(None)

    def test_activation_makes_the_netbox_scripts_appear(self):
        self.stage_and_validate()
        self.assertFalse(NetBoxScript.objects.exists())

        results = cutover.activate_staged(self.migration)

        self.assertEqual(sorted(result['outcome'] for result in results), ['activated', 'activated'])
        self.assertEqual(ScriptProject.objects.filter(active_revision__isnull=False).count(), 2)
        # The class each legacy module published, now published by the plugin instead.
        self.assertEqual(sorted(NetBoxScript.objects.values_list('class_name', flat=True)), ['Deploy', 'Provision'])

    def test_the_step_is_recorded_with_every_outcome(self):
        self.stage_and_validate()

        cutover.activate_staged(self.migration)

        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(cutover.ACTIVATE_STEP))
        recorded = self.migration.journal['steps'][cutover.ACTIVATE_STEP]['projects']
        self.assertEqual(len(recorded), 2)

    def test_a_project_with_nothing_valid_is_recorded_and_skipped(self):
        self.stage_and_validate()
        # An operator fixes content and stages again, so this is reported rather than raised.
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        ScriptProjectRevision.objects.filter(project=project).update(status=RevisionStatusChoices.INVALID)

        results = cutover.activate_staged(self.migration)

        outcome = next(item for item in results if item['project_key'] == project.key)
        self.assertIn('no valid revision', outcome['outcome'])
        project.refresh_from_db()
        self.assertIsNone(project.active_revision_id)
        # Its sibling still activated, so one project's content problem does not stop the pass.
        self.assertEqual(len([item for item in results if item['outcome'] == 'activated']), 1)

    def test_a_project_whose_activation_raises_is_recorded_and_skipped(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        revision = project.revisions.get()
        real_activate = activation.activate_revision

        def fail_for_target(target, **kwargs):
            # Only the targeted revision fails, so the sibling project's real activation still runs.
            if target.pk == revision.pk:
                raise ActivationError('the backend refused')
            return real_activate(target, **kwargs)

        with (
            mock.patch.object(activation, 'activate_revision', side_effect=fail_for_target),
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'WARNING') as logs,
        ):
            results = cutover.activate_staged(self.migration)

        outcome = next(item for item in results if item['project_key'] == project.key)
        self.assertEqual(outcome['outcome'], 'could not be activated: check the server logs for details')
        self.assertEqual(
            logs.output,
            [
                (
                    f'WARNING:netbox.plugins.netbox_scripts.migration:Revision {revision.pk} of Script Project '
                    f"{project.pk} cannot be activated: ActivationError('the backend refused')"
                )
            ],
        )
        self.assertEqual(outcome['revision_pk'], revision.pk)
        project.refresh_from_db()
        self.assertIsNone(project.active_revision_id)
        # Its sibling still activated, so one project's activation failure does not stop the pass.
        self.assertEqual(len([item for item in results if item['outcome'] == 'activated']), 1)
        self.migration.refresh_from_db()
        recorded = self.migration.journal['steps'][cutover.ACTIVATE_STEP]['projects']
        self.assertEqual(self.outcome(recorded, project), 'could not be activated: check the server logs for details')

    def test_a_backend_failure_records_a_fixed_outcome_and_logs_its_cause(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        storage = config.get_storage()
        real_open = storage.open
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/deploy.py')

        def fail_for_project(name, mode='rb'):
            # Only this project's files fail, so the sibling project's real activation still runs.
            if str(project.storage_key) in name:
                raise error
            return real_open(name, mode)

        with (
            mock.patch.object(storage, 'open', side_effect=fail_for_project),
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged,
        ):
            results = cutover.activate_staged(self.migration)

            self.assertEqual(self.outcome(results, project), 'could not be activated: a storage error occurred')
        self.assertIs(logged.records[0].exc_info[1].__cause__, error)
        project.refresh_from_db()
        self.assertIsNone(project.active_revision_id)
        self.assertEqual(len([item for item in results if item['outcome'] == 'activated']), 1)
        self.migration.refresh_from_db()
        recorded = self.migration.journal['steps'][cutover.ACTIVATE_STEP]['projects']
        self.assertEqual(self.outcome(recorded, project), 'could not be activated: a storage error occurred')

    def test_a_missing_stored_tree_records_a_fixed_outcome(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=FileNotFoundError),
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'WARNING') as logs,
        ):
            results = cutover.activate_staged(self.migration)

        self.assertEqual(self.outcome(results, project), 'could not be activated: check the server logs for details')
        self.assertEqual(
            logs.output,
            [
                (
                    f'WARNING:netbox.plugins.netbox_scripts.migration:Revision {revision.pk} of Script Project '
                    f"{revision.project_id} cannot be activated: RevisionCorruptError('The stored revision "
                    f"{revision.short_digest} is missing.')"
                )
                for revision in ScriptProjectRevision.objects.order_by('project__key')
            ],
        )

    def test_an_unwrapped_os_error_records_the_fixed_outcome(self):
        self.stage_and_validate()
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/deploy.py')
        # The store wraps every backend error today, so a raw one is injected at activate_revision().
        with (
            mock.patch.object(activation, 'activate_revision', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged,
        ):
            results = cutover.activate_staged(self.migration)

            self.assertEqual(
                [result['outcome'] for result in results], ['could not be activated: a storage error occurred'] * 2
            )
        self.assertIs(logged.records[0].exc_info[1], error)

    def test_a_project_holding_no_revision_is_recorded_and_skipped(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        ScriptProjectRevision.objects.filter(project=project).delete()

        results = cutover.activate_staged(self.migration)

        outcome = next(item for item in results if item['project_key'] == project.key)
        self.assertEqual(outcome['outcome'], 'holds no revision')
        self.assertIsNone(outcome['revision_pk'])

    def test_a_deleted_project_is_reported_as_deleted_when_its_activation_raises_a_storage_error(self):
        self.stage_and_validate()
        revisions = dict(ScriptProjectRevision.objects.values_list('project__key', 'pk'))
        # Without the deletion, a vanished row would read as a storage failure and a missing tree as a refusal.
        errors = {
            ProjectSourceTypeChoices.DATA_SOURCE: ProjectVanishedError('gone'),
            ProjectSourceTypeChoices.UPLOAD: RevisionCorruptError('The stored revision is missing.'),
        }

        def delete_then_fail(target, **kwargs):
            project = ScriptProject.objects.get(pk=target.project_id)
            project.delete()
            raise errors[project.source_type]

        with (
            mock.patch.object(activation, 'activate_revision', side_effect=delete_then_fail),
            self.assertNoLogs('netbox.plugins.netbox_scripts.migration', 'WARNING'),
        ):
            results = cutover.activate_staged(self.migration)

        self.assertEqual(
            results,
            [
                {'project_key': key, 'revision_pk': pk, 'outcome': 'no longer exists, nothing to activate'}
                for key, pk in sorted(revisions.items())
            ],
        )

    def test_a_project_deleted_before_its_turn_is_reported_as_deleted(self):
        self.stage_and_validate()
        first, later = ScriptProject.objects.order_by('key')
        first_revision = first.revisions.get()
        real_activate = activation.activate_revision

        def delete_the_later_project(target, **kwargs):
            if target.pk == first_revision.pk:
                later.delete()
            return real_activate(target, **kwargs)

        with mock.patch.object(activation, 'activate_revision', side_effect=delete_the_later_project):
            results = cutover.activate_staged(self.migration)

        self.assertEqual(
            results,
            [
                {'project_key': first.key, 'revision_pk': first_revision.pk, 'outcome': 'activated'},
                {'project_key': later.key, 'revision_pk': None, 'outcome': 'no longer exists, nothing to activate'},
            ],
        )

    def test_a_project_an_operator_made_by_hand_is_left_alone(self):
        self.stage_and_validate()
        untouched = ScriptProject.objects.create(
            name='hand made', key='hand-made', source_type=ProjectSourceTypeChoices.UPLOAD
        )

        results = cutover.activate_staged(self.migration)

        self.assertNotIn(untouched.key, [result['project_key'] for result in results])
        untouched.refresh_from_db()
        self.assertIsNone(untouched.active_revision_id)

    def test_a_second_run_repairs_rather_than_repeats(self):
        self.stage_and_validate()
        cutover.activate_staged(self.migration)
        serving = dict(ScriptProject.objects.values_list('key', 'active_revision_id'))
        script_pks = set(NetBoxScript.objects.values_list('pk', flat=True))

        results = cutover.activate_staged(self.migration)

        self.assertEqual(sorted(result['outcome'] for result in results), ['was already serving this revision'] * 2)
        self.assertEqual(dict(ScriptProject.objects.values_list('key', 'active_revision_id')), serving)
        # Synchronization skips a row that already matches, so the same rows survive untouched.
        self.assertEqual(set(NetBoxScript.objects.values_list('pk', flat=True)), script_pks)

    def test_a_serving_project_keeps_its_revision_when_the_accepted_source_is_invalid(self):
        project = self.serving_project()
        serving = project.active_revision
        older = self.staged(project, {'older.py': b'VALUE = 1\n'}, RevisionStatusChoices.VALID)
        ScriptProjectRevision.objects.filter(pk=older.pk).update(created=serving.created - timedelta(days=1))
        self.staged(project, {'latest.py': b'VALUE = 2\n'}, RevisionStatusChoices.INVALID)

        results = cutover.activate_staged(self.migration)

        project.refresh_from_db()
        self.assertEqual(project.active_revision_id, serving.pk)
        self.assertEqual(
            self.outcome(results, project), 'kept serving its active revision, its latest source is invalid'
        )

    def test_a_serving_project_moves_to_a_newer_valid_source(self):
        project = self.serving_project()
        latest = self.staged(project, {'latest.py': b'VALUE = 2\n'}, RevisionStatusChoices.VALID)

        results = cutover.activate_staged(self.migration)

        project.refresh_from_db()
        self.assertEqual(project.active_revision_id, latest.pk)
        self.assertEqual(self.outcome(results, project), 'activated')

    def test_the_pass_does_not_revert_an_activation_made_after_its_read(self):
        stale = self.serving_project()
        latest = self.staged(stale, {'latest.py': b'VALUE = 2\n'}, RevisionStatusChoices.VALID)
        activation.activate_revision(latest)

        outcome = cutover._activate_project(stale)

        self.assertEqual(ScriptProject.objects.get(pk=stale.pk).active_revision_id, latest.pk)
        self.assertTrue(outcome['outcome'].startswith('could not be activated: '))

    def test_a_second_run_over_fewer_modules_keeps_the_whole_record(self):
        # record_step assigns, so replacing the list would shrink what verification then checks.
        self.stage_and_validate()
        cutover.activate_staged(self.migration)
        self.migration.refresh_from_db()
        first = {entry['project_key'] for entry in self.migration.journal['steps'][cutover.ACTIVATE_STEP]['projects']}
        self.assertEqual(len(first), 2)

        ScriptModule.objects.filter(pk=self.uploaded.pk).delete()
        cutover.activate_staged(self.migration)

        self.migration.refresh_from_db()
        second = {entry['project_key'] for entry in self.migration.journal['steps'][cutover.ACTIVATE_STEP]['projects']}
        self.assertEqual(second, first)

    def test_the_job_reports_what_it_activated(self):
        self.stage_and_validate()

        job = MigrationActivationJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(len(job.data['projects']), 2)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn('2 of 2 Script Project(s) are serving', messages)
        self.assertIn('publishing 2 Script(s)', messages)

    def test_the_job_reports_a_backend_failure_without_its_text(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/deploy.py')
        with mock.patch.object(config.get_storage(), 'open', side_effect=error):
            job = MigrationActivationJob.enqueue(immediate=True)

        job.refresh_from_db()
        messages = [entry['message'] for entry in job.log_entries]
        messages_text = '\n'.join(messages)
        revision = project.revisions.get()
        for value in ('/srv/netbox/private', str(project.storage_key), revision.digest):
            self.assertNotIn(value, messages_text)
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [result['outcome'] for result in job.data['projects']],
            ['could not be activated: a storage error occurred'] * 2,
        )
        self.assertIn(f'Project {project.key} could not be activated: a storage error occurred.', messages)

    def test_the_job_reports_a_missing_stored_tree_with_one_period(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        with mock.patch.object(config.get_storage(), 'open', side_effect=FileNotFoundError):
            job = MigrationActivationJob.enqueue(immediate=True)

        job.refresh_from_db()
        outcome = 'could not be activated: check the server logs for details'
        self.assertEqual(self.outcome(job.data['projects'], project), outcome)
        self.assertIn(f'Project {project.key} {outcome}.', [entry['message'] for entry in job.log_entries])

    def test_the_job_reports_a_project_deleted_during_the_pass_without_an_error(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        revision = project.revisions.get()
        real_activate = activation.activate_revision

        def delete_then_activate(target, **kwargs):
            if target.pk == revision.pk:
                project.delete()
            return real_activate(target, **kwargs)

        with (
            mock.patch.object(activation, 'activate_revision', side_effect=delete_then_activate),
            self.assertNoLogs('netbox.plugins.netbox_scripts.migration', 'ERROR'),
        ):
            job = MigrationActivationJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(self.outcome(job.data['projects'], project), 'no longer exists, nothing to activate')
        self.assertCountEqual(
            [result['outcome'] for result in job.data['projects']],
            ['activated', 'no longer exists, nothing to activate'],
        )
        messages = [entry['message'] for entry in job.log_entries]
        self.assertIn(f'Project {project.key} no longer exists, nothing to activate.', messages)
        self.assertIn(
            '1 of 1 Script Project(s) are serving a revision, publishing 1 Script(s). Repoint the references next.',
            messages,
        )

    def test_the_job_summary_leaves_out_a_project_deleted_after_its_activation(self):
        self.stage_and_validate()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        revision = project.revisions.get()
        real_activate = activation.activate_revision

        def activate_then_delete(target, **kwargs):
            result = real_activate(target, **kwargs)
            if target.pk == revision.pk:
                project.delete()
            return result

        with mock.patch.object(activation, 'activate_revision', side_effect=activate_then_delete):
            job = MigrationActivationJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual([result['outcome'] for result in job.data['projects']], ['activated', 'activated'])
        self.assertIn(
            '1 of 1 Script Project(s) are serving a revision, publishing 1 Script(s). Repoint the references next.',
            [entry['message'] for entry in job.log_entries],
        )

    def test_the_job_reports_projects_recreated_under_mapped_keys_and_leaves_them_alone(self):
        self.stage_and_validate()
        replacements = [self.recreate_project(project) for project in ScriptProject.objects.order_by('key')]
        for replacement in replacements:
            self.staged(replacement, {'later.py': b'VALUE = 1\n'}, RevisionStatusChoices.VALID)

        job = MigrationActivationJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(
            job.data['projects'],
            [
                {
                    'project_key': replacement.key,
                    'revision_pk': None,
                    'outcome': 'is not the Project the cutover recorded, so it was not activated',
                }
                for replacement in replacements
            ],
        )
        self.assertFalse(ScriptProject.objects.filter(active_revision__isnull=False).exists())
        self.assertIn(
            '0 of 0 Script Project(s) are serving a revision, publishing 0 Script(s). Repoint the references next.',
            [entry['message'] for entry in job.log_entries],
        )

    def test_a_recreated_project_and_an_original_one_are_reported_in_key_order(self):
        self.stage_and_validate()
        uploaded = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        replacement = self.recreate_project(self.project_for(ProjectSourceTypeChoices.DATA_SOURCE))
        self.staged(replacement, {'later.py': b'VALUE = 1\n'}, RevisionStatusChoices.VALID)

        results = cutover.activate_staged(self.migration)

        self.assertEqual(
            [(result['project_key'], result['outcome']) for result in results],
            [
                (replacement.key, 'is not the Project the cutover recorded, so it was not activated'),
                (uploaded.key, 'activated'),
            ],
        )
        replacement.refresh_from_db()
        uploaded.refresh_from_db()
        self.assertIsNone(replacement.active_revision_id)
        self.assertIsNotNone(uploaded.active_revision_id)

    def test_the_job_fails_when_the_fence_has_not_been_crossed(self):
        MigrationRun.objects.filter(pk=self.migration.pk).update(state=MigrationStateChoices.STAGING, journal={})

        job = MigrationActivationJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIn('cutover has not been entered', ' '.join(e['message'] for e in job.log_entries))

    def test_the_job_stops_at_a_job_timeout_without_recording_the_pass(self):
        self.stage_and_validate()
        first = ScriptProject.objects.order_by('key').first()
        storage = config.get_storage()
        real_open = storage.open
        timeout = JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')

        def time_out_for_project(name, mode='rb'):
            # Only the first Project times out, so the next one would activate if the pass went on.
            if str(first.storage_key) in name:
                raise timeout
            return real_open(name, mode)

        with mock.patch.object(storage, 'open', side_effect=time_out_for_project):
            job = MigrationActivationJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, repr(timeout))
        self.assertFalse(ScriptProject.objects.filter(active_revision__isnull=False).exists())
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(cutover.ACTIVATE_STEP))
        for private in (str(first.storage_key), first.revisions.get().digest):
            self.assertNotIn(private, str(job.log_entries))

    def test_a_job_timeout_on_a_later_project_keeps_the_earlier_activation(self):
        self.stage_and_validate()
        first, second = ScriptProject.objects.order_by('key')
        storage = config.get_storage()
        real_open = storage.open
        timeout = JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')

        def time_out_for_project(name, mode='rb'):
            if str(second.storage_key) in name:
                raise timeout
            return real_open(name, mode)

        with mock.patch.object(storage, 'open', side_effect=time_out_for_project):
            interrupted = MigrationActivationJob.enqueue(immediate=True)

        interrupted.refresh_from_db()
        self.assertEqual(interrupted.status, JobStatusChoices.STATUS_ERRORED)
        serving = ScriptProject.objects.filter(active_revision__isnull=False)
        self.assertEqual(list(serving.values_list('pk', flat=True)), [first.pk])
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(cutover.ACTIVATE_STEP))

        repeated = MigrationActivationJob.enqueue(immediate=True)

        repeated.refresh_from_db()
        self.assertEqual(repeated.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [result['outcome'] for result in repeated.data['projects']],
            ['was already serving this revision', 'activated'],
        )
