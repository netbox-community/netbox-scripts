import uuid
from unittest import mock

from django.db import DEFAULT_DB_ALIAS, connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext

from core.models import Job, ObjectChange, ObjectType
from netbox.context_managers import event_tracking
from netbox_scripts.choices import RevisionStatusChoices
from netbox_scripts.models import (
    NetBoxScript,
    ScriptProject,
    ScriptProjectRevision,
)
from netbox_scripts.projects import activation
from netbox_scripts.projects.activation import activate_revision, deactivate_revision, synchronize_scripts
from netbox_scripts.runtime import loader
from netbox_scripts.storage import service, store
from netbox_scripts.storage.exceptions import ActivationError, ProjectVanishedError
from netbox_scripts.tests.storage.test_service import StorageServiceMixin, content
from users.models import User

DIGEST_A = 'a' * 64
DIGEST_B = 'b' * 64
SCRIPT_TABLE = NetBoxScript._meta.db_table


def record(module_path='deploy', class_name='DeployDevices', position=0, **overrides):
    """Build one snapshot record the way runtime introspection would."""
    values = {
        'module_path': module_path,
        'class_name': class_name,
        'script_file_id': 12,
        'script_file_path': 'deploy.py',
        'position': position,
        'display_name': 'Deploy Devices',
        'description': 'Deploy devices at a site.',
        'metadata': {
            'commit_default': True,
            'scheduling_enabled': True,
            'job_timeout': None,
            'notifications_default': 'always',
        },
    }
    values.update(overrides)
    return values


class SynchronizeScriptsTestCase(TestCase):
    def setUp(self):
        self.project = ScriptProject.objects.create(name='Deploy Devices', key='deploy-devices')
        self.revision = ScriptProjectRevision.objects.create(
            project=self.project,
            digest=DIGEST_A,
            status=RevisionStatusChoices.MATERIALIZED,
        )

    def sync(self, records, revision=None, project=None):
        """Synchronize one project against a snapshot, the way the promotion callback does."""
        return synchronize_scripts(
            project=project or self.project,
            revision=revision or self.revision,
            records=records,
            using=DEFAULT_DB_ALIAS,
        )

    def test_a_new_identity_creates_an_enabled_row(self):
        self.sync([record()])
        row = NetBoxScript.objects.get()
        self.assertEqual(row.module_path, 'deploy')
        self.assertEqual(row.class_name, 'DeployDevices')
        self.assertEqual(row.display_name, 'Deploy Devices')
        self.assertEqual(row._position, 0)
        self.assertEqual(row.last_seen_revision, self.revision)
        self.assertTrue(row.enabled)
        self.assertFalse(row.is_retired)

    def test_an_existing_row_refreshes_every_recorded_field(self):
        self.sync([record()])
        later = ScriptProjectRevision.objects.create(
            project=self.project,
            digest=DIGEST_B,
            status=RevisionStatusChoices.MATERIALIZED,
        )
        self.sync(
            [
                record(
                    display_name='Deploy Devices Everywhere',
                    description='Deploy devices at every site.',
                    metadata={'commit_default': False},
                )
            ],
            revision=later,
        )
        row = NetBoxScript.objects.get()
        self.assertEqual(row.display_name, 'Deploy Devices Everywhere')
        self.assertEqual(row.description, 'Deploy devices at every site.')
        self.assertEqual(row.metadata, {'commit_default': False})
        self.assertEqual(row.last_seen_revision, later)

    def test_a_missing_identity_retires_its_row_rather_than_deleting_it(self):
        self.sync([record()])
        self.sync([])
        self.assertEqual(NetBoxScript.objects.count(), 1)
        self.assertTrue(NetBoxScript.objects.get().is_retired)

    def test_a_retired_row_keeps_the_revision_that_last_published_it(self):
        self.sync([record()])
        self.sync([])
        self.assertEqual(NetBoxScript.objects.get().last_seen_revision, self.revision)

    def test_a_retired_row_keeps_its_last_published_position(self):
        self.sync([record(), record(class_name='AuditDevices', position=1)])
        self.sync([record()])
        self.assertEqual(NetBoxScript.objects.get(class_name='AuditDevices')._position, 1)

    def test_a_reappearing_identity_reuses_the_same_row(self):
        self.sync([record()])
        original_pk = NetBoxScript.objects.get().pk
        self.sync([])
        self.sync([record()])
        row = NetBoxScript.objects.get()
        self.assertEqual(row.pk, original_pk)
        self.assertFalse(row.is_retired)

    def test_synchronization_never_touches_enabled(self):
        # enabled is the administrator's field. A disabled script stays disabled through a
        # refresh, a retirement, and a return.
        self.sync([record()])
        NetBoxScript.objects.update(enabled=False)
        self.sync([record(display_name='Renamed')])
        self.assertFalse(NetBoxScript.objects.get().enabled)
        self.sync([])
        self.assertFalse(NetBoxScript.objects.get().enabled)
        self.sync([record()])
        self.assertFalse(NetBoxScript.objects.get().enabled)

    def test_synchronization_never_touches_the_execution_overrides(self):
        # The operator's fields, like enabled. Each survives a refresh, a retirement and a return,
        # which is the whole reason they are columns rather than metadata keys.
        self.sync([record()])
        NetBoxScript.objects.update(
            commit_default_override=False,
            job_timeout_override=45,
            notifications_default_override='never',
        )
        for records in ([record(display_name='Renamed')], [], [record()]):
            self.sync(records)
            row = NetBoxScript.objects.get()
            self.assertIs(row.commit_default_override, False)
            self.assertEqual(row.job_timeout_override, 45)
            self.assertEqual(row.notifications_default_override, 'never')
            # The class values still arrive, so an override is layered over a live record.
            self.assertEqual(row.metadata['notifications_default'], 'always')

    def test_a_moved_class_becomes_a_new_identity_and_retires_the_old_one(self):
        self.sync([record()])
        self.sync([record(module_path='helpers')])
        retired = NetBoxScript.objects.get(module_path='deploy')
        current = NetBoxScript.objects.get(module_path='helpers')
        self.assertTrue(retired.is_retired)
        self.assertFalse(current.is_retired)

    def test_a_renamed_class_becomes_a_new_identity_and_retires_the_old_one(self):
        self.sync([record()])
        self.sync([record(class_name='DeployEverything')])
        self.assertTrue(NetBoxScript.objects.get(class_name='DeployDevices').is_retired)
        self.assertFalse(NetBoxScript.objects.get(class_name='DeployEverything').is_retired)

    def test_a_description_longer_than_the_inherited_field_round_trips(self):
        # The model overrides the abstract base CharField with a TextField, so nothing
        # truncates an unbounded Meta.description.
        description = 'd' * 500
        self.sync([record(description=description)])
        self.assertEqual(NetBoxScript.objects.get().description, description)

    def test_another_project_is_left_alone(self):
        other = ScriptProject.objects.create(name='Audit', key='audit')
        other_revision = ScriptProjectRevision.objects.create(
            project=other,
            digest=DIGEST_B,
            status=RevisionStatusChoices.MATERIALIZED,
        )
        self.sync([record()])
        self.sync([record()], revision=other_revision, project=other)
        self.sync([], revision=other_revision, project=other)
        self.assertFalse(NetBoxScript.objects.get(project=self.project).is_retired)
        self.assertTrue(NetBoxScript.objects.get(project=other).is_retired)

    def test_an_unchanged_snapshot_issues_no_write(self):
        # Load bearing rather than an optimization. This runs again on every activation, so an
        # unconditional save would log a change and queue an event per script per activation.
        self.sync([record()])
        with CaptureQueriesContext(connection) as captured:
            written = self.sync([record()])
        writes = [
            query['sql']
            for query in captured.captured_queries
            if f'INSERT INTO "{SCRIPT_TABLE}"' in query['sql'] or f'UPDATE "{SCRIPT_TABLE}"' in query['sql']
        ]
        self.assertEqual(writes, [])
        # The reported count is what the operator is told, so it has to agree with the queries.
        self.assertEqual(written.written, 0)

    def test_a_partial_change_writes_only_the_fields_that_differ(self):
        self.sync([record()])
        with CaptureQueriesContext(connection) as captured:
            written = self.sync([record(display_name='Renamed')])
        (update,) = [q['sql'] for q in captured.captured_queries if f'UPDATE "{SCRIPT_TABLE}"' in q['sql']]
        self.assertIn('display_name', update)
        self.assertNotIn('description', update)
        self.assertEqual(written.written, 1)

    def test_the_count_covers_creates_updates_and_retirements(self):
        self.assertEqual(self.sync([record(), record(class_name='AuditDevices', position=1)]).written, 2)
        # One row renamed, one dropped from the snapshot and therefore retired.
        self.assertEqual(self.sync([record(display_name='Renamed')]).written, 2)
        self.assertEqual(self.sync([record(display_name='Renamed')]).written, 0)

    def test_published_and_retired_are_counted_apart_from_the_writes(self):
        # Reporting one number as the other is what told an operator a retired row was published.
        self.sync([record(), record(class_name='AuditDevices', position=1)])
        result = self.sync([record()])

        # written is 1, not 2: the surviving row keeps the same revision here, so nothing about
        # it differs and it is not saved. Across two revisions it would be.
        self.assertEqual((result.published, result.retired, result.written), (1, 1, 1))

    def test_job_history_survives_a_retirement_and_a_return(self):
        # Retirement preserves the primary key, and JobsMixin resolves history by object id
        # with no database constraint behind it.
        self.sync([record()])
        row = NetBoxScript.objects.get()
        Job.objects.create(
            name='deploy-devices',
            job_id=uuid.uuid4(),
            # for_concrete_model=False matches the GenericRelation JobsMixin declares.
            object_type=ObjectType.objects.get_for_model(row, for_concrete_model=False),
            object_id=row.pk,
        )
        self.sync([])
        self.sync([record()])
        self.assertEqual(NetBoxScript.objects.get().jobs.count(), 1)

    def test_the_scripts_are_locked_in_primary_key_order_before_any_write(self):
        self.sync([record(), record(class_name='AuditDevices', position=1)])
        with CaptureQueriesContext(connection) as captured:
            self.sync([record(class_name='AuditDevices', display_name='Audit Devices')])
        first = next(q['sql'] for q in captured.captured_queries if f'"{SCRIPT_TABLE}"' in q['sql'])
        self.assertTrue(first.endswith(f'ORDER BY "{SCRIPT_TABLE}"."id" ASC FOR UPDATE'), first)


class ActivationMixin(StorageServiceMixin):
    """A project with real stored content, plus a way to give a revision recorded scripts."""

    def published(self, revision, records):
        """Record a discovery snapshot the only way anything reaches that field."""
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(discovered_scripts=records)
        revision.refresh_from_db()
        return revision

    def valid_with(self, records, marker=1):
        """Stage distinct content, promote it to VALID, and record one snapshot on it."""
        return self.published(self.validated(content(marker)), records)


class ActivateRevisionTestCase(ActivationMixin, TestCase):
    def overtaken_by(self, change):
        """Patch verification to run change once on this connection, between a promotion's unlocked and locked reads."""
        real = store.verify_revision_tree
        pending = [change]

        def verify(*args, **kwargs):
            if pending:
                pending.pop()()
            return real(*args, **kwargs)

        return mock.patch.object(store, 'verify_revision_tree', side_effect=verify)

    def test_activation_publishes_a_row_for_every_recorded_script(self):
        revision = self.valid_with([record(), record(class_name='AuditDevices', position=1)])
        activate_revision(revision)
        self.project.refresh_from_db()
        self.assertEqual(self.project.active_revision_id, revision.pk)
        self.assertEqual(
            sorted(NetBoxScript.objects.values_list('class_name', flat=True)),
            ['AuditDevices', 'DeployDevices'],
        )

    def test_a_later_revision_retires_what_it_stops_publishing(self):
        activate_revision(self.valid_with([record(), record(class_name='AuditDevices', position=1)], marker=1))
        activate_revision(self.valid_with([record(class_name='AuditDevices')], marker=2))
        self.assertTrue(NetBoxScript.objects.get(class_name='DeployDevices').is_retired)
        self.assertFalse(NetBoxScript.objects.get(class_name='AuditDevices').is_retired)

    def test_retired_scripts_follow_the_current_revision(self):
        activate_revision(self.valid_with([record(class_name='Alpha')], marker=1))
        current = self.valid_with([record(class_name='Zulu'), record(class_name='Bravo', position=1)], marker=2)

        activate_revision(current)

        self.assertEqual(list(NetBoxScript.objects.values_list('class_name', flat=True)), ['Zulu', 'Bravo', 'Alpha'])

    def test_reactivating_an_earlier_revision_restores_its_order(self):
        first = self.valid_with([record(class_name='Zulu'), record(class_name='Alpha', position=1)], marker=1)
        activate_revision(first)
        second = self.valid_with([record(class_name='Alpha'), record(class_name='Zulu', position=1)], marker=2)

        activate_revision(second)
        self.assertEqual(list(NetBoxScript.objects.values_list('class_name', '_position')), [('Alpha', 0), ('Zulu', 1)])

        activate_revision(first)
        self.assertEqual(list(NetBoxScript.objects.values_list('class_name', '_position')), [('Zulu', 0), ('Alpha', 1)])

    def test_reactivating_the_active_revision_repairs_a_lost_row(self):
        # The callback runs before the already-active early return, so activation is the repair.
        revision = self.valid_with([record()])
        activate_revision(revision)
        NetBoxScript.objects.all().delete()
        activate_revision(revision)
        self.assertEqual(NetBoxScript.objects.get().class_name, 'DeployDevices')

    def test_a_repair_overtaken_by_another_activation_changes_nothing(self):
        first = self.valid_with([record()], marker=1)
        activate_revision(first)
        second = self.valid_with([record(class_name='Later')], marker=2)

        with (
            self.overtaken_by(lambda: activate_revision(second)),
            self.assertRaises(ActivationError) as captured,
        ):
            activate_revision(first, repair=True)

        self.assertIn('is not the active revision', str(captured.exception))
        self.assertEqual(ScriptProject.objects.get(pk=self.project.pk).active_revision_id, second.pk)
        self.assertFalse(NetBoxScript.objects.get(class_name='Later').is_retired)
        self.assertTrue(NetBoxScript.objects.get(class_name='DeployDevices').is_retired)

    def test_a_repair_overtaken_by_a_deactivation_changes_nothing(self):
        revision = self.valid_with([record()])
        activate_revision(revision)

        with (
            self.overtaken_by(lambda: deactivate_revision(revision)),
            self.assertRaises(ActivationError),
        ):
            activate_revision(revision, repair=True)

        self.assertIsNone(ScriptProject.objects.get(pk=self.project.pk).active_revision_id)
        self.assertTrue(NetBoxScript.objects.get().is_retired)

    def test_activation_imports_nothing(self):
        # Re-importing could disagree with the verdict the revision already carries.
        revision = self.valid_with([record()])
        with mock.patch.object(loader, 'import_script_file', side_effect=AssertionError('imported')):
            activate_revision(revision)
        self.project.refresh_from_db()
        self.assertEqual(self.project.active_revision_id, revision.pk)

    def test_a_damaged_snapshot_is_refused_before_the_project_lock(self):
        # Failing fast means a damaged snapshot never pays for a full tree verification.
        revision = self.valid_with([record(position=7)])
        with (
            mock.patch.object(store, 'verify_revision_tree') as verify,
            self.assertRaises(ActivationError) as captured,
        ):
            activate_revision(revision)
        self.assertIn('unusable', str(captured.exception))
        verify.assert_not_called()
        self.project.refresh_from_db()
        self.assertIsNone(self.project.active_revision_id)

    def test_a_snapshot_with_a_malformed_timeout_is_refused_before_the_project_lock(self):
        revision = self.valid_with([record(metadata={'job_timeout': 'not-a-duration'})])
        with (
            mock.patch.object(store, 'verify_revision_tree') as verify,
            self.assertRaises(ActivationError) as captured,
        ):
            activate_revision(revision)
        self.assertIn('job timeout', str(captured.exception))
        verify.assert_not_called()

    def test_a_snapshot_damaged_only_on_the_locked_row_is_refused(self):
        # The pre-lock check passed, so only the check inside the callback can catch this.
        revision = self.valid_with([record()])
        real_verify = store.verify_revision_tree

        def verify_then_damage(*args, **kwargs):
            result = real_verify(*args, **kwargs)
            ScriptProjectRevision.objects.filter(pk=revision.pk).update(discovered_scripts=[record(position=7)])
            return result

        with (
            mock.patch.object(store, 'verify_revision_tree', side_effect=verify_then_damage),
            self.assertRaises(ActivationError),
        ):
            activate_revision(revision)
        self.project.refresh_from_db()
        self.assertIsNone(self.project.active_revision_id)
        self.assertFalse(NetBoxScript.objects.exists())

    def test_a_snapshot_swapped_after_its_return_trip_check_is_refused(self):
        # Covers the widened post-lock comparison. The swap is well formed, so only comparing
        # the locked row against the verified snapshot can catch it.
        revision = self.valid_with([record()])
        real_verify = store.verify_revision_tree

        def verify_then_swap(*args, **kwargs):
            result = real_verify(*args, **kwargs)
            ScriptProjectRevision.objects.filter(pk=revision.pk).update(
                discovered_scripts=[record(class_name='Swapped')]
            )
            return result

        with (
            mock.patch.object(store, 'verify_revision_tree', side_effect=verify_then_swap),
            self.assertRaises(ActivationError) as captured,
        ):
            activate_revision(revision)
        self.assertIn('changed while', str(captured.exception))
        self.project.refresh_from_db()
        self.assertIsNone(self.project.active_revision_id)
        self.assertFalse(NetBoxScript.objects.exists())

    def test_activation_logs_each_update_with_its_prior_state(self):
        first = self.valid_with([record(), record(class_name='AuditDevices', position=1)], marker=1)
        activate_revision(first)
        published = NetBoxScript.objects.get(class_name='DeployDevices')
        retired = NetBoxScript.objects.get(class_name='AuditDevices')
        second = self.valid_with([record()], marker=2)
        request = RequestFactory().post('/')
        request.id = uuid.uuid4()
        request.user = User.objects.create_user(username='activator')

        with self.assertNoLogs('netbox.models.features', 'WARNING'), event_tracking(request):
            activate_revision(second)

        self.assertEqual(
            {
                row: list(
                    ObjectChange.objects.filter(
                        changed_object_type=ObjectType.objects.get_for_model(obj), changed_object_id=obj.pk
                    ).values_list(f'prechange_data__{field}', f'postchange_data__{field}')
                )
                for row, obj, field in (
                    ('previous', first, 'status'),
                    ('activated', second, 'status'),
                    ('project', self.project, 'active_revision'),
                    ('published', published, 'last_seen_revision'),
                    ('retired', retired, 'is_retired'),
                )
            },
            {
                'previous': [(RevisionStatusChoices.ACTIVE, RevisionStatusChoices.RETIRED)],
                'activated': [(RevisionStatusChoices.VALID, RevisionStatusChoices.ACTIVE)],
                'project': [(first.pk, second.pk)],
                'published': [(first.pk, second.pk)],
                'retired': [(False, True)],
            },
        )


class DeactivateRevisionTestCase(ActivationMixin, TestCase):
    def test_a_project_deleted_before_the_lock_reports_the_vanished_project(self):
        # Deactivation shares the promote seam and does no content verification, so its window
        # between the caller's read and the row lock is the whole request.
        revision = self.valid_with([record()])
        activate_revision(revision)

        def delete_then_resolve(instance):
            ScriptProject.objects.filter(pk=revision.project_id).delete()
            return DEFAULT_DB_ALIAS

        with (
            mock.patch.object(activation, 'require_default_database', side_effect=delete_then_resolve),
            self.assertRaises(ProjectVanishedError),
        ):
            deactivate_revision(revision)

    def test_deactivation_logs_each_update_with_its_prior_state(self):
        revision = self.valid_with([record()])
        activate_revision(revision)
        script = NetBoxScript.objects.get()
        request = RequestFactory().post('/')
        request.id = uuid.uuid4()
        request.user = User.objects.create_user(username='deactivator')

        with self.assertNoLogs('netbox.models.features', 'WARNING'), event_tracking(request):
            deactivate_revision(revision)

        self.assertEqual(
            {
                row: list(
                    ObjectChange.objects.filter(
                        changed_object_type=ObjectType.objects.get_for_model(obj), changed_object_id=obj.pk
                    ).values_list(f'prechange_data__{field}', f'postchange_data__{field}')
                )
                for row, obj, field in (
                    ('revision', revision, 'status'),
                    ('project', self.project, 'active_revision'),
                    ('script', script, 'is_retired'),
                )
            },
            {
                'revision': [(RevisionStatusChoices.ACTIVE, RevisionStatusChoices.RETIRED)],
                'project': [(revision.pk, None)],
                'script': [(False, True)],
            },
        )


class PromotionCallbackTestCase(ActivationMixin, TestCase):
    def test_the_callback_is_required(self):
        # A default would leave the bypass one call away from the invariant.
        with self.assertRaises(TypeError):
            service.promote_revision(self.validated())

    def test_the_callback_runs_inside_a_transaction_the_primitive_opened(self):
        # Asserting in_atomic_block would prove nothing: TestCase already wraps every test body
        # in one. The savepoint stack getting deeper is what shows the primitive opened its own.
        revision = self.validated()
        outer = len(connection.savepoint_ids)
        seen = []
        service.promote_revision(revision, on_promote=lambda **kwargs: seen.append(len(connection.savepoint_ids)))
        self.assertEqual(len(seen), 1)
        self.assertGreater(seen[0], outer)

    def test_the_callback_runs_on_the_already_active_path(self):
        revision = self.validated()
        calls = []
        service.promote_revision(revision, on_promote=lambda **kwargs: calls.append(kwargs))
        service.promote_revision(revision, on_promote=lambda **kwargs: calls.append(kwargs))
        self.assertEqual(len(calls), 2)

    def test_the_callback_receives_the_locked_rows_and_the_alias(self):
        revision = self.validated()
        seen = {}
        service.promote_revision(revision, on_promote=lambda **kwargs: seen.update(kwargs))
        self.assertEqual(seen['project'].pk, self.project.pk)
        self.assertEqual(seen['revision'].pk, revision.pk)
        self.assertEqual(seen['using'], DEFAULT_DB_ALIAS)

    def test_a_failing_callback_rolls_the_whole_promotion_back(self):
        first = self.valid_with([record()], marker=1)
        activate_revision(first)
        second = self.valid_with([record(class_name='Later')], marker=2)
        with (
            mock.patch.object(activation, 'synchronize_scripts', side_effect=RuntimeError('boom')),
            self.assertRaises(RuntimeError),
        ):
            activate_revision(second)
        self.project.refresh_from_db()
        second.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual(self.project.active_revision_id, first.pk)
        self.assertEqual(first.status, RevisionStatusChoices.ACTIVE)
        self.assertEqual(second.status, RevisionStatusChoices.VALID)
        self.assertFalse(NetBoxScript.objects.filter(class_name='Later').exists())
