from unittest import mock

from django.test import override_settings
from django.urls import reverse

from core.models import ObjectType
from netbox_scripts.choices import RevisionStatusChoices
from netbox_scripts.models import NetBoxScript, ScriptFile, ScriptProject, ScriptProjectRevision
from netbox_scripts.projects import activation
from netbox_scripts.storage import config, service
from netbox_scripts.storage.exceptions import ActivationError, StorageError
from netbox_scripts.storage.locks import project_lock
from netbox_scripts.tables import ScriptProjectRevisionProblemTable
from netbox_scripts.tests.plugin_testing import ObjectPermissionTestMixin
from netbox_scripts.ui import ScriptProjectRevisionPanel
from netbox_scripts.views import ScriptProjectRevisionView
from users.models import ObjectPermission
from utilities.testing import TestCase, create_test_user

REVISION_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    'netbox_scripts': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
}


def record(class_name='Deploy', position=0):
    """One snapshot record, the shape runtime introspection produces."""
    return {
        'module_path': 'deploy',
        'class_name': class_name,
        'script_file_id': 1,
        'script_file_path': 'deploy.py',
        # Validation refuses a snapshot whose positions are not sequential.
        'position': position,
        'display_name': class_name,
        'description': '',
        'metadata': {},
    }


@override_settings(STORAGES=REVISION_STORAGES)
class RevisionServiceViewTestCase(ObjectPermissionTestMixin, TestCase):
    """The per-row Activate and Deactivate buttons on a project's Revisions tab."""

    def setUp(self):
        self.user = create_test_user()
        self.client.force_login(self.user)
        self.project = ScriptProject.objects.create(name='Serviced', key='serviced')

    counter = 0

    def valid_revision(self, records=None):
        """Stage distinct content, mark it valid, and record what it publishes."""
        type(self).counter += 1
        revision = service.stage_revision(self.project, {'deploy.py': f'V = {self.counter}\n'.encode()}).revision
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            status=RevisionStatusChoices.VALID,
            discovered_scripts=[record()] if records is None else records,
        )
        revision.refresh_from_db()
        return revision

    @staticmethod
    def url(revision, action):
        return reverse(f'plugins:netbox_scripts:scriptprojectrevision_{action}', args=[revision.pk])

    def tab_url(self):
        return f'{self.project.get_absolute_url()}revisions/'

    def test_activating_puts_the_revision_into_service(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        response = self.client.post(self.url(revision, 'activate'))
        self.assertHttpStatus(response, 302)
        revision.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.ACTIVE)
        self.assertEqual(self.project.active_revision_id, revision.pk)
        self.assertTrue(NetBoxScript.objects.get(project=self.project).is_executable)

    def test_a_backend_failure_reports_a_fixed_message_and_logs_its_cause(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/deploy.py')
        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.views', 'ERROR') as logged,
        ):
            response = self.client.post(self.url(revision, 'activate'), follow=True)

            self.assertEqual(str(list(response.context['messages'])[0]), 'The revision could not be activated.')
        self.assertIs(logged.records[0].exc_info[1].__cause__, error)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)

    def test_a_missing_stored_tree_reports_a_fixed_message(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        with (
            mock.patch.object(config.get_storage(), 'open', side_effect=FileNotFoundError),
            self.assertLogs('netbox.plugins.netbox_scripts.views', 'WARNING') as logs,
        ):
            response = self.client.post(self.url(revision, 'activate'), follow=True)

        self.assertEqual(
            str(list(response.context['messages'])[0]),
            'The revision could not be activated. Check the server logs for details.',
        )
        self.assertEqual(
            logs.output,
            [
                (
                    f'WARNING:netbox.plugins.netbox_scripts.views:Revision {revision.pk} of Script Project '
                    f"{revision.project_id} cannot be activated: RevisionCorruptError('The stored revision "
                    f"{revision.short_digest} is missing.')"
                )
            ],
        )

    def test_an_unusable_snapshot_reports_a_fixed_message(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision(records=[record(position=1)])
        with self.assertLogs('netbox.plugins.netbox_scripts.views', 'WARNING') as logs:
            response = self.client.post(self.url(revision, 'activate'), follow=True)

        self.assertEqual(
            str(list(response.context['messages'])[0]),
            'The revision could not be activated. Check the server logs for details.',
        )
        self.assertEqual(
            logs.output,
            [
                (
                    f'WARNING:netbox.plugins.netbox_scripts.views:Revision {revision.pk} of Script Project '
                    f"{revision.project_id} cannot be activated: ActivationError('Revision {revision.pk} cannot be "
                    'activated, its recorded Scripts are unusable: Entry 0 of the discovered scripts records the wrong '
                    "position.')"
                )
            ],
        )

    def test_the_success_message_names_what_the_revision_published(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision(records=[record(), record(class_name='AuditDevices', position=1)])
        response = self.client.post(self.url(revision, 'activate'), follow=True)
        message = str(list(response.context['messages'])[0])

        self.assertIn('publishing 2 Scripts', message)

    def test_the_success_message_is_singular_for_one_script(self):
        self.grant(ScriptProject, 'view', 'activate')
        response = self.client.post(self.url(self.valid_revision(), 'activate'), follow=True)
        message = str(list(response.context['messages'])[0])

        self.assertIn('publishing 1 Script.', message)

    def test_a_revision_publishing_nothing_says_so_rather_than_reporting_zero(self):
        self.grant(ScriptProject, 'view', 'activate')
        response = self.client.post(self.url(self.valid_revision(records=[]), 'activate'), follow=True)
        message = str(list(response.context['messages'])[0])

        self.assertIn('publishes no Scripts', message)
        self.assertNotIn('publishing 0', message)

    def test_a_retirement_is_reported_separately_from_what_is_published(self):
        self.grant(ScriptProject, 'view', 'activate')
        first = self.valid_revision(records=[record(), record(class_name='AuditDevices', position=1)])
        # follow, so the first activation's message is rendered rather than left queued for this one.
        self.client.post(self.url(first, 'activate'), follow=True)
        second = self.valid_revision(records=[record()])
        response = self.client.post(self.url(second, 'activate'), follow=True)
        message = str(list(response.context['messages'])[0])

        self.assertIn('publishing 1 Script.', message)
        self.assertIn('retired 1 Script', message)
        self.assertNotIn('publishing 2', message)

    def test_the_route_refuses_the_revision_already_in_force(self):
        # A stale confirmation page is the realistic way to reach this.
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        self.client.post(self.url(revision, 'activate'))

        self.assertHttpStatus(self.client.get(self.url(revision, 'activate')), 404)
        self.assertHttpStatus(self.client.post(self.url(revision, 'activate')), 404)

    def test_the_route_refuses_a_revision_that_never_validated(self):
        self.grant(ScriptProject, 'view', 'activate')
        materialized = self.valid_revision()
        ScriptProjectRevision.objects.filter(pk=materialized.pk).update(status=RevisionStatusChoices.MATERIALIZED)

        self.assertHttpStatus(self.client.post(self.url(materialized, 'activate')), 404)

    def test_a_revision_activated_while_the_request_waits_for_the_lock_is_refused(self):
        self.grant(ScriptProject, 'view', 'activate')
        activation.activate_revision(self.valid_revision(records=[]))
        candidate = self.valid_revision()

        def overtaken(storage_key, *, using):
            activation.activate_revision(candidate)
            NetBoxScript.objects.filter(project=self.project).update(display_name='Drifted')
            return project_lock(storage_key, using=using)

        with mock.patch('netbox_scripts.views.revisions.project_lock', overtaken):
            response = self.client.post(self.url(candidate, 'activate'))

        self.assertHttpStatus(response, 404)
        self.project.refresh_from_db()
        self.assertEqual(self.project.active_revision_id, candidate.pk)
        self.assertEqual(NetBoxScript.objects.get(project=self.project).display_name, 'Drifted')

    def test_deactivating_retires_the_revision_and_its_scripts(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        self.client.post(self.url(revision, 'activate'))
        response = self.client.post(self.url(revision, 'deactivate'))
        self.assertHttpStatus(response, 302)
        revision.refresh_from_db()
        self.project.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.RETIRED)
        self.assertIsNone(self.project.active_revision_id)
        self.assertTrue(NetBoxScript.objects.get(project=self.project).is_retired)

    def test_reactivating_brings_the_same_rows_back(self):
        # The point of retiring rather than deleting: the primary key and the administrator's
        # enabled both survive a round trip through deactivation.
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        self.client.post(self.url(revision, 'activate'))
        script = NetBoxScript.objects.get(project=self.project)
        NetBoxScript.objects.filter(pk=script.pk).update(enabled=False)

        self.client.post(self.url(revision, 'deactivate'))
        self.client.post(self.url(revision, 'activate'))

        returned = NetBoxScript.objects.get(project=self.project)
        self.assertEqual(returned.pk, script.pk)
        self.assertFalse(returned.is_retired)
        self.assertFalse(returned.enabled)

    def test_deactivating_a_revision_that_is_not_active_is_refused(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        with self.assertLogs('netbox.plugins.netbox_scripts.views', 'WARNING') as logs:
            response = self.client.post(self.url(revision, 'deactivate'), follow=True)
        self.assertEqual(response.redirect_chain, [(self.tab_url(), 302)])
        self.assertEqual(
            str(list(response.context['messages'])[0]),
            'The revision could not be deactivated. Check the server logs for details.',
        )
        self.assertEqual(
            logs.output,
            [
                (
                    f'WARNING:netbox.plugins.netbox_scripts.views:Revision {revision.pk} of Script Project '
                    f"{revision.project_id} cannot be deactivated: ActivationError('Revision {revision.pk} is not the "
                    "active revision of its project.')"
                )
            ],
        )
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)

    def test_a_deactivation_failure_reports_a_fixed_message_and_logs_it(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        error = StorageError('Unable to read "/srv/netbox/private/deploy.py"')
        # Deactivation reads no storage today, so the failure is injected at the service.
        with (
            mock.patch.object(activation, 'deactivate_revision', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.views', 'ERROR') as logged,
        ):
            response = self.client.post(self.url(revision, 'deactivate'), follow=True)

            self.assertEqual(str(list(response.context['messages'])[0]), 'The revision could not be deactivated.')
        self.assertIs(logged.records[0].exc_info[1], error)

    def test_activating_a_second_revision_retires_the_first(self):
        self.grant(ScriptProject, 'view', 'activate')
        first = self.valid_revision()
        self.client.post(self.url(first, 'activate'))
        second = self.valid_revision(records=[record(class_name='Later')])
        body = self.client.get(self.url(second, 'activate')).content.decode()
        self.assertIn(f'Revision {first.short_digest} (ID {first.pk}), which selects 0 Script Files, is retired', body)
        self.client.post(self.url(second, 'activate'))
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, RevisionStatusChoices.RETIRED)
        self.assertEqual(second.status, RevisionStatusChoices.ACTIVE)

    def test_a_get_confirms_without_changing_anything(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        response = self.client.get(self.url(revision, 'activate'))
        self.assertHttpStatus(response, 200)
        body = response.content.decode()
        self.assertIn(f'Make revision {revision.short_digest} (ID {revision.pk}) the active source of Serviced?', body)
        self.assertNotIn('is retired in the same step', body)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)

    def test_the_confirmation_tells_apart_revisions_sharing_a_digest(self):
        self.grant(ScriptProject, 'view', 'activate')
        ScriptFile.objects.create(project=self.project, source_path='a.py')
        deselected = ScriptFile.objects.create(project=self.project, source_path='b.py')
        files = {'a.py': b'A = 1\n', 'b.py': b'B = 1\n', 'helpers.py': b'H = 1\n'}
        both = service.stage_revision(self.project, files).revision
        ScriptFile.objects.filter(pk=deselected.pk).update(enabled=False)
        narrowed = service.refresh_revision_script_files(both).revision
        ScriptProjectRevision.objects.filter(pk__in=(both.pk, narrowed.pk)).update(status=RevisionStatusChoices.VALID)
        self.client.post(self.url(narrowed, 'activate'))
        self.project.refresh_from_db()
        self.assertEqual(self.project.active_revision_id, narrowed.pk)

        body = self.client.get(self.url(both, 'activate')).content.decode()

        self.assertEqual((both.digest, both.file_count), (narrowed.digest, narrowed.file_count))
        self.assertIn(f'Make revision {both.short_digest} (ID {both.pk}) the active source of Serviced?', body)
        self.assertIn('It holds 3 files.', body)
        self.assertIn('It selects 2 Script Files.', body)
        self.assertIn(
            f'Revision {narrowed.short_digest} (ID {narrowed.pk}), which selects 1 Script File, is retired in the '
            'same step.',
            body,
        )
        self.assertIn('Its Scripts are published, and any the new revision no longer publishes are retired.', body)

        self.client.post(self.url(both, 'activate'))
        self.project.refresh_from_db()
        self.assertEqual(self.project.active_revision_id, both.pk)
        body = self.client.get(self.url(narrowed, 'activate')).content.decode()
        self.assertIn('It selects 1 Script File.', body)
        self.assertIn(
            f'Revision {both.short_digest} (ID {both.pk}), which selects 2 Script Files, is retired in the same step.',
            body,
        )

    def test_the_deactivate_confirmation_renders(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        self.client.post(self.url(revision, 'activate'))
        response = self.client.get(self.url(revision, 'deactivate'))
        self.assertHttpStatus(response, 200)
        body = response.content.decode()
        self.assertIn('Deactivate revision', body)
        self.assertIn(revision.short_digest, body)
        # The confirmation warns that retirement is not deletion, which is the whole contract.
        self.assertIn('retired, not deleted', body)

    def test_the_row_buttons_are_links_and_not_nested_forms(self):
        # The children view wraps its table in a form for bulk actions, and a nested form is
        # invalid HTML that browsers discard, so a button inside one submits the OUTER form to
        # the tab URL. That is exactly what happened: POST to the tab, 405. Links cannot.
        self.grant(ScriptProject, 'view', 'activate')
        self.grant(ScriptProjectRevision, 'view')
        revision = self.valid_revision()
        body = self.client.get(self.tab_url()).content.decode()
        target = self.url(revision, 'activate')
        self.assertIn(f'href="{target}"', body)
        self.assertNotIn(f'action="{target}"', body)

    def test_the_tab_url_refuses_a_post(self):
        # The 405 the owner hit. Nothing should ever post here, and this pins that the tab is
        # not a state-changing route if a future template regresses to a nested form.
        self.grant(ScriptProject, 'view', 'activate')
        self.valid_revision()
        self.assertHttpStatus(self.client.post(self.tab_url()), 405)

    def test_the_project_view_permission_alone_is_not_enough(self):
        self.grant(ScriptProject, 'view')
        revision = self.valid_revision()
        self.assertHttpStatus(self.client.post(self.url(revision, 'activate')), 403)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.VALID)

    def test_no_revision_permission_of_its_own_is_needed(self):
        # The operation changes what the project serves, so the project's permission is the
        # gate. Viewing a revision is separate and takes its own permission, as REST does.
        self.grant(ScriptProject, 'view', 'activate')
        revision = self.valid_revision()
        self.assertHttpStatus(self.client.post(self.url(revision, 'activate')), 302)
        revision.refresh_from_db()
        self.assertEqual(revision.status, RevisionStatusChoices.ACTIVE)

    def test_the_tab_offers_activate_for_a_valid_revision_and_nothing_else(self):
        self.grant(ScriptProject, 'view', 'activate')
        self.grant(ScriptProjectRevision, 'view')
        revision = self.valid_revision()
        body = self.client.get(self.tab_url()).content.decode()
        self.assertIn(self.url(revision, 'activate'), body)
        self.assertNotIn(self.url(revision, 'deactivate'), body)

    def test_the_tab_offers_deactivate_for_the_active_revision(self):
        self.grant(ScriptProject, 'view', 'activate')
        self.grant(ScriptProjectRevision, 'view')
        revision = self.valid_revision()
        self.client.post(self.url(revision, 'activate'))
        body = self.client.get(self.tab_url()).content.decode()
        self.assertIn(self.url(revision, 'deactivate'), body)
        self.assertNotIn(self.url(revision, 'activate'), body)

    def test_the_tab_offers_neither_button_without_the_activate_permission(self):
        self.grant(ScriptProject, 'view')
        revision = self.valid_revision()
        body = self.client.get(self.tab_url()).content.decode()
        self.assertNotIn(self.url(revision, 'activate'), body)

    def test_a_materialized_revision_offers_neither_button(self):
        self.grant(ScriptProject, 'view', 'activate')
        revision = service.stage_revision(self.project, {'deploy.py': b'V = 99\n'}).revision
        self.assertFalse(revision.is_activatable)
        body = self.client.get(self.tab_url()).content.decode()
        self.assertNotIn(self.url(revision, 'activate'), body)
        self.assertNotIn(self.url(revision, 'deactivate'), body)


@override_settings(STORAGES=REVISION_STORAGES)
class DeactivateRevisionTestCase(TestCase):
    """The domain operation behind the button."""

    def setUp(self):
        self.project = ScriptProject.objects.create(name='Domain', key='domain')

    def activated(self):
        revision = service.stage_revision(self.project, {'deploy.py': b'V = 1\n'}).revision
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(
            status=RevisionStatusChoices.VALID, discovered_scripts=[record()]
        )
        revision.refresh_from_db()
        activation.activate_revision(revision)
        revision.refresh_from_db()
        return revision

    def test_it_returns_the_retired_revision(self):
        revision = self.activated()
        self.assertEqual(activation.deactivate_revision(revision).status, RevisionStatusChoices.RETIRED)

    def test_it_refuses_a_revision_that_is_not_active(self):
        revision = self.activated()
        activation.deactivate_revision(revision)
        with self.assertRaises(ActivationError):
            activation.deactivate_revision(revision)

    def test_it_leaves_the_revision_activatable_again(self):
        revision = self.activated()
        activation.deactivate_revision(revision)
        revision.refresh_from_db()
        self.assertTrue(revision.is_activatable)
        self.assertFalse(revision.is_active)


class ScriptProjectRevisionProblemPanelTestCase(ObjectPermissionTestMixin, TestCase):
    """The revision detail view reports the problems its record carries, whichever tier wrote them."""

    @classmethod
    def setUpTestData(cls):
        cls.project = ScriptProject.objects.create(name='Problem Project', key='problem-project')
        cls.invalid = ScriptProjectRevision.objects.create(
            project=cls.project,
            digest='a' * 64,
            status=RevisionStatusChoices.INVALID,
            validation_errors=[
                {
                    'source_path': 'broken.py',
                    'code': 'invalid_job_timeout',
                    'message': 'The job timeout of "Broken" is not a number of seconds.',
                    'exception_type': None,
                    'traceback': 'Traceback (most recent call last):\n  ValueError',
                }
            ],
        )
        # No digest, the shape the storage tier persists when a manifest rejects a file.
        cls.rejected = ScriptProjectRevision.objects.create(
            project=cls.project,
            digest=None,
            status=RevisionStatusChoices.INVALID,
            validation_errors=[
                {'path': 'notes.txt', 'code': 'not_a_python_file', 'message': 'Only Python files are accepted.'},
                {'path': None, 'code': 'too_many_files', 'message': 'The project has 900 files.'},
            ],
        )
        cls.clean = ScriptProjectRevision.objects.create(
            project=cls.project,
            digest='b' * 64,
            status=RevisionStatusChoices.VALID,
        )

    def setUp(self):
        self.user = create_test_user()
        self.client.force_login(self.user)

    def body(self, revision):
        url = reverse('plugins:netbox_scripts:scriptprojectrevision', args=[revision.pk])
        response = self.client.get(url)
        self.assertHttpStatus(response, 200)
        return response.content.decode()

    def test_a_validation_record_reports_its_path_code_and_message(self):
        self.grant(ScriptProjectRevision, 'view')
        body = self.body(self.invalid)
        self.assertIn('Recorded problems', body)
        self.assertIn('broken.py', body)
        self.assertIn('invalid_job_timeout', body)
        self.assertIn('is not a number of seconds', body)

    def test_a_storage_record_reports_its_path_under_the_same_column(self):
        self.grant(ScriptProjectRevision, 'view')
        body = self.body(self.rejected)
        self.assertIn('notes.txt', body)
        self.assertIn('not_a_python_file', body)

    def test_a_record_naming_no_file_is_marked_project_wide(self):
        self.grant(ScriptProjectRevision, 'view')
        self.assertIn('The whole project', self.body(self.rejected))

    def test_the_traceback_is_available_but_not_shown_by_default(self):
        self.grant(ScriptProjectRevision, 'view')
        # Behaviour first, then that the column exists at all, so deleting it fails this too.
        self.assertNotIn('most recent call last', self.body(self.invalid))
        self.assertIn('traceback', ScriptProjectRevisionProblemTable.Meta.fields)

    def test_a_revision_with_no_problems_renders_no_panel(self):
        self.grant(ScriptProjectRevision, 'view')
        self.assertNotIn('Recorded problems', self.body(self.clean))

    def test_both_shapes_normalize_to_one_row_shape(self):
        rows = self.rejected.problems
        self.assertEqual([row['path'] for row in rows], ['notes.txt', ''])
        self.assertEqual([row['traceback'] for row in rows], ['', ''])
        self.assertEqual(self.invalid.problems[0]['path'], 'broken.py')


class RevisionValidationErrorPanelTestCase(TestCase):
    """A revision that reached no verdict says why on its own page."""

    @classmethod
    def setUpTestData(cls):
        cls.project = ScriptProject.objects.create(name='Unjudged Project', key='unjudged-project')
        # The state a failed validation leaves: the claim is given back, so the row reads
        # materialized rather than carrying a verdict.
        cls.reverted = ScriptProjectRevision.objects.create(
            project=cls.project,
            digest='e' * 64,
            status=RevisionStatusChoices.MATERIALIZED,
            last_validation_failure='ScriptFileImportError: The script file "deploy.py" failed to import.',
        )

    def setUp(self):
        self.user = create_test_user()
        self.client.force_login(self.user)
        obj_perm = ObjectPermission(name='revision view', actions=['view'])
        obj_perm.save()
        obj_perm.users.add(self.user)
        obj_perm.object_types.add(ObjectType.objects.get_for_model(ScriptProjectRevision))

    def test_the_page_names_why_no_verdict_was_reached(self):
        url = reverse('plugins:netbox_scripts:scriptprojectrevision', args=[self.reverted.pk])
        response = self.client.get(url)

        self.assertHttpStatus(response, 200)
        body = response.content.decode()
        # The reason itself, not just its label: the operator needs the module name.
        self.assertIn('failed to import', body)
        self.assertIn('deploy.py', body)


class RevisionScriptFileCountTestCase(TestCase):
    """A revision's page counts the Script Files it froze, zero included."""

    @classmethod
    def setUpTestData(cls):
        cls.project = ScriptProject.objects.create(name='Script File Project', key='script-file-project')
        cls.declared = ScriptProjectRevision.objects.create(
            project=cls.project,
            digest='a' * 64,
            script_file_digest='b' * 64,
            script_file_snapshot=[
                {'script_file': 1, 'source_path': 'audit.py'},
                {'script_file': 2, 'source_path': 'tools/deploy.py'},
            ],
        )
        # Same source tree, different selection: the pair the Revisions tab cannot otherwise
        # tell apart.
        cls.narrowed = ScriptProjectRevision.objects.create(
            project=cls.project,
            digest='a' * 64,
            script_file_digest='c' * 64,
            script_file_snapshot=[{'script_file': 1, 'source_path': 'audit.py'}],
        )
        cls.empty = ScriptProjectRevision.objects.create(project=cls.project, digest='d' * 64, script_file_snapshot=[])

    def test_the_revision_panel_counts_the_frozen_selection(self):
        attr = ScriptProjectRevisionPanel._attrs['script_file_count']

        counts = [attr.get_value(revision) for revision in (self.declared, self.narrowed, self.empty)]

        self.assertEqual(counts, [2, 1, 0])


class RevisionPageTrailTestCase(TestCase):
    """A revision's pages lead back through its Project, since revisions have no list of their own."""

    def test_the_trail_leads_through_the_project_and_its_revisions_tab(self):
        project = ScriptProject.objects.create(name='Trail Project', key='trail-project')
        revision = ScriptProjectRevision.objects.create(project=project, digest='a' * 64)
        page = ScriptProjectRevisionView.layout

        crumbs = [(crumb, crumb.resolve(revision) if crumb.accessor else revision) for crumb in page.breadcrumbs]
        trail = [(str(crumb.get_label(obj)), str(crumb.get_url(obj))) for crumb, obj in crumbs]

        self.assertFalse(page.root_breadcrumb)
        self.assertEqual(
            trail,
            [
                ('Script Projects', reverse('plugins:netbox_scripts:scriptproject_list')),
                (str(project), project.get_absolute_url()),
                ('Revisions', reverse('plugins:netbox_scripts:scriptproject_revisions', kwargs={'pk': project.pk})),
            ],
        )

    def test_its_routes_sit_beneath_the_projects_menu_item(self):
        projects = reverse('plugins:netbox_scripts:scriptproject_list')
        detail_url = reverse('plugins:netbox_scripts:scriptprojectrevision', kwargs={'pk': 1})
        activate_url = reverse('plugins:netbox_scripts:scriptprojectrevision_activate', kwargs={'pk': 1})
        deactivate_url = reverse('plugins:netbox_scripts:scriptprojectrevision_deactivate', kwargs={'pk': 1})

        self.assertTrue(detail_url.startswith(projects), detail_url)
        self.assertTrue(activate_url.startswith(projects), activate_url)
        self.assertTrue(deactivate_url.startswith(projects), deactivate_url)

    def test_related_objects_link_to_their_pages(self):
        self.assertTrue(ScriptProjectRevisionPanel._attrs['project'].linkify)
