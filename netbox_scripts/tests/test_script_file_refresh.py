import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.db import OperationalError
from django.test import TestCase, override_settings
from django.utils import timezone
from rq.timeouts import JobTimeoutException

from core.choices import JobStatusChoices
from netbox_scripts import branching, jobs
from netbox_scripts.choices import ActivationPolicyChoices, RevisionStatusChoices
from netbox_scripts.constants import VALIDATION_LEASE_SECONDS
from netbox_scripts.forms import ScriptProjectScriptFilesForm
from netbox_scripts.jobs import ProjectScriptFileRefreshJob, RevisionValidationJob
from netbox_scripts.models import (
    NetBoxScript,
    ScriptFile,
    ScriptProject,
    ScriptProjectRevision,
)
from netbox_scripts.projects.activation import activate_revision
from netbox_scripts.projects.ingestion import ingest_upload
from netbox_scripts.storage import config, service, store
from netbox_scripts.storage.exceptions import StorageError
from netbox_scripts.tests.plugin_testing import IN_MEMORY_STORAGES
from netbox_scripts.tests.projects.test_validation import STORAGE_REASON

ALPHA = b"""from netbox_scripts.scripts import Script


class Alpha(Script):
    class Meta:
        name = 'Alpha'

    def run(self, data, commit):
        return 'alpha'
"""

BETA = b"""from netbox_scripts.scripts import Script


class Beta(Script):
    class Meta:
        name = 'Beta'

    def run(self, data, commit):
        return 'beta'
"""


def two_script_file_project(key='deploy-devices', **kwargs):
    """Return a project holding two uploaded files, both declared and enabled."""
    project = ScriptProject.objects.create(name=key.replace('-', ' ').title(), key=key, **kwargs)
    ingest_upload(project, filename='alpha.py', content=ALPHA)
    # Re-read rather than refresh, because current_revision is cached per instance and the
    # second upload has to stage the tree the first one left behind.
    project = ScriptProject.objects.get(pk=project.pk)
    ingest_upload(project, filename='beta.py', content=BETA)
    return ScriptProject.objects.get(pk=project.pk)


@override_settings(STORAGES=IN_MEMORY_STORAGES)
class ScriptFileRefreshEnqueueTestCase(TestCase):
    """What a saved selection leaves behind for a worker to pick up."""

    def setUp(self):
        self.enterContext(mock.patch.object(RevisionValidationJob, 'enqueue_validation', return_value=None))
        self.project = two_script_file_project()

    def test_the_job_row_carries_the_project(self):
        # The pk travels in the payload, because Job.clean() refuses an instance link for a model
        # without the jobs feature.
        job = ProjectScriptFileRefreshJob.enqueue_refresh(self.project)
        job.refresh_from_db()
        self.assertEqual(job.data, {'project_id': self.project.pk})

    def test_enqueueing_does_no_storage_work_of_its_own(self):
        with mock.patch.object(service, 'refresh_revision_script_files') as refresh:
            ProjectScriptFileRefreshJob.enqueue_refresh(self.project)
        refresh.assert_not_called()


@override_settings(STORAGES=IN_MEMORY_STORAGES)
class ProjectScriptFileRefreshJobTestCase(TestCase):
    """The Job body: it restages stored content under the selection as it stands now."""

    def setUp(self):
        self.validated = self.enterContext(
            mock.patch.object(RevisionValidationJob, 'enqueue_validation', return_value=None)
        )
        self.project = two_script_file_project()
        # An operator edits script files on a project whose source already reached a verdict, so
        # the fixture gives it one. A revision still awaiting one is a separate case below.
        ScriptProjectRevision.objects.filter(pk=self.project.current_revision.pk).update(
            status=RevisionStatusChoices.VALID
        )
        self.project = ScriptProject.objects.get(pk=self.project.pk)
        self.validated.reset_mock()

    def run_job(self, project_id=None):
        """Run one refresh Job inline and return it, with the project re-read."""
        job = ProjectScriptFileRefreshJob.enqueue(
            immediate=True, project_id=self.project.pk if project_id is None else project_id
        )
        job.refresh_from_db()
        self.project = ScriptProject.objects.get(pk=self.project.pk)
        return job

    def test_a_changed_selection_stages_a_new_revision(self):
        before = self.project.revisions.count()
        self.project.select_script_files(['alpha.py'])

        self.assertEqual(self.run_job().status, JobStatusChoices.STATUS_COMPLETED)

        self.assertEqual(self.project.revisions.count(), before + 1)
        revision = self.project.latest_revision()
        self.assertEqual([entry['source_path'] for entry in revision.script_file_snapshot], ['alpha.py'])

    def test_the_new_revision_holds_the_content_unchanged(self):
        # The whole point of the primitive: the same stored tree under a new configuration, so
        # the source digest is untouched and only the script file digest moves.
        source = self.project.latest_revision()
        self.project.select_script_files(['alpha.py'])
        self.run_job()

        refreshed = self.project.latest_revision()
        self.assertEqual(refreshed.digest, source.digest)
        self.assertNotEqual(refreshed.script_file_digest, source.script_file_digest)
        self.assertEqual([entry['path'] for entry in refreshed.manifest], ['alpha.py', 'beta.py'])

    def test_the_refresh_restages_the_newest_stored_tree_rather_than_the_active_one(self):
        # The selection can change while a newer revision is still waiting for activation.
        # Restaging what the project serves would drop that revision's content silently.
        active = self.project.revisions.order_by('created').first()
        ScriptProjectRevision.objects.filter(pk=active.pk).update(status=RevisionStatusChoices.ACTIVE)
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active)
        self.project = ScriptProject.objects.get(pk=self.project.pk)
        self.assertEqual([entry['path'] for entry in active.manifest], ['alpha.py'])

        before = self.project.revisions.count()
        self.project.select_script_files(['beta.py'])
        self.run_job()

        self.assertEqual(self.project.revisions.count(), before + 1)
        refreshed = self.project.latest_revision()
        self.assertEqual([entry['path'] for entry in refreshed.manifest], ['alpha.py', 'beta.py'])

    def test_a_changed_selection_hands_the_new_revision_to_validation(self):
        self.project.select_script_files(['alpha.py'])
        self.run_job()
        self.validated.assert_called_once_with(self.project.latest_revision())

    def test_an_unchanged_selection_stages_nothing(self):
        before = self.project.revisions.count()
        self.assertEqual(self.run_job().status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(self.project.revisions.count(), before)

    def test_an_unchanged_selection_enqueues_no_validation(self):
        # Identical content under an identical configuration resolves to the row that already
        # holds a verdict, and only a materialized revision is claimable.
        self.run_job()
        self.validated.assert_not_called()

    def test_an_unchanged_selection_retries_a_revision_still_awaiting_a_verdict(self):
        # The other half of the claimable rule, and the same shape ingestion has: a revision
        # that never reached a verdict is still claimable, so the refresh re-drives it rather
        # than leaving it stranded.
        ScriptProjectRevision.objects.filter(pk=self.project.current_revision.pk).update(
            status=RevisionStatusChoices.MATERIALIZED
        )
        self.run_job()
        self.validated.assert_called_once()

    def test_an_unchanged_selection_reports_an_expired_validation_as_queued_again(self):
        revision = self.project.current_revision
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            status=RevisionStatusChoices.VALIDATING,
            validation_started=timezone.now() - timedelta(seconds=2 * VALIDATION_LEASE_SECONDS),
        )
        self.validated.return_value = mock.sentinel.processing_job

        job = self.run_job()

        self.validated.assert_called_once_with(revision)
        self.assertIn(
            f'Revision {revision.digest[:12]} is queued for validation again, because its validation lease expired.',
            str(job.log_entries),
        )

    def test_an_unchanged_selection_reports_a_live_validation_as_owned(self):
        revision = self.project.current_revision
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            status=RevisionStatusChoices.VALIDATING, validation_started=timezone.now()
        )

        job = self.run_job()

        self.validated.assert_not_called()
        self.assertIn(
            f'Revision {revision.digest[:12]} matches this selection and another run owns it.', str(job.log_entries)
        )

    def test_a_project_with_no_stored_content_completes_with_nothing_to_do(self):
        empty = ScriptProject.objects.create(name='Empty', key='empty')
        job = ProjectScriptFileRefreshJob.enqueue(immediate=True, project_id=empty.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertFalse(empty.revisions.exists())

    def test_a_project_deleted_before_the_job_runs_completes_with_nothing_to_do(self):
        pk = self.project.pk
        self.project.delete()
        with self.assertNoLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR'):
            job = ProjectScriptFileRefreshJob.enqueue(immediate=True, project_id=pk)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)

    def test_a_project_deleted_before_the_job_takes_its_lock_completes_with_nothing_to_do(self):
        pk = self.project.pk
        original = jobs.projects.project_lock

        def delete_then_lock(*args, **kwargs):
            self.project.delete()
            return original(*args, **kwargs)

        with (
            mock.patch.object(jobs.projects, 'project_lock', delete_then_lock),
            self.assertNoLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR'),
        ):
            job = ProjectScriptFileRefreshJob.enqueue(immediate=True, project_id=pk)
        job.refresh_from_db()

        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(
            [entry['message'] for entry in job.log_entries],
            [f'Script Project {pk} no longer exists, nothing to refresh.'],
        )

    def test_a_does_not_exist_for_a_surviving_project_escapes_unchanged(self):
        error = ScriptProjectRevision.DoesNotExist('ScriptProjectRevision matching query does not exist.')

        with mock.patch.object(service, 'refresh_revision_script_files', side_effect=error):
            job = self.run_job()

        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, repr(error))
        self.assertNotIn('no longer exists', str(job.log_entries))

    def test_unsafe_routing_fails_the_job_before_any_work(self):
        with (
            mock.patch.object(branching, 'unsafe_routing_reason', return_value='a branch is active'),
            mock.patch.object(service, 'refresh_revision_script_files') as refresh,
        ):
            job = self.run_job()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        refresh.assert_not_called()

    def test_a_storage_failure_fails_the_job(self):
        self.project.select_script_files(['alpha.py'])
        with mock.patch.object(store, 'verify_revision_tree', side_effect=StorageError('the backend refused')):
            job = self.run_job()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.validated.assert_not_called()

    def test_a_backend_failure_reaches_the_job_log_as_a_fixed_reason(self):
        self.project.select_script_files(['alpha.py'])
        source = self.project.latest_stored_revision()
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/netbox-scripts/deploy.py')

        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR') as logged,
        ):
            job = self.run_job()

            self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
            self.assertIn(
                f'Refreshing the script files of "{self.project}" failed and needs another run: {STORAGE_REASON}',
                [entry['message'] for entry in job.log_entries],
            )
            for private in ('/srv/netbox/private', str(self.project.storage_key), source.digest):
                self.assertNotIn(private, str(job.log_entries))
        self.assertIs(logged.records[0].exc_info[1].__cause__, error)

    def test_a_job_timeout_while_reading_ends_the_job_as_errored(self):
        self.project.select_script_files(['alpha.py'])
        timeout = JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')

        with mock.patch.object(config.get_storage(), 'open', side_effect=timeout):
            job = self.run_job()

        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, repr(timeout))
        self.validated.assert_not_called()

    def test_a_missing_stored_tree_keeps_its_own_text_in_the_job_log(self):
        self.project.select_script_files(['alpha.py'])
        source = self.project.latest_stored_revision()

        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=FileNotFoundError),
            self.assertNoLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR'),
        ):
            job = self.run_job()

        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIn(
            f'Refreshing the script files of "{self.project}" failed and needs another run: The stored revision '
            f'{source.short_digest} is missing.',
            [entry['message'] for entry in job.log_entries],
        )
        for private in (str(self.project.storage_key), source.digest):
            self.assertNotIn(private, str(job.log_entries))


@override_settings(STORAGES=IN_MEMORY_STORAGES)
class ScriptFilesFormTestCase(TestCase):
    """The form enqueues a refresh only when the selection actually moved."""

    def setUp(self):
        self.enterContext(mock.patch.object(RevisionValidationJob, 'enqueue_validation', return_value=None))
        self.project = two_script_file_project()
        self.enqueued = self.enterContext(
            mock.patch.object(ProjectScriptFileRefreshJob, 'enqueue_refresh', return_value=None)
        )

    def save(self, paths):
        form = ScriptProjectScriptFilesForm(data={'script_files_1': paths}, instance=self.project)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        return form

    def test_a_changed_selection_enqueues_the_job(self):
        self.save(['alpha.py'])
        self.enqueued.assert_called_once_with(self.project)

    def test_an_unchanged_selection_enqueues_nothing(self):
        # A selection that did not move resolves to the revision that already exists, so the
        # comparison keeps an unchanged save out of the Job list entirely.
        self.save(['alpha.py', 'beta.py'])
        self.enqueued.assert_not_called()

    def test_an_emptied_selection_enqueues_the_job(self):
        self.save([])
        self.enqueued.assert_called_once_with(self.project)

    def test_the_declarations_are_still_reconciled(self):
        self.save(['alpha.py'])
        enabled = ScriptFile.objects.filter(project=self.project, enabled=True)
        self.assertEqual(set(enabled.values_list('source_path', flat=True)), {'alpha.py'})
        # Deselection is `enabled`, never a row delete, because Script rows and Job
        # history reference the declaration.
        self.assertEqual(ScriptFile.objects.filter(project=self.project).count(), 2)

    def test_accepting_a_preselected_undeclared_file_enqueues_a_refresh(self):
        self.project = ScriptProject.objects.create(name='Single candidate', key='single-candidate')
        service.stage_revision(self.project, {'only.py': b'VALUE = 1\n'})
        form = self.save(['only.py'])
        self.assertEqual(form.initial['script_files'], ['only.py'])
        self.assertTrue(self.project.script_files.filter(source_path='only.py', enabled=True).exists())
        self.enqueued.assert_called_once_with(self.project)


@override_settings(STORAGES=IN_MEMORY_STORAGES)
class ScriptFileRefreshPolicyTestCase(TestCase):
    """The chain a selection change sets off, and what the activation policy does with it."""

    def setUp(self):
        # A private cache root per test. The default sits under the shared temporary directory,
        # where a group-writable ancestor makes the tier refuse to import.
        root = Path(tempfile.mkdtemp(prefix='nbcs-script-files-'))
        root.chmod(0o700)
        self.addCleanup(shutil.rmtree, root, True)
        self.enterContext(override_settings(PLUGINS_CONFIG={'netbox_scripts': {'runtime_cache_root': str(root)}}))
        # A worker would pick the validation up. Its queue handoff never fires under TestCase, so
        # it runs inline here and the whole chain stays inside one test.
        self.enterContext(
            mock.patch.object(
                RevisionValidationJob,
                'enqueue_validation',
                side_effect=lambda revision, **kwargs: RevisionValidationJob.enqueue(
                    immediate=True, revision_pk=revision.pk
                ),
            )
        )

    def refresh(self, project):
        """Run one refresh Job to completion and return the project's newest revision."""
        job = ProjectScriptFileRefreshJob.enqueue(immediate=True, project_id=project.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        return ScriptProject.objects.get(pk=project.pk)

    def test_an_automatic_project_ends_up_serving_the_new_selection(self):
        project = two_script_file_project(key='automatic', activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID)
        self.assertEqual(NetBoxScript.objects.filter(project=project).count(), 2)

        project.select_script_files(['alpha.py'])
        project = self.refresh(project)

        revision = project.latest_revision()
        self.assertEqual(revision.status, RevisionStatusChoices.ACTIVE)
        self.assertEqual(project.active_revision_id, revision.pk)
        # Retirement rather than deletion, so the Job history a row accumulated survives.
        self.assertTrue(NetBoxScript.objects.get(project=project, class_name='Alpha').is_executable)
        self.assertTrue(NetBoxScript.objects.get(project=project, class_name='Beta').is_retired)

    def test_a_manual_project_reaches_valid_and_keeps_serving_what_it_had(self):
        project = two_script_file_project(key='manual', activation_policy=ActivationPolicyChoices.MANUAL)
        served = project.active_revision_id

        project.select_script_files(['alpha.py'])
        project = self.refresh(project)

        revision = project.latest_revision()
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)
        self.assertEqual(project.active_revision_id, served)

    def test_an_upload_project_has_a_route_at_all(self):
        # The bug this fixes: an uploaded project could not apply a selection by any means,
        # because re-uploading identical content resolves to the revision that already exists.
        project = two_script_file_project(key='uploaded', activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID)
        project.select_script_files([])
        project = self.refresh(project)

        self.assertEqual(project.latest_revision().script_file_snapshot, [])
        self.assertFalse(NetBoxScript.objects.filter(project=project, is_retired=False).exists())

    def test_reselecting_the_original_set_reuses_and_activates_its_revision(self):
        project = two_script_file_project(
            key='round-trip', activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID
        )
        original = project.active_revision_id
        project.select_script_files(['alpha.py'])
        project = self.refresh(project)
        self.assertNotEqual(project.active_revision_id, original)
        project.select_script_files(['alpha.py', 'beta.py'])
        project = self.refresh(project)
        self.assertEqual(project.active_revision_id, original)
        self.assertEqual(project.source_revision_id, original)
        self.assertEqual(project.source_state, 'The active revision is the newest source.')

    def test_reselecting_the_served_set_on_a_manual_project_reports_it_as_current(self):
        project = two_script_file_project(key='manual-round-trip', activation_policy=ActivationPolicyChoices.MANUAL)
        original = activate_revision(project.latest_revision()).revision.pk
        project.select_script_files(['alpha.py'])
        project = self.refresh(project)
        self.assertEqual(project.latest_revision().status, RevisionStatusChoices.VALID)
        project.select_script_files(['alpha.py', 'beta.py'])
        project = self.refresh(project)
        self.assertEqual((project.active_revision_id, project.source_revision_id), (original, original))
        self.assertEqual(project.latest_revision().status, RevisionStatusChoices.VALID)
        self.assertEqual(project.source_state, 'The active revision is the newest source.')

    def test_reselecting_a_retired_set_on_a_manual_project_reports_it_as_waiting(self):
        project = two_script_file_project(key='manual-reuse', activation_policy=ActivationPolicyChoices.MANUAL)
        original = activate_revision(project.latest_revision()).revision
        project.select_script_files(['alpha.py'])
        project = self.refresh(project)
        served = activate_revision(project.latest_revision()).revision
        project.select_script_files(['alpha.py', 'beta.py'])
        project = self.refresh(project)

        self.assertEqual((project.active_revision_id, project.source_revision_id), (served.pk, original.pk))
        self.assertEqual(project.activatable_revision(), original)
        self.assertEqual(project.source_state, 'Reused source is valid and waiting to be activated.')
        self.assertTrue(NetBoxScript.objects.get(project=project, class_name='Beta').is_retired)

    def test_a_reused_set_is_offered_over_a_newer_retired_revision(self):
        project = two_script_file_project(key='manual-three', activation_policy=ActivationPolicyChoices.MANUAL)
        original = activate_revision(project.latest_revision()).revision
        project.select_script_files(['alpha.py'])
        project = self.refresh(project)
        activate_revision(project.latest_revision())
        project.select_script_files(['beta.py'])
        project = self.refresh(project)
        served = activate_revision(project.latest_revision()).revision
        project.select_script_files(['alpha.py', 'beta.py'])
        project = self.refresh(project)

        self.assertEqual((project.active_revision_id, project.source_revision_id), (served.pk, original.pk))
        self.assertEqual(project.activatable_revision(), original)
        self.assertEqual(project.source_state, 'Reused source is valid and waiting to be activated.')

    def test_a_refresh_interrupted_before_acceptance_keeps_its_revision_visible(self):
        project = two_script_file_project(
            key='interrupted', activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID
        )
        served = project.active_revision_id
        project.select_script_files(['alpha.py'])
        with mock.patch.object(service, '_accept_source', side_effect=OperationalError('deadlock detected')):
            job = ProjectScriptFileRefreshJob.enqueue(immediate=True, project_id=project.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        project = ScriptProject.objects.get(pk=project.pk)
        self.assertEqual((project.active_revision_id, project.source_revision_id), (served, served))
        self.assertEqual(project.latest_revision().status, RevisionStatusChoices.MATERIALIZED)
        self.assertEqual(project.source_state, 'New source is waiting to be validated.')
