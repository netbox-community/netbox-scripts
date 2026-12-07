import pickle

from django.test import SimpleTestCase

from netbox_scripts.jobs.migration import (
    MigrationActivationJob,
    MigrationCleanupJob,
    MigrationCutoverJob,
    MigrationInventoryJob,
    MigrationReferencesJob,
    MigrationStagingJob,
    MigrationVerificationJob,
)
from netbox_scripts.jobs.projects import ProjectReconciliationJob, ProjectScriptFileRefreshJob, RevisionValidationJob
from netbox_scripts.jobs.scripts import NetBoxScriptJob
from netbox_scripts.jobs.storage import ProjectStorageCleanupJob, ProjectStorageSweepJob


class JobExportsTestCase(SimpleTestCase):
    def test_a_task_queued_by_an_earlier_release_loads_its_runner(self):
        # RQ serializes runner classes using their module paths.
        for runner in (
            MigrationActivationJob,
            MigrationCleanupJob,
            MigrationCutoverJob,
            MigrationInventoryJob,
            MigrationReferencesJob,
            MigrationStagingJob,
            MigrationVerificationJob,
            NetBoxScriptJob,
            ProjectReconciliationJob,
            ProjectScriptFileRefreshJob,
            ProjectStorageCleanupJob,
            ProjectStorageSweepJob,
            RevisionValidationJob,
        ):
            with self.subTest(runner=runner.__name__):
                self.assertIs(pickle.loads(f'cnetbox_scripts.jobs\n{runner.__name__}\n.'.encode()), runner)
