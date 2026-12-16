from unittest import mock

from django.db import DEFAULT_DB_ALIAS
from django.test import TestCase

from core.choices import JobStatusChoices
from core.events import OBJECT_UPDATED
from core.models import ObjectType
from dcim.models import Site
from extras.models import EventRule, Script, ScriptModule, Webhook
from netbox_scripts.choices import MigrationStateChoices, ProjectSourceTypeChoices, RevisionStatusChoices
from netbox_scripts.jobs import MigrationReferencesJob, RevisionValidationJob
from netbox_scripts.migration import cutover, references
from netbox_scripts.models import MigrationRun, NetBoxScript, ScriptProject, ScriptProjectRevision
from netbox_scripts.projects import activation, ingestion
from netbox_scripts.tests.migration.test_staging import LegacySourceMixin
from users.models import Group, ObjectPermission


class ReferenceMigrationMixin(LegacySourceMixin):
    """The built-in content, the references that name it, and a migration already past activation."""

    def setUp(self):
        super().setUp()
        self.migration = MigrationRun.objects.create(state=MigrationStateChoices.STAGING)
        self.script = Script.objects.get(module=self.synced, name='Deploy')
        self.script_type = ObjectType.objects.get_for_model(Script, for_concrete_model=False)
        self.site_type = ObjectType.objects.get_for_model(Site)

    def cross_over(self):
        """Stage, validate, cross the fence and activate, which is the state a repoint starts from."""
        for result in self.stage_all():
            revision = ScriptProjectRevision.objects.get(pk=result['revision_pk'])
            RevisionValidationJob.enqueue_validation(revision, immediate=True)
        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        cutover.activate_staged(self.migration)
        self.migration.refresh_from_db()

    def warnings_added(self, operation, run):
        """Run one migration pass, returning its result and the warnings it added to the run."""
        run.refresh_from_db(fields=('warnings',))
        recorded = set(run.warnings)
        result = operation(run)
        run.refresh_from_db(fields=('warnings',))
        return result, [warning for warning in run.warnings if warning not in recorded]

    def plugin_script(self):
        """Return the Script the built-in Deploy migrated to."""
        return NetBoxScript.objects.get(class_name='Deploy')

    def action_rule(self, name='on device change', script=None):
        """A rule that runs a built-in Custom Script, Deploy unless another is given."""
        rule = EventRule.objects.create(
            name=name,
            event_types=[OBJECT_UPDATED],
            action_type='script',
            action_object_type=self.script_type,
            action_object_id=(script or self.script).pk,
        )
        rule.object_types.add(self.site_type)
        return rule

    def source_rule(self, name='on script change'):
        """A rule that watches the built-in Scripts and fires a webhook, so only its source moves."""
        webhook = Webhook.objects.create(name=f'notify {name}', payload_url='http://localhost/hook')
        rule = EventRule.objects.create(
            name=name,
            event_types=[OBJECT_UPDATED],
            action_type='webhook',
            action_object_type=ObjectType.objects.get_for_model(Webhook),
            action_object_id=webhook.pk,
        )
        rule.object_types.add(self.script_type)
        return rule

    def permission(self, *, actions=('view', 'run'), constraints=None, extra_type=None, types=None):
        permission = ObjectPermission.objects.create(
            name='built-in scripts',
            description='granted before the migration',
            actions=list(actions),
            constraints=constraints,
        )
        permission.object_types.set([item.pk for item in (types or [self.script_type])])
        if extra_type is not None:
            permission.object_types.add(extra_type.pk)
        return permission


class RepointEventRulesTestCase(ReferenceMigrationMixin, TestCase):
    """Moving an Event Rule's action and its event sources onto the plugin."""

    def test_a_rule_that_runs_a_built_in_script_runs_the_netbox_script_instead(self):
        rule = self.action_rule()
        self.cross_over()

        counts, warnings = self.warnings_added(references.repoint_event_rules, self.migration)

        rule.refresh_from_db()
        self.assertEqual(rule.action_type, references.ACTION_SLUG)
        self.assertEqual(rule.action_object_id, self.plugin_script().pk)
        # By key, because ObjectType is multi-table inheritance rather than a proxy, so the
        # ContentType this field returns never compares equal to the ObjectType sharing its key.
        self.assertEqual(rule.action_object_type_id, ObjectType.objects.get_for_model(NetBoxScript).pk)
        self.assertEqual(counts['actions'], 1)
        self.assertEqual(warnings, [])

    def test_the_repointed_action_is_one_the_host_can_dispatch(self):
        # The whole point of the move: a rule nothing serves is a rule that silently never fires.
        rule = self.action_rule()
        self.cross_over()

        references.repoint_event_rules(self.migration)

        rule.refresh_from_db()
        self.assertTrue(rule.action_is_available)

    def test_a_rule_watching_the_built_in_scripts_watches_the_netbox_scripts_instead(self):
        rule = self.source_rule()
        self.cross_over()

        counts = references.repoint_event_rules(self.migration)

        types = set(rule.object_types.values_list('pk', flat=True))
        self.assertIn(ObjectType.objects.get_for_model(NetBoxScript).pk, types)
        self.assertNotIn(self.script_type.pk, types)
        # Its action was never legacy, so it is left exactly as it was.
        self.assertEqual(rule.action_type, 'webhook')
        self.assertEqual(counts['sources'], 1)
        self.assertEqual(counts['actions'], 0)

    def test_a_rule_needing_both_changes_gets_both(self):
        rule = self.action_rule()
        rule.object_types.add(self.script_type.pk)
        self.cross_over()

        counts = references.repoint_event_rules(self.migration)

        rule.refresh_from_db()
        types = set(rule.object_types.values_list('pk', flat=True))
        self.assertEqual(rule.action_type, references.ACTION_SLUG)
        self.assertIn(ObjectType.objects.get_for_model(NetBoxScript).pk, types)
        self.assertNotIn(self.script_type.pk, types)
        # The unrelated type it also watched is untouched.
        self.assertIn(self.site_type.pk, types)
        self.assertEqual(counts, {'actions': 1, 'sources': 1, 'restored': 1, 'unresolved': 0, 'withdrawn': 0})

    def test_a_rule_goes_back_into_service_in_the_state_it_was_captured_in(self):
        enabled = self.action_rule('enabled rule')
        disabled = self.action_rule('disabled rule')
        disabled.enabled = False
        disabled.save(update_fields=('enabled',))
        self.cross_over()
        # The fence withdrew both, so neither is firing when the repoint starts.
        self.assertEqual(EventRule.objects.filter(enabled=True).count(), 0)

        counts = references.repoint_event_rules(self.migration)

        enabled.refresh_from_db()
        disabled.refresh_from_db()
        self.assertTrue(enabled.enabled)
        self.assertFalse(disabled.enabled)
        self.assertEqual(counts['restored'], 1)

    def test_a_rule_whose_script_does_not_resolve_stays_withdrawn(self):
        rule = self.action_rule()
        self.cross_over()
        # What a project that never activated, or a class that stopped publishing, looks like.
        self.plugin_script().delete()

        counts, warnings = self.warnings_added(references.repoint_event_rules, self.migration)

        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertEqual(rule.action_type, 'script')
        self.assertEqual(counts['actions'], 0)
        self.assertTrue(any(rule.name in warning for warning in warnings))

    def test_a_rule_whose_data_source_project_was_recreated_stays_withdrawn(self):
        rule = self.action_rule()
        self.cross_over()
        replacement = self.recreate_project(self.project_for(ProjectSourceTypeChoices.DATA_SOURCE))
        ingestion.declare_script_file(replacement, 'deploy.py', DEFAULT_DB_ALIAS)
        revision = ingestion.ingest_data_source(replacement).revision
        RevisionValidationJob.enqueue_validation(revision, immediate=True)
        activation.activate_revision(ScriptProjectRevision.objects.get(pk=revision.pk))
        self.assertTrue(
            NetBoxScript.objects.filter(project=replacement, module_path='deploy', class_name='Deploy').exists()
        )

        counts, warnings = self.warnings_added(references.repoint_event_rules, self.migration)

        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertEqual(rule.action_type, 'script')
        self.assertEqual(rule.action_object_type_id, self.script_type.pk)
        self.assertEqual(rule.action_object_id, self.script.pk)
        self.assertEqual(counts['unresolved'], 1)
        self.assertTrue(any(rule.name in warning for warning in warnings))

    def test_a_rule_whose_uploaded_project_was_recreated_stays_withdrawn(self):
        module = self.legacy_uploaded_module(
            'rollout.py',
            b"""from extras.scripts import Script


class Rollout(Script):
    def run(self, data, commit):
        return 'rolled out'
""",
        )
        rollout = Script.objects.get(module=module, name='Rollout')
        rule = self.action_rule(script=rollout)
        self.cross_over()
        replacement = self.recreate_project(ScriptProject.objects.get(key__startswith='rollout'))
        revision = ingestion.ingest_upload(
            replacement,
            filename='rollout.py',
            content=b"""from netbox_scripts.scripts import Script


class Rollout(Script):
    def run(self, data, commit):
        return 'replaced'
""",
        ).revision
        RevisionValidationJob.enqueue_validation(revision, immediate=True)
        activation.activate_revision(ScriptProjectRevision.objects.get(pk=revision.pk))
        self.assertTrue(
            NetBoxScript.objects.filter(project=replacement, module_path='rollout', class_name='Rollout').exists()
        )

        counts, warnings = self.warnings_added(references.repoint_event_rules, self.migration)

        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertEqual(rule.action_type, 'script')
        self.assertEqual(rule.action_object_type_id, self.script_type.pk)
        self.assertEqual(rule.action_object_id, rollout.pk)
        self.assertEqual(counts['unresolved'], 1)
        self.assertTrue(any(rule.name in warning for warning in warnings))

    def test_a_rule_resolving_to_a_retired_script_stays_withdrawn(self):
        # The action refuses a retired script at save time, so writing it would raise instead.
        rule = self.action_rule()
        self.cross_over()
        NetBoxScript.objects.filter(pk=self.plugin_script().pk).update(is_retired=True)

        counts, warnings = self.warnings_added(references.repoint_event_rules, self.migration)

        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertEqual(counts['actions'], 0)
        self.assertTrue(any('retired' in warning for warning in warnings))

    def test_a_rule_that_was_already_invalid_is_reported_rather_than_ending_the_pass(self):
        # Its own plugin could have stopped registering an event type long before this migration.
        broken = self.action_rule('broken rule')
        healthy = self.action_rule('healthy rule')
        self.cross_over()
        EventRule.objects.filter(pk=broken.pk).update(conditions={'nonsense': True})

        counts, warnings = self.warnings_added(references.repoint_event_rules, self.migration)

        broken.refresh_from_db()
        healthy.refresh_from_db()
        self.assertEqual(broken.action_type, 'script')
        self.assertFalse(broken.enabled)
        self.assertTrue(any(broken.name in warning for warning in warnings))
        # The healthy sibling still moved, which is the whole point of reporting rather than raising.
        self.assertEqual(healthy.action_type, references.ACTION_SLUG)
        self.assertEqual(counts['actions'], 1)

    def test_a_refusal_survives_a_later_rule_that_fails(self):
        refused = EventRule.objects.create(
            name='alpha on module change',
            event_types=[OBJECT_UPDATED],
            action_type='script',
            action_object_type=ObjectType.objects.get_for_model(ScriptModule, for_concrete_model=False),
            action_object_id=self.script.pk,
        )
        refused.object_types.add(self.site_type)
        self.action_rule('bravo on device change')
        self.cross_over()
        self.assertEqual(
            [entry['name'] for entry in self.migration.journal['event_rules']],
            ['alpha on module change', 'bravo on device change'],
        )

        with (
            mock.patch.object(EventRule, 'save', side_effect=RuntimeError('database unavailable')),
            self.assertRaises(RuntimeError),
        ):
            references.repoint_event_rules(self.migration)

        self.migration.refresh_from_db()
        self.assertTrue(any('alpha on module change' in warning for warning in self.migration.warnings))

    def test_a_second_pass_returns_the_recorded_counts_and_changes_nothing(self):
        rule = self.action_rule()
        self.cross_over()
        first = references.repoint_event_rules(self.migration)
        self.migration.refresh_from_db()
        rule.refresh_from_db()
        rule.enabled = False
        rule.save(update_fields=('enabled',))

        second, warnings = self.warnings_added(references.repoint_event_rules, self.migration)

        self.assertEqual(second, first)
        self.assertEqual(warnings, [])
        rule.refresh_from_db()
        # An operator turning a rule off after the migration must stay turned off.
        self.assertFalse(rule.enabled)


class RepointPermissionsTestCase(ReferenceMigrationMixin, TestCase):
    """Moving a grant on the built-in feature onto the plugin's own object types."""

    def test_a_permission_naming_only_the_built_in_feature_is_swapped_in_place(self):
        group = Group.objects.create(name='operators')
        permission = self.permission(actions=('view', 'run'))
        permission.groups.add(group)
        self.cross_over()

        counts, warnings = self.warnings_added(references.repoint_permissions, self.migration)

        permission.refresh_from_db()
        self.assertEqual(
            set(permission.object_types.values_list('pk', flat=True)),
            {ObjectType.objects.get_for_model(NetBoxScript).pk},
        )
        self.assertEqual(permission.actions, ['view', 'run'])
        self.assertTrue(permission.enabled)
        # Who held it is untouched, because the row itself is what moved.
        self.assertEqual([item.name for item in permission.groups.all()], ['operators'])
        self.assertEqual(counts, {'swapped': 1, 'split': 0, 'constrained': 0, 'unmappable': 0})
        self.assertEqual(warnings, [])

    def test_a_permission_on_the_built_in_modules_moves_onto_the_projects(self):
        module_type = ObjectType.objects.get_for_model(ScriptModule, for_concrete_model=False)
        permission = self.permission(actions=('view', 'add', 'change', 'delete'), types=[module_type])
        self.cross_over()

        references.repoint_permissions(self.migration)

        permission.refresh_from_db()
        self.assertEqual(
            set(permission.object_types.values_list('pk', flat=True)),
            {ObjectType.objects.get_for_model(ScriptProject).pk},
        )
        self.assertEqual(permission.actions, ['view', 'add', 'change', 'delete'])

    def test_a_permission_naming_unrelated_types_keeps_them_and_gains_a_sibling(self):
        group = Group.objects.create(name='operators')
        permission = self.permission(actions=('view', 'run'), extra_type=self.site_type)
        permission.groups.add(group)
        self.cross_over()

        counts = references.repoint_permissions(self.migration)

        permission.refresh_from_db()
        # The original keeps what was never part of this migration, and goes back into service.
        self.assertEqual(set(permission.object_types.values_list('pk', flat=True)), {self.site_type.pk})
        self.assertEqual(permission.actions, ['view', 'run'])
        self.assertTrue(permission.enabled)
        sibling = ObjectPermission.objects.get(name=f'built-in scripts{references._SIBLING_SUFFIX}')
        self.assertEqual(
            set(sibling.object_types.values_list('pk', flat=True)),
            {ObjectType.objects.get_for_model(NetBoxScript).pk},
        )
        self.assertEqual(sibling.actions, ['view', 'run'])
        self.assertTrue(sibling.enabled)
        self.assertEqual([item.name for item in sibling.groups.all()], ['operators'])
        self.assertEqual(counts, {'swapped': 0, 'split': 1, 'constrained': 0, 'unmappable': 0})

    def test_a_group_deleted_during_the_window_is_reported_rather_than_fatal(self):
        # The stale key inserts fine, then the deferred FK fails the pass at commit and every re-run.
        group = Group.objects.create(name='operators')
        permission = self.permission(actions=('view', 'run'), extra_type=self.site_type)
        permission.groups.add(group)
        self.cross_over()
        group.delete()

        counts, warnings = self.warnings_added(references.repoint_permissions, self.migration)

        self.assertEqual(counts['split'], 1)
        sibling = ObjectPermission.objects.get(name=f'built-in scripts{references._SIBLING_SUFFIX}')
        self.assertEqual(list(sibling.groups.all()), [])
        self.assertIn(
            f'Permission "built-in scripts" (ID {permission.pk}) was split, and 1 of the users and groups it was '
            f'granted to no longer exist, so the new "{sibling.name}" (ID {sibling.pk}) does not carry them.',
            warnings,
        )

    def test_a_split_warning_survives_a_later_failure_and_its_resume(self):
        group = Group.objects.create(name='operators')
        split = self.permission(extra_type=self.site_type)
        split.groups.add(group)
        swapped = self.permission()
        ObjectPermission.objects.filter(pk=swapped.pk).update(name='zulu scripts')
        self.cross_over()
        group.delete()
        self.assertEqual([entry['pk'] for entry in self.migration.journal['permissions']], [split.pk, swapped.pk])
        lost = f'Permission "built-in scripts" (ID {split.pk}) was split'

        with (
            mock.patch.object(references, '_swap_permission', side_effect=RuntimeError('database unavailable')),
            self.assertRaises(RuntimeError),
        ):
            references.repoint_permissions(self.migration)

        self.migration.refresh_from_db()
        self.assertTrue(any(warning.startswith(lost) for warning in self.migration.warnings))

        references.repoint_permissions(self.migration)

        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.PERMISSIONS_STEP))
        self.assertEqual(sum(warning.startswith(lost) for warning in self.migration.warnings), 1)

    def test_a_split_warning_rolls_back_with_its_sibling(self):
        group = Group.objects.create(name='operators')
        split = self.permission(extra_type=self.site_type)
        split.groups.add(group)
        self.cross_over()
        group.delete()
        lost = f'Permission "built-in scripts" (ID {split.pk}) was split'
        record = MigrationRun.record_warnings

        def record_then_fail(run, warnings):
            record(run, warnings)
            raise RuntimeError('stopped inside the split')

        with (
            mock.patch.object(MigrationRun, 'record_warnings', record_then_fail),
            self.assertRaises(RuntimeError),
        ):
            references.repoint_permissions(self.migration)

        self.migration.refresh_from_db()
        self.assertFalse(ObjectPermission.objects.filter(name__endswith=references._SIBLING_SUFFIX).exists())
        self.assertNotIn(str(split.pk), self.migration.journal.get('split_permissions', {}))
        self.assertFalse(any(warning.startswith(lost) for warning in self.migration.warnings))

        references.repoint_permissions(self.migration)

        self.migration.refresh_from_db()
        sibling = ObjectPermission.objects.get(name__endswith=references._SIBLING_SUFFIX)
        self.assertEqual(self.migration.journal['split_permissions'], {str(split.pk): sibling.pk})
        expected = (
            f'{lost}, and 1 of the users and groups it was granted to no longer exist, so the new '
            f'"{sibling.name}" (ID {sibling.pk}) does not carry them.'
        )
        self.assertEqual([warning for warning in self.migration.warnings if warning.startswith(lost)], [expected])

    def test_a_constrained_permission_is_reported_and_left_untouched(self):
        # Its filters name fields the plugin models do not have, so neither copying nor dropping
        # them is safe. It stays withdrawn and an operator is told about it by name and ID.
        permission = self.permission(constraints={'name__startswith': 'Deploy'})
        self.cross_over()

        counts, warnings = self.warnings_added(references.repoint_permissions, self.migration)

        permission.refresh_from_db()
        self.assertEqual(set(permission.object_types.values_list('pk', flat=True)), {self.script_type.pk})
        self.assertFalse(permission.enabled)
        self.assertEqual(counts['constrained'], 1)
        self.assertEqual(counts['swapped'], 0)
        self.assertTrue(any(permission.name in warning for warning in warnings))

    def test_two_constrained_permissions_sharing_a_name_are_each_reported(self):
        # The run keeps one copy of a repeated warning, so by name alone the run's page would show one.
        first = self.permission(constraints={'name': 'Deploy'})
        second = self.permission(constraints={'name': 'Report'})
        self.cross_over()

        counts = references.repoint_permissions(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(counts['constrained'], 2)
        for permission in (first, second):
            self.assertIn(
                f'Permission "built-in scripts" (ID {permission.pk}) carries constraints on the built-in Custom '
                'Scripts, so it was left withdrawn and untranslated. Recreate it by hand against the plugin models.',
                self.migration.warnings,
            )

    def test_a_permission_with_nothing_left_to_grant_is_left_withdrawn(self):
        # Swapping it would leave an enabled permission granting nothing, so it is treated the way
        # a constrained one is: withdrawn and named.
        permission = self.permission(actions=('add', 'delete'))
        self.cross_over()

        counts, warnings = self.warnings_added(references.repoint_permissions, self.migration)

        permission.refresh_from_db()
        self.assertEqual(set(permission.object_types.values_list('pk', flat=True)), {self.script_type.pk})
        self.assertFalse(permission.enabled)
        self.assertEqual(permission.actions, ['add', 'delete'])
        self.assertEqual(counts['unmappable'], 1)
        self.assertEqual(counts['swapped'], 0)
        self.assertIn(
            f'Permission "built-in scripts" (ID {permission.pk}) granted only add, delete on the built-in Custom '
            'Scripts, none of which the plugin separates, so it was left withdrawn.',
            warnings,
        )

    def test_two_permissions_sharing_a_name_each_get_their_own_sibling(self):
        # ObjectPermission.name is not unique, so keying the sibling on it would make the second
        # permission adopt the first's and silently drop its own users and groups.
        first = self.permission(extra_type=self.site_type)
        second = self.permission(extra_type=self.site_type)
        group = Group.objects.create(name='second holders')
        second.groups.add(group)
        self.cross_over()

        counts = references.repoint_permissions(self.migration)

        self.assertEqual(counts['split'], 2)
        siblings = ObjectPermission.objects.filter(name__endswith=references._SIBLING_SUFFIX)
        self.assertEqual(siblings.count(), 2)
        # The second permission's own holders reached its own sibling.
        self.assertEqual(sorted(item.name for sibling in siblings for item in sibling.groups.all()), ['second holders'])
        self.migration.refresh_from_db()
        self.assertEqual(sorted(self.migration.journal['split_permissions']), sorted([str(first.pk), str(second.pk)]))

    def test_an_action_the_plugin_does_not_separate_is_reported_rather_than_granted(self):
        permission = self.permission(actions=('view', 'add', 'delete'))
        self.cross_over()

        counts, warnings = self.warnings_added(references.repoint_permissions, self.migration)

        permission.refresh_from_db()
        # A derived row is never created or deleted by hand, so neither action has a counterpart.
        self.assertEqual(permission.actions, ['view'])
        self.assertEqual(counts['swapped'], 1)
        self.assertIn(
            f'Permission "built-in scripts" (ID {permission.pk}) granted add, delete on the built-in Custom Scripts, '
            'which the plugin does not separate, so that grant was not preserved.',
            warnings,
        )

    def test_a_second_pass_returns_the_recorded_counts_and_creates_no_second_sibling(self):
        self.permission(extra_type=self.site_type)
        self.cross_over()
        first = references.repoint_permissions(self.migration)
        self.migration.refresh_from_db()

        second = references.repoint_permissions(self.migration)

        self.assertEqual(second, first)
        self.assertEqual(ObjectPermission.objects.filter(name__endswith=references._SIBLING_SUFFIX).count(), 1)


class ReferencePassOrderingTestCase(ReferenceMigrationMixin, TestCase):
    """The pass refuses until the rows it points at exist."""

    def test_it_refuses_before_the_fence(self):
        with self.assertRaises(cutover.CutoverRefused):
            references.repoint_event_rules(self.migration)

    def test_it_refuses_after_the_fence_but_before_activation(self):
        for result in self.stage_all():
            revision = ScriptProjectRevision.objects.get(pk=result['revision_pk'])
            RevisionValidationJob.enqueue_validation(revision, immediate=True)
        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()

        with self.assertRaises(cutover.CutoverRefused) as caught:
            references.repoint_permissions(self.migration)

        self.assertIn('not been activated', str(caught.exception))

    def test_it_refuses_when_no_migration_is_open(self):
        with self.assertRaises(cutover.CutoverRefused):
            references.repoint_event_rules(None)


class MigrationReferencesJobTestCase(ReferenceMigrationMixin, TestCase):
    """The job both halves are started from."""

    def test_the_job_reports_what_it_moved(self):
        self.action_rule()
        self.permission()
        self.cross_over()

        job = MigrationReferencesJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_COMPLETED)
        messages = ' '.join(entry['message'] for entry in job.log_entries)
        self.assertIn('Event Rule action(s)', messages)
        self.assertIn('Moved 1 permission(s)', messages)
        # One button does all four repoints, so the job speaks for every one of them.
        self.assertIn('Job(s) of history', messages)
        self.assertIn('Recreated 0 schedule(s)', messages)
        self.assertNotIn("See the migration run's page", messages)

    def test_the_job_records_all_four_steps_so_a_re_run_repeats_none(self):
        self.action_rule()
        self.cross_over()

        MigrationReferencesJob.enqueue(immediate=True)

        self.migration.refresh_from_db()
        for step in (
            references.EVENT_RULES_STEP,
            references.PERMISSIONS_STEP,
            references.HISTORY_STEP,
            references.SCHEDULES_STEP,
        ):
            with self.subTest(step=step):
                self.assertTrue(self.migration.step_done(step))

    def test_the_job_logs_every_warning_it_raised(self):
        permission = self.permission(constraints={'name': 'Deploy'})
        self.cross_over()

        job = MigrationReferencesJob.enqueue(immediate=True)

        job.refresh_from_db()
        warnings = [entry['message'] for entry in job.log_entries if entry['level'] == 'warning']
        self.assertTrue(any(permission.name in message for message in warnings))

    def test_the_job_logs_earlier_warnings_when_a_later_pass_errors(self):
        permission = self.permission(constraints={'name': 'Deploy'})
        self.cross_over()

        with mock.patch.object(references, 'repoint_job_history', side_effect=RuntimeError('database unavailable')):
            job = MigrationReferencesJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(job.error, "RuntimeError('database unavailable')")
        warnings = [entry['message'] for entry in job.log_entries if entry['level'] == 'warning']
        self.assertTrue(any(f'(ID {permission.pk}) carries constraints' in warning for warning in warnings))

    def test_a_repeated_job_logs_no_recorded_warning_again(self):
        rule = self.action_rule()
        self.cross_over()
        self.plugin_script().delete()
        pointer = (
            "See the migration run's page for the complete warning history, including warnings recorded by "
            'earlier passes.'
        )

        first = MigrationReferencesJob.enqueue(immediate=True)
        retry = MigrationReferencesJob.enqueue(immediate=True)

        first.refresh_from_db()
        retry.refresh_from_db()
        first_warnings = [entry['message'] for entry in first.log_entries if entry['level'] == 'warning']
        self.assertTrue(any(rule.name in warning for warning in first_warnings))
        self.assertFalse([entry for entry in retry.log_entries if entry['level'] == 'warning'])
        for pass_job in (first, retry):
            self.assertIn(pointer, [entry['message'] for entry in pass_job.log_entries if entry['level'] == 'info'])

    def test_the_job_fails_before_activation(self):
        job = MigrationReferencesJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.status, JobStatusChoices.STATUS_FAILED)
        self.assertIn('cutover has not been entered', ' '.join(e['message'] for e in job.log_entries))


class ActivationGateTestCase(ReferenceMigrationMixin, TestCase):
    """The reference passes refuse while a migrated Project is serving nothing."""

    def cross_without_activating(self):
        """Cross the fence, then leave one Project unable to serve so activation skips it."""
        for result in self.stage_all():
            revision = ScriptProjectRevision.objects.get(pk=result['revision_pk'])
            RevisionValidationJob.enqueue_validation(revision, immediate=True)
        # Invalidated after the fence, because the cutover itself refuses a Project that cannot
        # serve, which is the state this leaves behind rather than the one it starts from.
        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        self.broken = ScriptProject.objects.get(source_type=ProjectSourceTypeChoices.UPLOAD)
        ScriptProjectRevision.objects.filter(project=self.broken).update(status=RevisionStatusChoices.INVALID)
        cutover.activate_staged(self.migration)
        self.migration.refresh_from_db()

    def test_the_passes_that_name_a_script_refuse_and_name_the_project(self):
        self.cross_without_activating()

        for pass_function in (
            references.repoint_event_rules,
            references.repoint_job_history,
            references.recreate_schedules,
        ):
            with self.subTest(pass_function=pass_function.__name__):
                with self.assertRaises(cutover.CutoverRefused) as refusal:
                    pass_function(self.migration)
                self.assertIn(self.broken.key, str(refusal.exception))

    def test_the_permission_pass_proceeds_anyway(self):
        # The one pass that must survive a Project it cannot serve, for the reason
        # _require_serving gives.
        self.permission()
        self.cross_without_activating()

        counts = references.repoint_permissions(self.migration)

        self.assertEqual(counts['swapped'], 1)
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.PERMISSIONS_STEP))

    def test_it_proceeds_once_the_project_is_repaired(self):
        self.cross_without_activating()
        ScriptProjectRevision.objects.filter(project=self.broken).update(status=RevisionStatusChoices.VALID)
        cutover.activate_staged(self.migration)
        self.migration.refresh_from_db()

        counts = references.repoint_event_rules(self.migration)

        self.assertIn('actions', counts)
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.EVENT_RULES_STEP))


class ReferenceLatchTestCase(ReferenceMigrationMixin, TestCase):
    """A pass that left work unresolved must run again rather than return its old counts."""

    def test_a_rule_whose_action_names_a_module_is_left_withdrawn(self):
        # An installation upgraded through the Script model conversion can still hold one of these.
        module_type = ObjectType.objects.get_for_model(ScriptModule, for_concrete_model=False)
        rule = EventRule.objects.create(
            name='on module change',
            event_types=[OBJECT_UPDATED],
            action_type='script',
            action_object_type=module_type,
            action_object_id=self.script.pk,
        )
        rule.object_types.add(self.site_type)
        self.cross_over()

        _counts, warnings = self.warnings_added(references.repoint_event_rules, self.migration)

        rule.refresh_from_db()
        self.assertFalse(rule.enabled)
        self.assertEqual(rule.action_object_type_id, module_type.pk)
        self.assertEqual(rule.action_object_id, self.script.pk)
        self.assertTrue(any('on module change' in str(warning) for warning in warnings))

    def test_a_pass_that_leaves_work_open_still_records_its_warnings(self):
        rule = self.action_rule()
        self.cross_over()
        self.plugin_script().delete()

        references.repoint_event_rules(self.migration)

        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(references.EVENT_RULES_STEP))
        self.assertTrue(any(rule.name in warning for warning in self.migration.warnings))

    def test_an_unmoved_event_rule_leaves_the_step_open_and_moves_on_a_re_run(self):
        rule = self.action_rule()
        self.cross_over()
        # The map was frozen at the fence, so its entry survives and no longer resolves.
        self.plugin_script().delete()

        counts = references.repoint_event_rules(self.migration)

        self.assertEqual(counts['unresolved'], 1)
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(references.EVENT_RULES_STEP))

        # Activation is re-runnable, and its promotion callback recreates the derived rows.
        cutover.activate_staged(self.migration)
        self.migration.refresh_from_db()
        references.repoint_event_rules(self.migration)

        rule.refresh_from_db()
        self.assertEqual(rule.action_type, references.ACTION_SLUG)
        self.assertEqual(rule.action_object_id, self.plugin_script().pk)
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.EVENT_RULES_STEP))

    def test_a_rule_naming_a_departed_class_does_not_hold_the_step_open(self):
        # NetBox soft-deletes a class that left its file but still holds history, and build_map
        # excludes it, so no re-run and no repair can ever resolve it.
        departed = Script.objects.create(module=self.synced, name='Gone')
        rule = self.action_rule(name='on gone')
        EventRule.objects.filter(pk=rule.pk).update(action_object_id=departed.pk)
        Script.objects.filter(pk=departed.pk).update(is_executable=False)
        self.cross_over()

        counts, warnings = self.warnings_added(references.repoint_event_rules, self.migration)

        self.assertEqual(counts['withdrawn'], 1)
        self.assertEqual(counts['unresolved'], 0)
        self.assertTrue(any('left its file' in str(warning) for warning in warnings))
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.EVENT_RULES_STEP))

    def test_the_permission_pass_still_latches(self):
        # Nothing it leaves behind is improved by a re-run, so the asymmetry is deliberate.
        self.permission(constraints={'name': 'x'})
        self.cross_over()

        counts = references.repoint_permissions(self.migration)

        self.assertEqual(counts['constrained'], 1)
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.PERMISSIONS_STEP))
