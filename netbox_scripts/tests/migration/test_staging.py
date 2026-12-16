import hashlib
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import storages
from django.test import TestCase, override_settings
from django.utils import timezone

from core.choices import JobStatusChoices, ManagedFileRootPathChoices
from core.models import DataFile, DataSource
from extras.models import Script, ScriptModule
from netbox_scripts.choices import (
    ActivationPolicyChoices,
    MigrationStateChoices,
    ProjectSourceTypeChoices,
    RevisionStatusChoices,
)
from netbox_scripts.constants import VALIDATION_LEASE_SECONDS
from netbox_scripts.jobs import MigrationStagingJob, RevisionValidationJob
from netbox_scripts.jobs import migration as staging_module
from netbox_scripts.migration import plan, source, staging
from netbox_scripts.models import (
    MigrationRun,
    ScriptFile,
    ScriptProject,
    ScriptProjectRevision,
)
from netbox_scripts.projects import ingestion
from netbox_scripts.tests.plugin_testing import IN_MEMORY_STORAGES, claimed_while_waiting, discard_tree

LEGACY_SCRIPT = b"""from extras.scripts import Script


class Deploy(Script):
    def run(self, data, commit):
        return 'deployed'
"""

NATIVE_SCRIPT = b"""from netbox_scripts.scripts import Script


class Provision(Script):
    def run(self, data, commit):
        return 'provisioned'
"""

# Beside the script in the repository and never a legacy module of its own, because the built-in
# feature syncs one file per row. A migrated project holds it.
HELPER = b"""def describe():
    return 'helper'
"""


class LegacySourceMixin:
    """The built-in content every staging and cutover suite works from."""

    def setUp(self):
        scripts_root = tempfile.mkdtemp(prefix='legacy-scripts-')
        self.addCleanup(discard_tree, Path(scripts_root))
        self.enterContext(
            override_settings(
                STORAGES={
                    **IN_MEMORY_STORAGES,
                    'scripts': {
                        'BACKEND': 'django.core.files.storage.FileSystemStorage',
                        'OPTIONS': {'location': scripts_root, 'allow_overwrite': True},
                    },
                }
            )
        )
        self.cache_root = Path(tempfile.mkdtemp())
        self.enterContext(
            override_settings(PLUGINS_CONFIG={'netbox_scripts': {'runtime_cache_root': str(self.cache_root)}})
        )
        self.addCleanup(discard_tree, self.cache_root)

        self.data_source = DataSource.objects.create(
            name='Automation', type='local', source_url='file:///tmp/automation'
        )
        self.synced = self.legacy_synced_module('automation/deploy.py', LEGACY_SCRIPT)
        self.data_file('automation/helpers.py', HELPER)
        self.uploaded = self.legacy_uploaded_module('provision.py', NATIVE_SCRIPT)

    def data_file(self, path, content):
        """Add one file to the Data Source's synchronized inventory."""
        # last_updated is editable=False with no auto_now, so a fixture has to set it.
        return DataFile.objects.create(
            source=self.data_source,
            path=path,
            size=len(content),
            hash=hashlib.sha256(content).hexdigest(),
            data=content,
            last_updated=timezone.now(),
        )

    def legacy_synced_module(self, path, content):
        """Create a built-in script module fed by a Data Source file."""
        module = ScriptModule(file_root=ManagedFileRootPathChoices.SCRIPTS, data_file=self.data_file(path, content))
        # file_root is validated before save() forces it, and full_clean() writes the bytes.
        module.full_clean()
        module.save()
        return module

    def legacy_uploaded_module(self, path, content):
        """Create a built-in script module holding uploaded content."""
        storages['scripts'].save(path, ContentFile(content))
        return ScriptModule.objects.create(file_path=path)

    def stage_all(self):
        modules = source.legacy_modules()
        return staging.stage(plan.group(modules), modules, MigrationRun.current() or MigrationRun.start())

    def stage_and_validate(self):
        """Stage every legacy module and drive each revision to a verdict, activating none."""
        for result in self.stage_all():
            revision = ScriptProjectRevision.objects.get(pk=result['revision_pk'])
            RevisionValidationJob.enqueue_validation(revision, immediate=True)

    def project_for(self, source_type):
        return ScriptProject.objects.get(source_type=source_type)

    def recreate_project(self, project):
        """Replace a Project with a new one using the same key and source."""
        project.delete()
        return ScriptProject.objects.create(
            name='Recreated',
            key=project.key,
            source_type=project.source_type,
            data_source_id=project.data_source_id,
            data_path=project.data_path,
        )

    def unrelated_upload_project(self):
        """Create an unrelated Project under the uploaded module's proposed key."""
        proposals = plan.group(source.legacy_modules())
        key = next(item.key for item in proposals if item.source_type == ProjectSourceTypeChoices.UPLOAD)
        return ScriptProject.objects.create(name='Unrelated', key=key, source_type=ProjectSourceTypeChoices.UPLOAD)

    def unrelated_data_source_key_holder(self, **fields):
        """Create an unrelated Project under the key proposed for the synced module's directory."""
        proposals = plan.group(source.legacy_modules())
        key = next(item.key for item in proposals if item.source_type == ProjectSourceTypeChoices.DATA_SOURCE)
        return ScriptProject.objects.create(name='Unrelated', key=key, **fields)


class ExistingProjectStagingTestCase(LegacySourceMixin, TestCase):
    """A Project an operator already made is reused only where reusing it changes nothing."""

    def existing(self, data_path, policy):
        """Create a Script Project on the same Data Source as the built-in content."""
        return ScriptProject.objects.create(
            name=f'existing {data_path}',
            key=f'existing-{data_path.replace("/", "-")}',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=self.data_source,
            data_path=data_path,
            activation_policy=policy,
        )

    def assert_staging_blocked(self, project, finding):
        """Run the staging Job and check that the finding blocked it before it opened a run or staged anything."""
        job = MigrationStagingJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIn(finding, ' '.join(entry['message'] for entry in job.log_entries))
        self.assertEqual(list(ScriptProject.objects.values_list('pk', flat=True)), [project.pk])
        self.assertFalse(ScriptFile.objects.exists())
        self.assertFalse(ScriptProjectRevision.objects.exists())
        self.assertFalse(MigrationRun.objects.exists())

    def test_a_path_overlapping_an_existing_project_is_reported_not_raised(self):
        # The model refuses the pair, and the pass has to survive to stage its other Projects.
        self.existing('automation/deploy', ActivationPolicyChoices.MANUAL)

        results = self.stage_all()

        refused = [result for result in results if result.get('refused')]
        self.assertEqual(len(refused), 1)
        self.assertIn('overlaps', refused[0]['refused'])
        self.assertTrue(ScriptProject.objects.filter(source_type=ProjectSourceTypeChoices.UPLOAD).exists())

    def test_a_path_claimed_while_staging_waited_is_reported_not_raised(self):
        with claimed_while_waiting(self.data_source, 'automation/deploy', name='Concurrent Claim'):
            results = self.stage_all()

        refused = [result for result in results if result.get('refused')]
        self.assertEqual(len(refused), 1)
        self.assertIn('Concurrent Claim', refused[0]['refused'])
        self.assertTrue(ScriptProject.objects.filter(source_type=ProjectSourceTypeChoices.UPLOAD).exists())

    def test_a_reused_project_on_an_automatic_policy_is_refused_before_it_activates(self):
        # An exact path match, so staging reuses this Project rather than creating its own.
        self.existing('automation', ActivationPolicyChoices.AUTOMATIC_IF_VALID)

        results = self.stage_all()

        refused = [result for result in results if result.get('refused')]
        self.assertEqual(len(refused), 1)
        for result in results:
            if result.get('revision_pk'):
                RevisionValidationJob.enqueue_validation(
                    ScriptProjectRevision.objects.get(pk=result['revision_pk']), immediate=True
                )
        self.assertIsNone(ScriptProject.objects.get(data_path='automation').active_revision_id)

    def test_a_reused_root_project_keeps_its_name(self):
        existing = ScriptProject.objects.create(
            name='Operator Root',
            key='operator-root',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=self.data_source,
            data_path='',
            activation_policy=ActivationPolicyChoices.MANUAL,
        )
        self.legacy_synced_module('top.py', LEGACY_SCRIPT)

        self.stage_all()

        self.assertEqual(
            list(
                ScriptProject.objects.filter(source_type=ProjectSourceTypeChoices.DATA_SOURCE).values_list('pk', 'name')
            ),
            [(existing.pk, 'Operator Root')],
        )
        self.assertEqual(
            set(ScriptFile.objects.filter(project=existing).values_list('source_path', flat=True)),
            {'top.py', 'automation/deploy.py'},
        )

    def test_an_overlapping_project_blocks_the_whole_pass(self):
        project = self.existing('automation/deploy', ActivationPolicyChoices.MANUAL)

        self.assert_staging_blocked(project, 'which overlaps automation, the path this migration proposes')

    def test_a_reused_project_on_an_automatic_policy_blocks_the_whole_pass(self):
        project = self.existing('automation', ActivationPolicyChoices.AUTOMATIC_IF_VALID)

        self.assert_staging_blocked(project, 'already holds what project')

    def test_a_staged_upload_turned_automatic_blocks_a_second_pass(self):
        self.stage_all()
        uploaded = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        ScriptProject.objects.filter(pk=uploaded.pk).update(
            activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID
        )

        with mock.patch.object(staging, 'stage', wraps=staging.stage) as stage:
            job = MigrationStagingJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn(f'already holds what project "{uploaded.key}"', messages)
        self.assertEqual(MigrationRun.objects.get().state, MigrationStateChoices.LEGACY)
        stage.assert_not_called()

    def test_the_job_reports_a_refusal_and_still_stages_the_rest(self):
        # The Project appears after the gate passed, as a concurrent edit would, so only stage() can refuse it.
        real = staging.stage

        def stage_with_conflict(proposed, modules, run):
            self.existing('automation/deploy', ActivationPolicyChoices.MANUAL)
            return real(proposed, modules, run)

        with mock.patch.object(staging, 'stage', stage_with_conflict):
            job = MigrationStagingJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn('was not staged', messages)
        self.assertIn('1 refused', messages)
        self.assertTrue(ScriptProject.objects.filter(source_type=ProjectSourceTypeChoices.UPLOAD).exists())

    def test_an_unrelated_project_holding_the_upload_key_blocks_the_whole_pass(self):
        project = self.unrelated_upload_project()

        self.assert_staging_blocked(project, 'but migration staging has no record of creating it for that module')

    def test_an_unrelated_project_holding_the_data_source_key_blocks_the_whole_pass(self):
        project = self.unrelated_data_source_key_holder()

        self.assert_staging_blocked(
            project, 'proposed for automation on Data Source "Automation", but does not hold that directory'
        )

    def test_an_unrelated_project_appearing_after_the_gate_is_refused(self):
        real = staging.stage

        def stage_beside_an_unrelated_project(proposed, modules, run):
            self.unrelated_upload_project()
            return real(proposed, modules, run)

        with mock.patch.object(staging, 'stage', stage_beside_an_unrelated_project):
            job = MigrationStagingJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn('holds this key, but migration staging has no record of creating it', messages)
        self.assertIn('1 refused', messages)
        self.assertFalse(ScriptProjectRevision.objects.filter(project__name='Unrelated').exists())

    def test_a_later_migration_reuses_the_upload_project_an_earlier_one_created(self):
        # Cleanup retains a module whose history no Script can own, and later inventories propose it again.
        self.stage_all()
        uploaded = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        MigrationRun.objects.update(state=MigrationStateChoices.MIGRATED)
        MigrationRun.objects.create(state=MigrationStateChoices.MIGRATED)

        job = MigrationStagingJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        result = next(item for item in job.data['projects'] if item['key'] == uploaded.key)
        self.assertEqual((result['created'], result.get('refused')), (False, None))

    def test_a_project_recreated_under_a_staged_key_blocks_the_whole_pass(self):
        self.stage_all()
        self.project_for(ProjectSourceTypeChoices.UPLOAD).delete()
        project = self.unrelated_upload_project()

        job = MigrationStagingJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn('but migration staging has no record of creating it for that module', messages)
        self.assertFalse(project.revisions.exists())


class StageTestCase(LegacySourceMixin, TestCase):
    """Staging creates Projects and revisions and activates nothing."""

    def test_a_synced_directory_becomes_a_project_holding_its_whole_folder(self):
        self.stage_all()
        project = self.project_for(ProjectSourceTypeChoices.DATA_SOURCE)
        self.assertEqual(project.data_path, 'automation')
        self.assertEqual(project.activation_policy, ActivationPolicyChoices.MANUAL)
        revision = ScriptProjectRevision.objects.get(project=project)
        self.assertEqual(sorted(entry['path'] for entry in revision.manifest), ['deploy.py', 'helpers.py'])
        declared = ScriptFile.objects.get(project=project)
        self.assertEqual(declared.source_path, 'deploy.py')
        self.assertTrue(declared.enabled)

    def test_a_root_level_script_stages_the_whole_source_as_one_project(self):
        self.legacy_synced_module('top.py', LEGACY_SCRIPT)
        self.data_file('README.md', b'Migration notes\n')

        self.stage_all()

        project = self.project_for(ProjectSourceTypeChoices.DATA_SOURCE)
        self.assertEqual((project.data_path, project.name), ('', 'Automation'))
        self.assertTrue(project.key.startswith('data-source-root-'))
        self.assertEqual(
            set(ScriptFile.objects.filter(project=project).values_list('source_path', flat=True)),
            {'top.py', 'automation/deploy.py'},
        )
        revision = ScriptProjectRevision.objects.get(project=project)
        self.assertEqual(
            sorted(entry['path'] for entry in revision.manifest),
            ['README.md', 'automation/deploy.py', 'automation/helpers.py', 'top.py'],
        )

    def test_an_uploaded_module_becomes_its_own_project(self):
        self.stage_all()
        project = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        self.assertEqual(project.data_path, '')
        self.assertEqual(project.activation_policy, ActivationPolicyChoices.MANUAL)
        revision = ScriptProjectRevision.objects.get(project=project)
        self.assertEqual([entry['path'] for entry in revision.manifest], ['provision.py'])
        self.assertEqual(ScriptFile.objects.get(project=project).source_path, 'provision.py')

    def test_running_staging_twice_changes_nothing(self):
        # Deterministic identity plus content addressing, so the second pass creates no rows.
        self.stage_all()
        projects = ScriptProject.objects.count()
        revision_pks = set(ScriptProjectRevision.objects.values_list('pk', flat=True))
        declarations = ScriptFile.objects.count()

        results = self.stage_all()

        self.assertEqual(ScriptProject.objects.count(), projects)
        self.assertEqual(set(ScriptProjectRevision.objects.values_list('pk', flat=True)), revision_pks)
        self.assertEqual(ScriptFile.objects.count(), declarations)
        self.assertTrue(all(result['created'] is False for result in results))

    def test_no_staged_revision_activates(self):
        # A verdict is reached and the project still serves nothing, because the cutover owns that.
        results = self.stage_all()
        self.assertEqual(len(results), 2)
        for result in results:
            with self.subTest(project=result['key']):
                revision = ScriptProjectRevision.objects.get(pk=result['revision_pk'])
                RevisionValidationJob.enqueue_validation(revision, immediate=True)
                revision.refresh_from_db()
                self.assertEqual(revision.status, RevisionStatusChoices.VALID)
                self.assertIsNone(ScriptProject.objects.get(pk=revision.project_id).active_revision_id)

    def test_the_job_stages_every_project_and_records_the_result(self):
        job = MigrationStagingJob.enqueue(immediate=True)
        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        staged = job.data['projects']
        self.assertEqual(len(staged), 2)
        self.assertTrue(all(result['created'] for result in staged))
        self.assertEqual(ScriptProject.objects.count(), 2)

    def test_the_job_reports_that_a_verdict_is_still_to_come(self):
        # The status staging leaves behind is never the verdict, so it must not read like one.
        job = MigrationStagingJob.enqueue(immediate=True)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn('queued for validation', messages)
        self.assertIn('2 awaiting a verdict', messages)
        self.assertNotIn('is materialized', messages)

    def test_the_job_reports_a_revision_that_needs_no_validation(self):
        # A second pass resolves to the revision already holding that content, verdict included.
        for result in self.stage_all():
            revision = ScriptProjectRevision.objects.get(pk=result['revision_pk'])
            RevisionValidationJob.enqueue_validation(revision, immediate=True)

        job = MigrationStagingJob.enqueue(immediate=True)

        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn('is Valid.', messages)
        self.assertIn('0 awaiting a verdict', messages)

    def test_the_job_reports_a_revision_still_validating_as_awaiting_a_verdict(self):
        revisions = {result['key']: result['revision_pk'] for result in self.stage_all()}
        uploaded = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        synced = self.project_for(ProjectSourceTypeChoices.DATA_SOURCE)
        # The expired claim goes to the uploaded Project, since the reconciliation tests cover the Data Source path.
        expired = timezone.now() - timedelta(seconds=2 * VALIDATION_LEASE_SECONDS)
        for project, started in ((uploaded, expired), (synced, timezone.now())):
            ScriptProjectRevision.objects.filter(pk=revisions[project.key]).update(
                status=RevisionStatusChoices.VALIDATING, validation_started=started
            )

        job = MigrationStagingJob.enqueue(immediate=True)
        job.refresh_from_db()

        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn(
            f'Reused project {uploaded.key}, revision {revisions[uploaded.key]} is queued for validation.', messages
        )
        self.assertIn(f'Reused project {synced.key}, revision {revisions[synced.key]} is Validating.', messages)
        self.assertIn('2 awaiting a verdict', messages)
        queued = {result['key']: result['processing_queued'] for result in job.data['projects']}
        self.assertEqual(queued, {uploaded.key: True, synced.key: False})

    def test_the_job_reports_a_valid_revision_queued_for_activation_by_its_status(self):
        self.stage_and_validate()
        uploaded = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        # A refused activate-once promotion leaves the request pending, so staging queues the activation.
        ScriptProject.objects.filter(pk=uploaded.pk).update(source_activation_pending=True)

        job = MigrationStagingJob.enqueue(immediate=True)
        job.refresh_from_db()

        result = next(result for result in job.data['projects'] if result['key'] == uploaded.key)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertTrue(result['processing_queued'])
        self.assertIn(f'Reused project {uploaded.key}, revision {result["revision_pk"]} is Valid.', messages)
        self.assertIn('0 awaiting a verdict', messages)

    def test_the_job_opens_its_run_under_the_lock(self):
        # Watched from inside the lock: no run exists at the moment it is taken.
        held = []
        real = staging_module.migration_lock

        def watched(*args, **kwargs):
            held.append(MigrationRun.objects.count())
            return real(*args, **kwargs)

        with mock.patch.object(staging_module, 'migration_lock', watched):
            MigrationStagingJob.enqueue(immediate=True)

        self.assertEqual(held, [0])
        self.assertEqual(MigrationRun.objects.count(), 1)

    def test_the_job_refuses_to_stage_when_a_finding_blocks(self):
        # A hyphenated name is not a Python identifier, so nothing could ever import it.
        self.legacy_uploaded_module('my-report.py', NATIVE_SCRIPT)

        job = MigrationStagingJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertFalse(ScriptProject.objects.exists())
        self.assertIn('my-report.py', ' '.join(entry['message'] for entry in job.log_entries))

    def test_the_built_in_rows_are_untouched(self):
        fields = ('pk', 'file_root', 'file_path', 'data_path', 'data_source_id')
        before_modules = list(ScriptModule.objects.values(*fields).order_by('pk'))
        before_scripts = list(Script.objects.values('pk', 'module_id', 'name', 'is_executable').order_by('pk'))

        self.stage_all()

        self.assertEqual(list(ScriptModule.objects.values(*fields).order_by('pk')), before_modules)
        self.assertEqual(
            list(Script.objects.values('pk', 'module_id', 'name', 'is_executable').order_by('pk')), before_scripts
        )

    def test_the_job_opens_a_migration_run_and_moves_it_to_staging(self):
        self.assertIsNone(MigrationRun.current())

        MigrationStagingJob.enqueue(immediate=True)

        run = MigrationRun.current()
        self.assertEqual(run.state, MigrationStateChoices.STAGING)
        self.assertTrue(run.netbox_version)

    def test_a_second_pass_reuses_the_open_run(self):
        MigrationStagingJob.enqueue(immediate=True)
        first = MigrationRun.current()

        MigrationStagingJob.enqueue(immediate=True)

        self.assertEqual(MigrationRun.current(), first)
        self.assertEqual(MigrationRun.objects.count(), 1)

    def test_a_blocked_pass_opens_no_run(self):
        # The state says source has been copied into Projects, so a pass that copied none must not
        # claim it.
        self.legacy_uploaded_module('my-report.py', NATIVE_SCRIPT)

        MigrationStagingJob.enqueue(immediate=True)

        self.assertIsNone(MigrationRun.current())

    def test_the_job_refuses_a_run_whose_capture_is_recorded_whatever_the_state(self):
        # What an older build left behind: closed, but the state never moved. Only the frozen map
        # tells the truth, and staging against it would re-stage onto a fenced installation.
        run = MigrationRun.objects.create(state=MigrationStateChoices.STAGING)
        run.record_journal(mapping={})

        job = MigrationStagingJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIn('already captured', ' '.join(entry['message'] for entry in job.log_entries))

    def test_the_job_refuses_to_stage_once_the_cutover_has_begun(self):
        MigrationRun.objects.create(state=MigrationStateChoices.CUTOVER)

        job = MigrationStagingJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertFalse(ScriptProject.objects.exists())
        self.assertIn('cutover', ' '.join(entry['message'] for entry in job.log_entries))

    def test_a_project_whose_record_fails_is_not_kept(self):
        with (
            mock.patch.object(MigrationRun, 'record_mapping', side_effect=RuntimeError('stopped')),
            self.assertRaises(RuntimeError),
        ):
            self.stage_all()

        self.assertFalse(ScriptProject.objects.filter(source_type=ProjectSourceTypeChoices.UPLOAD).exists())

    def test_only_an_uploaded_modules_project_is_recorded(self):
        self.stage_all()

        uploaded = self.project_for(ProjectSourceTypeChoices.UPLOAD)
        self.assertEqual(
            MigrationRun.objects.get().journal['created_upload_projects'], {str(uploaded.storage_key): self.uploaded.pk}
        )

    def test_a_project_whose_content_failed_to_stage_is_reused_by_the_next_pass(self):
        with mock.patch.object(ingestion, 'ingest_upload', side_effect=ValidationError('stopped')):
            refused = next(item for item in self.stage_all() if item.get('refused'))
        uploaded = self.project_for(ProjectSourceTypeChoices.UPLOAD)

        result = next(item for item in self.stage_all() if item['key'] == uploaded.key)

        self.assertEqual(refused['key'], uploaded.key)
        self.assertEqual((result['created'], result.get('refused')), (False, None))
        self.assertEqual(ScriptProjectRevision.objects.get(pk=result['revision_pk']).project_id, uploaded.pk)


class HelperOnlyModuleTestCase(LegacySourceMixin, TestCase):
    """A built-in module that published no Script migrates as a file rather than a script file."""

    def test_a_synced_helper_in_its_own_folder_is_not_declared(self):
        # A sibling folder never collapses into a script-holding one, so this is its own Project.
        helper = self.legacy_synced_module('shared/util.py', HELPER)
        self.assertEqual(list(helper.scripts.all()), [])

        self.stage_all()

        project = ScriptProject.objects.get(data_path='shared')
        self.assertEqual(list(ScriptFile.objects.filter(project=project)), [])

    def test_the_helper_only_revision_reaches_a_valid_verdict(self):
        # An empty script file set is vacuously valid, which is what lets the Project be activated.
        self.legacy_synced_module('shared/util.py', HELPER)

        self.stage_and_validate()

        revision = ScriptProject.objects.get(data_path='shared').revisions.get()
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)
        self.assertEqual([entry['path'] for entry in revision.manifest], ['util.py'])

    def test_an_uploaded_helper_is_not_declared_either(self):
        # An uploaded module is always its own Project, so this needs no folder condition.
        self.legacy_uploaded_module('shared_util.py', HELPER)

        self.stage_and_validate()

        # By name rather than key, because the key carries a digest of the identity tuple.
        project = ScriptProject.objects.get(name='shared_util')
        self.assertEqual(list(ScriptFile.objects.filter(project=project)), [])
        self.assertEqual(project.revisions.get().status, RevisionStatusChoices.VALID)

    def test_no_module_is_read_from_the_backend_twice(self):
        # Whether a module declares is decided from the bytes already in hand, not a second fetch.
        self.legacy_uploaded_module('shared_util.py', HELPER)

        with mock.patch.object(source, 'read_source', wraps=source.read_source) as read:
            self.stage_all()

        paths = [call.args[0].file_path for call in read.call_args_list]
        self.assertEqual(sorted(paths), sorted(set(paths)))

    def test_a_module_whose_class_left_the_file_is_not_declared(self):
        # What NetBox leaves behind when a class holding Job history is removed from its file: a
        # soft-deleted row on a module whose source no longer defines it.
        helper = self.legacy_synced_module('shared/util.py', HELPER)
        Script.objects.create(module=helper, name='Gone', is_executable=False)

        self.stage_all()

        project = ScriptProject.objects.get(data_path='shared')
        self.assertEqual(list(ScriptFile.objects.filter(project=project)), [])

    def test_only_the_publishing_member_of_a_shared_folder_is_declared(self):
        # Both are members of one Project, and only one of them ever published anything.
        self.legacy_synced_module('automation/util.py', HELPER)

        self.stage_all()

        project = ScriptProject.objects.get(data_path='automation')
        declared = sorted(ScriptFile.objects.filter(project=project).values_list('source_path', flat=True))
        self.assertEqual(declared, ['deploy.py'])
