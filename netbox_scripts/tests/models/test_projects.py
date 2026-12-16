import uuid
from contextlib import contextmanager
from datetime import timedelta
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connections, transaction
from django.db.models.deletion import Collector
from django.db.utils import ConnectionDoesNotExist
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import DataSource
from netbox_scripts import constants
from netbox_scripts.choices import ActivationPolicyChoices, ProjectSourceTypeChoices, RevisionStatusChoices
from netbox_scripts.models import ScriptProject, ScriptProjectRevision
from netbox_scripts.models import projects as project_models
from netbox_scripts.projects.permissions import AUTHORIZED_SOURCE_MOVES
from netbox_scripts.storage import locks
from netbox_scripts.storage.manifest import compute_digest
from netbox_scripts.storage.script_files import EMPTY_SNAPSHOT_DIGEST
from netbox_scripts.tests.plugin_testing import created_in_another_session
from utilities.exceptions import AbortRequest

DIGEST_A = 'a' * 64
DIGEST_B = 'b' * 64
MANIFEST_A = [{'path': 'hello.py', 'size': 3, 'sha256': 'c' * 64}]


class ScriptProjectTestCase(TestCase):
    @staticmethod
    def unvalidated_project(data_source, data_path):
        """Create a Data Source Project through bulk_create(), which skips clean() and save()."""
        key = f'unvalidated-{uuid.uuid4().hex[:8]}'
        return ScriptProject.objects.bulk_create(
            [
                ScriptProject(
                    name=key,
                    key=key,
                    source_type=ProjectSourceTypeChoices.DATA_SOURCE,
                    data_source=data_source,
                    data_path=data_path,
                )
            ]
        )[0]

    def test_create_scriptproject(self):
        instance = ScriptProject.objects.create(
            name='Sample Project 1',
            key='sample-project-1',
            description='Created by the test suite.',
        )
        self.assertIsNotNone(instance.pk)
        self.assertEqual(instance.name, 'Sample Project 1')
        self.assertEqual(instance.source_type, ProjectSourceTypeChoices.UPLOAD)
        self.assertTrue(instance.enabled)

    def test_str(self):
        instance = ScriptProject(name='Sample Project 2', key='sample-project-2')
        self.assertEqual(str(instance), 'Sample Project 2')

    def test_absolute_url(self):
        instance = ScriptProject.objects.create(name='Sample Project 3', key='sample-project-3')
        url = instance.get_absolute_url()
        self.assertEqual(
            url,
            reverse('plugins:netbox_scripts:scriptproject', args=[instance.pk]),
        )

    def test_storage_key_autoassigned(self):
        instance1 = ScriptProject.objects.create(name='Sample Project 4', key='sample-project-4')
        instance2 = ScriptProject.objects.create(name='Sample Project 5', key='sample-project-5')
        self.assertIsNotNone(instance1.storage_key)
        self.assertIsNotNone(instance2.storage_key)
        self.assertNotEqual(instance1.storage_key, instance2.storage_key)

    def test_upload_project_rejects_data_source(self):
        data_source = DataSource.objects.create(
            name='Data Source 1',
            type='local',
            source_url='file:///tmp/data-source-1/',
        )
        instance = ScriptProject(
            name='Sample Project 6',
            key='sample-project-6',
            source_type=ProjectSourceTypeChoices.UPLOAD,
            data_source=data_source,
        )
        with self.assertRaises(ValidationError) as cm:
            instance.full_clean()
        self.assertIn('data_source', cm.exception.message_dict)

    def test_upload_project_rejects_data_path(self):
        # The edit form no longer offers data_path on uploads, so guard clean() here.
        instance = ScriptProject(
            name='Sample Project 16',
            key='sample-project-16',
            source_type=ProjectSourceTypeChoices.UPLOAD,
            data_path='automation/netbox',
        )
        with self.assertRaises(ValidationError) as cm:
            instance.full_clean()
        self.assertIn('data_path', cm.exception.message_dict)

    def test_data_source_project_requires_data_source(self):
        instance = ScriptProject(
            name='Sample Project 7',
            key='sample-project-7',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
        )
        with self.assertRaises(ValidationError) as cm:
            instance.full_clean()
        self.assertIn('data_source', cm.exception.message_dict)

    def test_data_path_normalization(self):
        data_source = DataSource.objects.create(
            name='Data Source 2',
            type='local',
            source_url='file:///tmp/data-source-2/',
        )
        for raw, expected in (
            ('automation/netbox', 'automation/netbox'),
            ('automation/netbox/', 'automation/netbox'),
            ('./automation//netbox', 'automation/netbox'),
            (' automation/netbox ', 'automation/netbox'),
        ):
            with self.subTest(raw=raw):
                instance = ScriptProject(
                    name='Sample Project 8',
                    key='sample-project-8',
                    source_type=ProjectSourceTypeChoices.DATA_SOURCE,
                    data_source=data_source,
                    data_path=raw,
                )
                instance.full_clean()
                self.assertEqual(instance.data_path, expected)

    def test_data_path_rejects_unsafe_values(self):
        data_source = DataSource.objects.create(
            name='Data Source 3',
            type='local',
            source_url='file:///tmp/data-source-3/',
        )
        for bad in ('/absolute/path', '../up', 'a/../b', 'a\\b', 'a\x00b'):
            with self.subTest(bad=bad):
                instance = ScriptProject(
                    name='Sample Project 9',
                    key='sample-project-9',
                    source_type=ProjectSourceTypeChoices.DATA_SOURCE,
                    data_source=data_source,
                    data_path=bad,
                )
                with self.assertRaises(ValidationError) as cm:
                    instance.full_clean()
                self.assertIn('data_path', cm.exception.message_dict)

    def test_data_source_project_accepts_the_data_source_root(self):
        data_source = DataSource.objects.create(
            name='Data Source 4',
            type='local',
            source_url='file:///tmp/data-source-4/',
        )
        instance = ScriptProject(
            name='Sample Project 10',
            key='sample-project-10',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='',
        )
        instance.full_clean()
        instance.save()
        instance.refresh_from_db()
        self.assertEqual(instance.data_path, '')

    def test_a_second_root_project_on_one_data_source_is_refused(self):
        data_source = DataSource.objects.create(
            name='Second Root Source', type='local', source_url='file:///tmp/second-root/'
        )
        ScriptProject.objects.create(
            name='First Root',
            key='first-root',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='',
        )
        second = ScriptProject(
            name='Second Root',
            key='second-root',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='',
        )
        with self.assertRaises(ValidationError) as cm:
            second.full_clean()
        self.assertIn('First Root', str(cm.exception.message_dict['data_path']))
        with self.assertRaisesMessage(IntegrityError, 'unique_data_source_path'), transaction.atomic():
            ScriptProject.objects.bulk_create([second])

    def test_key_and_source_type_immutable(self):
        instance = ScriptProject.objects.create(name='Sample Project 11', key='sample-project-11')
        instance.key = 'sample-project-11-renamed'
        with self.assertRaises(ValidationError) as cm:
            instance.full_clean()
        self.assertIn('key', cm.exception.message_dict)

        instance.refresh_from_db()
        instance.source_type = ProjectSourceTypeChoices.DATA_SOURCE
        with self.assertRaises(ValidationError) as cm:
            instance.full_clean()
        self.assertIn('source_type', cm.exception.message_dict)

    def test_storage_key_immutable_on_save(self):
        instance = ScriptProject.objects.create(name='Sample Project 12', key='sample-project-12')
        instance.storage_key = uuid.uuid4()
        with self.assertRaises(ValidationError):
            instance.save()

    def test_storage_key_immutability_accepts_an_equal_string_form(self):
        # The persisted row reads back as a uuid.UUID while a caller may assign the equal
        # string form. Equality is decided on the field's python type, not on repr.
        instance = ScriptProject.objects.create(name='Sample Project 17', key='sample-project-17')
        instance.storage_key = str(instance.storage_key)
        instance.save()
        instance.refresh_from_db()
        self.assertEqual(instance.key, 'sample-project-17')

    def test_key_immutable_on_save(self):
        instance = ScriptProject.objects.create(name='Sample Project 14', key='sample-project-14')
        instance.key = 'sample-project-14-renamed'
        with self.assertRaises(ValidationError) as cm:
            instance.save()
        self.assertIn('key', cm.exception.message_dict)

    def test_source_type_immutable_on_save(self):
        instance = ScriptProject.objects.create(name='Sample Project 15', key='sample-project-15')
        instance.source_type = ProjectSourceTypeChoices.DATA_SOURCE
        with self.assertRaises(ValidationError) as cm:
            instance.save()
        self.assertIn('source_type', cm.exception.message_dict)

    def test_immutability_guard_reads_the_alias_the_save_writes_to(self):
        # Comparing the new value against a row fetched from a different connection compares
        # it against a different database, so the guard follows the save rather than the
        # router. The alias below does not exist, so the guard's own query is what fails.
        instance = ScriptProject.objects.create(name='Sample Project 16', key='sample-project-16')
        table = ScriptProject._meta.db_table
        with (
            CaptureQueriesContext(connections[DEFAULT_DB_ALIAS]) as captured,
            self.assertRaises(ConnectionDoesNotExist),
        ):
            instance.save(using='schema_example')
        self.assertEqual([entry for entry in captured.captured_queries if table in entry['sql']], [])

    def test_db_constraint_blocks_orm_bypass(self):
        instance = ScriptProject.objects.create(name='Sample Project 13', key='sample-project-13')
        with self.assertRaises(IntegrityError), transaction.atomic():
            ScriptProject.objects.filter(pk=instance.pk).update(data_path='sneaky/path')

    def test_data_path_rejects_exact_duplicate_on_same_data_source(self):
        data_source = DataSource.objects.create(
            name='Duplicate Path Source', type='local', source_url='file:///tmp/duplicate-path/'
        )
        ScriptProject.objects.create(
            name='Automation Netbox',
            key='automation-netbox',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation/netbox',
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            ScriptProject.objects.bulk_create(
                [
                    ScriptProject(
                        name='Automation Netbox Again',
                        key='automation-netbox-again',
                        source_type=ProjectSourceTypeChoices.DATA_SOURCE,
                        data_source=data_source,
                        data_path='automation/netbox',
                    )
                ]
            )

    def test_data_path_rejects_ancestor_overlap_on_same_data_source(self):
        data_source = DataSource.objects.create(
            name='Ancestor Overlap Source', type='local', source_url='file:///tmp/ancestor-overlap/'
        )
        ScriptProject.objects.create(
            name='Automation Tree',
            key='automation-tree',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation',
        )
        child = ScriptProject(
            name='Automation Subtree',
            key='automation-subtree',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation/netbox',
        )
        with self.assertRaises(ValidationError) as cm:
            child.full_clean()
        self.assertIn('data_path', cm.exception.message_dict)

    def test_data_path_rejects_descendant_overlap_on_same_data_source(self):
        data_source = DataSource.objects.create(
            name='Descendant Overlap Source', type='local', source_url='file:///tmp/descendant-overlap/'
        )
        ScriptProject.objects.create(
            name='Deep Path',
            key='deep-path',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation/netbox',
        )
        ancestor = ScriptProject(
            name='Enclosing Path',
            key='enclosing-path',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation',
        )
        with self.assertRaises(ValidationError) as cm:
            ancestor.full_clean()
        self.assertIn('data_path', cm.exception.message_dict)

    def test_data_path_allows_sibling_paths_on_same_data_source(self):
        data_source = DataSource.objects.create(
            name='Sibling Path Source', type='local', source_url='file:///tmp/sibling-paths/'
        )
        ScriptProject.objects.create(
            name='Netbox Scripts',
            key='netbox-scripts',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation/netbox',
        )
        sibling = ScriptProject(
            name='Netbox Scripts Old',
            key='netbox-scripts-old',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation/netbox-old',
        )
        sibling.full_clean()
        sibling.save()

    def test_data_path_allows_identical_path_on_different_data_source(self):
        data_source_one = DataSource.objects.create(
            name='First Shared Path Source', type='local', source_url='file:///tmp/shared-path-one/'
        )
        data_source_two = DataSource.objects.create(
            name='Second Shared Path Source', type='local', source_url='file:///tmp/shared-path-two/'
        )
        ScriptProject.objects.create(
            name='Same Path First Source',
            key='same-path-first-source',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source_one,
            data_path='automation/netbox',
        )
        other = ScriptProject(
            name='Same Path Second Source',
            key='same-path-second-source',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source_two,
            data_path='automation/netbox',
        )
        other.full_clean()
        other.save()

    def test_a_root_project_overlaps_a_subdirectory_project(self):
        data_source = DataSource.objects.create(
            name='Root Overlap Source', type='local', source_url='file:///tmp/root-overlap/'
        )
        ScriptProject.objects.create(
            name='Scripts Directory',
            key='scripts-directory',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='scripts',
        )
        root = ScriptProject(
            name='Source Root',
            key='source-root',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='',
        )
        with self.assertRaises(ValidationError) as cm:
            root.full_clean()
        self.assertIn('data_path', cm.exception.message_dict)
        # Named, so this cannot pass on some other data_path error.
        self.assertIn('Scripts Directory', str(cm.exception.message_dict['data_path']))

    def test_a_subdirectory_project_overlaps_an_existing_root_project(self):
        data_source = DataSource.objects.create(
            name='Root First Source', type='local', source_url='file:///tmp/root-first/'
        )
        ScriptProject.objects.create(
            name='Whole Repository',
            key='whole-repository',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='',
        )
        child = ScriptProject(
            name='Scripts Subdirectory',
            key='scripts-subdirectory',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='scripts',
        )
        with self.assertRaises(ValidationError) as cm:
            child.full_clean()
        self.assertIn('data_path', cm.exception.message_dict)
        self.assertIn('Whole Repository', str(cm.exception.message_dict['data_path']))
        self.assertIn('(the data source root)', str(cm.exception.message_dict['data_path']))

    def test_a_root_project_allows_a_root_project_on_another_data_source(self):
        data_source_one = DataSource.objects.create(
            name='First Root Source', type='local', source_url='file:///tmp/root-source-one/'
        )
        data_source_two = DataSource.objects.create(
            name='Second Root Source', type='local', source_url='file:///tmp/root-source-two/'
        )
        ScriptProject.objects.create(
            name='Root On First Source',
            key='root-on-first-source',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source_one,
            data_path='',
        )
        other = ScriptProject(
            name='Root On Second Source',
            key='root-on-second-source',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source_two,
            data_path='',
        )
        other.full_clean()
        other.save()

    def test_the_database_constraint_permits_a_root_data_source_project(self):
        """objects.create() skips clean(), so this reaches enforce_source_ownership directly."""
        data_source = DataSource.objects.create(
            name='Constraint Check Source', type='local', source_url='file:///tmp/constraint-check/'
        )
        project = ScriptProject.objects.create(
            name='Unvalidated Root',
            key='unvalidated-root',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='',
        )
        self.assertIsNotNone(project.pk)

    def test_the_database_refuses_a_root_beside_a_directory(self):
        rooted = DataSource.objects.create(name='Root Insert Source', type='local', source_url='file:///tmp/ri/')
        divided = DataSource.objects.create(name='Directory Insert Source', type='local', source_url='file:///tmp/di/')
        self.unvalidated_project(rooted, '')
        self.unvalidated_project(divided, 'scripts')
        for case, data_source, data_path in (('root first', rooted, 'scripts'), ('root second', divided, '')):
            with (
                self.subTest(case=case),
                self.assertRaisesMessage(IntegrityError, 'exclude_root_beside_directory'),
                transaction.atomic(),
            ):
                self.unvalidated_project(data_source, data_path)

    def test_the_database_refuses_a_root_or_directory_moved_beside_the_other(self):
        rooted = DataSource.objects.create(name='Root Move Source', type='local', source_url='file:///tmp/rm/')
        divided = DataSource.objects.create(name='Directory Move Source', type='local', source_url='file:///tmp/dm/')
        root = self.unvalidated_project(rooted, '')
        directory = self.unvalidated_project(divided, 'scripts')
        self.unvalidated_project(divided, 'tools')
        for case, project, change in (
            ('path', directory, {'data_path': ''}),
            ('directory moved', directory, {'data_source': rooted}),
            ('root moved', root, {'data_source': divided}),
        ):
            with (
                self.subTest(case=case),
                self.assertRaisesMessage(IntegrityError, 'exclude_root_beside_directory'),
                transaction.atomic(),
            ):
                ScriptProject.objects.filter(pk=project.pk).update(**change)

    def test_upload_projects_unaffected_by_data_path_overlap_check(self):
        first = ScriptProject.objects.create(name='Overlap Exempt Upload A', key='overlap-exempt-upload-a')
        second = ScriptProject.objects.create(name='Overlap Exempt Upload B', key='overlap-exempt-upload-b')
        first.full_clean()
        second.full_clean()

    def test_active_revision_must_belong_to_project(self):
        owner = ScriptProject.objects.create(name='AR Owner', key='ar-owner')
        other = ScriptProject.objects.create(name='AR Other', key='ar-other')
        revision = ScriptProjectRevision.objects.create(project=owner, digest='e' * 64)
        other.active_revision = revision
        with self.assertRaises(ValidationError) as cm:
            other.full_clean()
        self.assertIn('active_revision', cm.exception.message_dict)

    def test_active_revision_accepts_an_active_revision(self):
        project = ScriptProject.objects.create(name='AR Own', key='ar-own')
        project.active_revision = ScriptProjectRevision.objects.create(
            project=project, digest='f' * 64, status=RevisionStatusChoices.ACTIVE
        )
        project.full_clean()
        project.save(update_fields=('active_revision',))
        project.refresh_from_db()
        self.assertIsNotNone(project.active_revision_id)

    def test_active_revision_rejects_a_revision_that_is_not_active(self):
        # The pointer means "this is being served", so a revision that was merely stored or
        # that validation rejected cannot occupy it.
        project = ScriptProject.objects.create(name='AR Status', key='ar-status')
        for digest, status in (
            ('a' * 64, RevisionStatusChoices.STAGING),
            ('b' * 64, RevisionStatusChoices.MATERIALIZED),
            ('c' * 64, RevisionStatusChoices.VALID),
            ('d' * 64, RevisionStatusChoices.INVALID),
        ):
            with self.subTest(status=status):
                project.active_revision = ScriptProjectRevision.objects.create(
                    project=project, digest=digest, status=status
                )
                with self.assertRaises(ValidationError) as cm:
                    project.full_clean()
                self.assertIn('active_revision', cm.exception.message_dict)

    def test_save_refuses_a_revision_that_is_not_active(self):
        # clean() is the form and REST path. This is the backstop for an ORM write, so it
        # names the same field and reason rather than raising something generic.
        project = ScriptProject.objects.create(name='AR Save', key='ar-save')
        project.active_revision = ScriptProjectRevision.objects.create(
            project=project, digest='9' * 64, status=RevisionStatusChoices.STAGING
        )
        with self.assertRaises(ValidationError) as cm:
            project.save(update_fields=('active_revision',))
        self.assertIn('active revision', str(cm.exception.message_dict['active_revision']))

    def test_a_full_save_leaves_the_active_revision_to_activation(self):
        project = ScriptProject.objects.create(name='AR Full', key='ar-full')
        project.active_revision = ScriptProjectRevision.objects.create(
            project=project, digest='3' * 64, status=RevisionStatusChoices.ACTIVE
        )

        project.save()

        project.refresh_from_db()
        self.assertIsNone(project.active_revision_id)

    def test_save_refuses_a_revision_belonging_to_another_project(self):
        owner = ScriptProject.objects.create(name='AR Own2', key='ar-own2')
        other = ScriptProject.objects.create(name='AR Other2', key='ar-other2')
        other.active_revision = ScriptProjectRevision.objects.create(
            project=owner, digest='8' * 64, status=RevisionStatusChoices.ACTIVE
        )
        with self.assertRaises(ValidationError) as cm:
            other.save(update_fields=('active_revision',))
        self.assertIn('belong to this project', str(cm.exception.message_dict['active_revision']))

    def test_save_refuses_a_bad_pointer_named_by_its_column_in_update_fields(self):
        # Django accepts a foreign key's attname there, so a gate testing only the field name
        # would let an ORM writer past the very check it exists for.
        project = ScriptProject.objects.create(name='AR Attname', key='ar-attname')
        project.active_revision = ScriptProjectRevision.objects.create(
            project=project, digest='7' * 64, status=RevisionStatusChoices.STAGING
        )
        with self.assertRaises(ValidationError) as cm:
            project.save(update_fields=('active_revision_id',))
        self.assertIn('active revision', str(cm.exception.message_dict['active_revision']))

    def test_a_one_shot_update_fields_iterable_still_writes(self):
        project = ScriptProject.objects.create(name='AR Iter', key='ar-iter')
        revision = ScriptProjectRevision.objects.create(
            project=project, digest='4' * 64, status=RevisionStatusChoices.ACTIVE
        )
        project.active_revision = revision

        # A generator is consumed by the first membership test, leaving Django an empty field set.
        project.save(update_fields=(name for name in ('active_revision',)))

        project.refresh_from_db()
        self.assertEqual(project.active_revision_id, revision.pk)

    def test_active_revision_for_reverse_accessor(self):
        project = ScriptProject.objects.create(name='AR Reverse', key='ar-reverse')
        revision = ScriptProjectRevision.objects.create(
            project=project, digest='1' * 64, status=RevisionStatusChoices.ACTIVE
        )
        self.assertFalse(revision.active_revision_for.exists())
        project.active_revision = revision
        project.save(update_fields=('active_revision',))
        self.assertEqual(list(revision.active_revision_for.all()), [project])

    def test_delete_project_with_active_revision_succeeds(self):
        project = ScriptProject.objects.create(name='AR Delete', key='ar-delete')
        # The deletion signal validates a captured manifest against its digest, so a
        # deletable fixture must carry a pair that actually matches.
        digest = compute_digest([])
        revision = ScriptProjectRevision.objects.create(
            project=project, digest=digest, status=RevisionStatusChoices.ACTIVE
        )
        project.active_revision = revision
        project.save(update_fields=('active_revision',))
        project.delete()
        self.assertFalse(ScriptProject.objects.filter(key='ar-delete').exists())
        self.assertFalse(ScriptProjectRevision.objects.filter(digest=digest).exists())

    def test_deleting_the_active_revision_clears_the_pointer(self):
        # SET_NULL rather than PROTECT. A project that loses its active revision serves nothing
        # until another is activated, which is the same state it starts life in.
        project = ScriptProject.objects.create(name='AR Clear', key='ar-clear')
        revision = ScriptProjectRevision.objects.create(
            project=project, digest=compute_digest([]), status=RevisionStatusChoices.ACTIVE
        )
        project.active_revision = revision
        project.save(update_fields=('active_revision',))
        revision.delete()
        project.refresh_from_db()
        self.assertIsNone(project.active_revision_id)

    def test_a_queryset_delete_removes_a_project_with_an_active_revision(self):
        # The regression test for the pointer that protected its own project. PROTECT fired
        # here even though the protecting row was the project being deleted.
        project = ScriptProject.objects.create(name='AR Bulk', key='ar-bulk')
        revision = ScriptProjectRevision.objects.create(
            project=project, digest=compute_digest([]), status=RevisionStatusChoices.ACTIVE
        )
        project.active_revision = revision
        project.save(update_fields=('active_revision',))
        ScriptProject.objects.filter(pk=project.pk).delete()
        self.assertFalse(ScriptProject.objects.filter(key='ar-bulk').exists())
        self.assertFalse(ScriptProjectRevision.objects.filter(pk=revision.pk).exists())

    def test_collecting_dependents_of_an_active_project_does_not_raise(self):
        # What the delete confirmation page does before any deletion happens. It ran the
        # collector, PROTECT fired, and the page refused with the project named as its own
        # dependent object.
        project = ScriptProject.objects.create(name='AR Collect', key='ar-collect')
        revision = ScriptProjectRevision.objects.create(
            project=project, digest=compute_digest([]), status=RevisionStatusChoices.ACTIVE
        )
        project.active_revision = revision
        project.save(update_fields=('active_revision',))
        collector = Collector(using=DEFAULT_DB_ALIAS)
        collector.collect([project])
        collected = {model for model, _instances in collector.instances_with_model()}
        self.assertIn(ScriptProjectRevision, collected)

    def test_a_save_with_no_gate_behind_it_moves_a_source_field_freely(self):
        # Deliberate, and the reason no fixture in this suite had to change. A write with no
        # request behind it was authorized against nothing, so there is nothing to conflict with.
        project = ScriptProject.objects.create(name='Ungated', key='ungated')
        ScriptProject.objects.filter(pk=project.pk).update(activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID)

        project.activation_policy = ActivationPolicyChoices.MANUAL
        project.save()

        project.refresh_from_db()
        self.assertEqual(project.activation_policy, ActivationPolicyChoices.MANUAL)

    def test_an_authorized_save_refuses_a_field_that_moved_under_it(self):
        project = ScriptProject.objects.create(name='Gated', key='gated')
        # What a gate leaves behind when the request submitted nothing gated at all.
        setattr(project, AUTHORIZED_SOURCE_MOVES, frozenset())
        ScriptProject.objects.filter(pk=project.pk).update(activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID)

        with self.assertRaises(AbortRequest):
            project.save()

    def test_an_authorized_save_writes_the_move_it_was_authorized_for(self):
        project = ScriptProject.objects.create(name='Gated Move', key='gated-move')
        setattr(project, AUTHORIZED_SOURCE_MOVES, frozenset({'activation_policy'}))

        project.activation_policy = ActivationPolicyChoices.AUTOMATIC_IF_VALID
        project.save()

        project.refresh_from_db()
        self.assertEqual(project.activation_policy, ActivationPolicyChoices.AUTOMATIC_IF_VALID)

    def test_a_field_outside_update_fields_is_not_read_as_a_move(self):
        # The activation service saves the pointer alone while an operator edits the same row.
        # Nothing gated is being written, so nothing gated can be clobbered.
        project = ScriptProject.objects.create(name='Pointer Only', key='pointer-only')
        revision = ScriptProjectRevision.objects.create(
            project=project, digest=compute_digest([]), status=RevisionStatusChoices.ACTIVE
        )
        setattr(project, AUTHORIZED_SOURCE_MOVES, frozenset())
        ScriptProject.objects.filter(pk=project.pk).update(activation_policy=ActivationPolicyChoices.AUTOMATIC_IF_VALID)

        project.active_revision = revision
        project.save(update_fields=('active_revision',))

        project.refresh_from_db()
        self.assertEqual(project.active_revision_id, revision.pk)

    def test_a_path_moved_into_another_project_is_refused_at_save(self):
        data_source = DataSource.objects.create(
            name='Moved Path Source', type='local', source_url='file:///tmp/moved-path/'
        )
        ScriptProject.objects.create(
            name='Automation Tree',
            key='automation-tree',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation',
        )
        tools = ScriptProject.objects.create(
            name='Tools',
            key='tools',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='tools',
        )

        tools.data_path = 'automation/netbox'
        with self.assertRaisesMessage(AbortRequest, 'project "Automation Tree" (automation)'):
            tools.save()

        tools.refresh_from_db()
        self.assertEqual(tools.data_path, 'tools')

    def test_a_source_moved_under_another_project_is_refused_at_save(self):
        target = DataSource.objects.create(name='Target Source', type='local', source_url='file:///tmp/target/')
        origin = DataSource.objects.create(name='Origin Source', type='local', source_url='file:///tmp/origin/')
        ScriptProject.objects.create(
            name='Automation Tree',
            key='automation-tree',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=target,
            data_path='automation',
        )
        moved = ScriptProject.objects.create(
            name='Netbox Scripts',
            key='netbox-scripts',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=origin,
            data_path='automation/netbox',
        )

        moved.data_source = target
        with self.assertRaisesMessage(AbortRequest, 'project "Automation Tree" (automation)'):
            moved.save()

        moved.refresh_from_db()
        self.assertEqual(moved.data_source_id, origin.pk)

    def test_a_path_outside_update_fields_is_not_claimed(self):
        data_source = DataSource.objects.create(
            name='Unclaimed Path Source', type='local', source_url='file:///tmp/unclaimed-path/'
        )
        ScriptProject.objects.create(
            name='Automation Tree',
            key='automation-tree',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation',
        )
        tools = ScriptProject.objects.create(
            name='Tools',
            key='tools',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='tools',
        )

        tools.data_path = 'automation/netbox'
        tools.description = 'Edited beside a path it does not write.'
        with mock.patch.object(
            project_models, 'project_allocation_lock', wraps=project_models.project_allocation_lock
        ) as lock:
            tools.save(update_fields=('description',))

        lock.assert_not_called()
        tools.refresh_from_db()
        self.assertEqual(tools.description, 'Edited beside a path it does not write.')
        self.assertEqual(tools.data_path, 'tools')

    def test_a_partial_path_save_is_checked_against_the_source_the_row_keeps(self):
        target = DataSource.objects.create(name='Target Source', type='local', source_url='file:///tmp/target/')
        origin = DataSource.objects.create(name='Origin Source', type='local', source_url='file:///tmp/origin/')
        ScriptProject.objects.create(
            name='Automation Tree',
            key='automation-tree',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=target,
            data_path='automation',
        )
        stale = ScriptProject.objects.create(
            name='Netbox Scripts',
            key='netbox-scripts',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=origin,
            data_path='tools',
        )
        # Another writer moves the row after this instance was read.
        ScriptProject.objects.filter(pk=stale.pk).update(data_source=target)

        stale.data_path = 'automation/netbox'
        with self.assertRaisesMessage(AbortRequest, 'project "Automation Tree" (automation)'):
            stale.save(update_fields=('data_path',))

        self.assertEqual(ScriptProject.objects.get(pk=stale.pk).data_path, 'tools')

    def test_a_partial_path_save_is_checked_when_the_instance_has_no_source(self):
        data_source = DataSource.objects.create(name='Kept Source', type='local', source_url='file:///tmp/kept/')
        ScriptProject.objects.create(
            name='Automation Tree',
            key='automation-tree',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation',
        )
        stale = ScriptProject.objects.create(
            name='Tools',
            key='tools',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='tools',
        )

        stale.data_source = None
        stale.data_path = 'automation/netbox'
        with self.assertRaisesMessage(AbortRequest, 'project "Automation Tree" (automation)'):
            stale.save(update_fields=('data_path',))

        self.assertEqual(ScriptProject.objects.get(pk=stale.pk).data_path, 'tools')

    def test_a_save_that_moves_no_path_takes_no_allocation_lock(self):
        data_source = DataSource.objects.create(name='Still Source', type='local', source_url='file:///tmp/still/')
        project = ScriptProject.objects.create(
            name='Netbox Scripts',
            key='netbox-scripts',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation/netbox',
        )

        project.description = 'Edited without moving.'
        with mock.patch.object(
            project_models, 'project_allocation_lock', wraps=project_models.project_allocation_lock
        ) as lock:
            project.save()

        lock.assert_not_called()

    def test_a_deleted_project_saved_again_claims_its_path(self):
        data_source = DataSource.objects.create(
            name='Deleted Path Source', type='local', source_url='file:///tmp/deleted-path/'
        )
        stale = ScriptProject.objects.create(
            name='Netbox Scripts',
            key='netbox-scripts',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation/netbox',
        )
        # Deleted while an edit of it waited, so the edit's full save inserts the row again.
        ScriptProject.objects.filter(pk=stale.pk).delete()
        ScriptProject.objects.create(
            name='Automation Tree',
            key='automation-tree',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation',
        )

        with self.assertRaisesMessage(AbortRequest, 'project "Automation Tree" (automation)'):
            stale.save()

        self.assertFalse(ScriptProject.objects.filter(pk=stale.pk).exists())


class ScriptProjectRevisionTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = ScriptProject.objects.create(name='Revision Project', key='revision-project')

    def make_revision(self, **overrides):
        values = {
            'project': self.project,
            'digest': DIGEST_A,
            'status': RevisionStatusChoices.VALID,
            'manifest': MANIFEST_A,
            'file_count': 1,
            'total_size': 3,
        }
        values.update(overrides)
        return ScriptProjectRevision.objects.create(**values)

    def test_create_revision(self):
        instance = self.make_revision()
        self.assertIsNotNone(instance.pk)
        self.assertEqual(instance.project, self.project)
        self.assertEqual(instance.digest, DIGEST_A)
        self.assertEqual(instance.manifest, MANIFEST_A)
        self.assertEqual(instance.validation_errors, [])
        self.assertIsNone(instance.activated)
        self.assertIsNotNone(instance.created)

    def test_default_status_is_staging(self):
        instance = ScriptProjectRevision.objects.create(project=self.project, digest=DIGEST_A)
        self.assertEqual(instance.status, RevisionStatusChoices.STAGING)

    def test_revisions_are_reachable_from_the_project(self):
        instance = self.make_revision()
        self.assertEqual(list(self.project.revisions.all()), [instance])

    def test_str(self):
        instance = self.make_revision()
        self.assertEqual(str(instance), f'{self.project} @ {DIGEST_A[:12]}')

    def test_str_tolerates_null_digest(self):
        instance = self.make_revision(digest=None, status=RevisionStatusChoices.INVALID)
        self.assertEqual(str(instance), f'{self.project} @ invalid')

    def test_digest_field_validates_hex_format(self):
        instance = ScriptProjectRevision(project=self.project, digest='NOT-A-DIGEST')
        with self.assertRaises(ValidationError) as cm:
            instance.full_clean()
        self.assertIn('digest', cm.exception.message_dict)

    def test_digest_field_rejects_uppercase_hex(self):
        instance = ScriptProjectRevision(project=self.project, digest='A' * 64)
        with self.assertRaises(ValidationError) as cm:
            instance.full_clean()
        self.assertIn('digest', cm.exception.message_dict)

    def test_unique_project_digest_constraint(self):
        self.make_revision()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_revision()

    def test_same_digest_allowed_on_a_different_project(self):
        other = ScriptProject.objects.create(name='Other Project', key='other-project')
        self.make_revision()
        instance = ScriptProjectRevision.objects.create(project=other, digest=DIGEST_A)
        self.assertIsNotNone(instance.pk)

    def test_multiple_invalid_revisions_allowed_with_null_digest(self):
        first = self.make_revision(digest=None, status=RevisionStatusChoices.INVALID)
        second = self.make_revision(digest=None, status=RevisionStatusChoices.INVALID)
        self.assertNotEqual(first.pk, second.pk)
        self.assertEqual(ScriptProjectRevision.objects.filter(digest__isnull=True).count(), 2)

    def test_script_file_fields_default_to_the_empty_snapshot(self):
        instance = self.make_revision()
        self.assertEqual(instance.script_file_snapshot, [])
        self.assertEqual(instance.script_file_digest, EMPTY_SNAPSHOT_DIGEST)

    def test_one_digest_is_allowed_under_two_script_file_configurations(self):
        # The same source tree under a changed configuration is a new, separately
        # validatable identity that reuses the stored content.
        first = self.make_revision()
        second = self.make_revision(script_file_digest='b' * 64)
        self.assertNotEqual(first.pk, second.pk)

    def test_the_identity_triple_is_refused_when_repeated(self):
        self.make_revision(script_file_digest='b' * 64)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_revision(script_file_digest='b' * 64)

    def test_script_file_snapshot_immutable_on_save(self):
        instance = self.make_revision()
        instance.script_file_snapshot = [{'script_file': 1, 'source_path': 'a.py'}]
        with self.assertRaises(ValidationError) as cm:
            instance.save()
        self.assertIn('script_file_snapshot', cm.exception.message_dict)

    def test_script_file_digest_immutable_on_save(self):
        instance = self.make_revision()
        instance.script_file_digest = 'b' * 64
        with self.assertRaises(ValidationError) as cm:
            instance.save()
        self.assertIn('script_file_digest', cm.exception.message_dict)

    def test_every_status_but_invalid_requires_a_digest(self):
        # A digest is computed from accepted content before the row is created, so a status
        # other than invalid always follows content that has an address, even when a caller
        # bypasses the storage service. Only source rejection has nothing to point at.
        requiring = [status for status in RevisionStatusChoices.values() if status != RevisionStatusChoices.INVALID]
        self.assertEqual(len(requiring), 7)
        for status in requiring:
            with self.subTest(status=status), self.assertRaises(IntegrityError), transaction.atomic():
                self.make_revision(digest=None, status=status)

    def test_invalid_status_may_lack_a_digest_or_carry_one(self):
        # Source rejection has no content address. Semantic rejection of stored content does.
        rejected = self.make_revision(digest=None, status=RevisionStatusChoices.INVALID)
        semantic = self.make_revision(digest=DIGEST_B, status=RevisionStatusChoices.INVALID)
        self.assertIsNone(rejected.digest)
        self.assertEqual(semantic.digest, DIGEST_B)

    def test_only_one_active_revision_per_project(self):
        self.make_revision(digest=DIGEST_A, status=RevisionStatusChoices.ACTIVE)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make_revision(digest=DIGEST_B, status=RevisionStatusChoices.ACTIVE)

    def test_two_projects_may_each_have_an_active_revision(self):
        other = ScriptProject.objects.create(name='Other Active', key='other-active')
        self.make_revision(digest=DIGEST_A, status=RevisionStatusChoices.ACTIVE)
        sibling = ScriptProjectRevision.objects.create(
            project=other, digest=DIGEST_A, status=RevisionStatusChoices.ACTIVE
        )
        self.assertIsNotNone(sibling.pk)

    def test_project_field_immutable_on_save(self):
        instance = self.make_revision()
        instance.project = ScriptProject.objects.create(name='Moved To', key='moved-to')
        with self.assertRaises(ValidationError) as cm:
            instance.save()
        self.assertIn('project', cm.exception.message_dict)

    def test_digest_field_immutable_on_save(self):
        instance = self.make_revision()
        instance.digest = DIGEST_B
        with self.assertRaises(ValidationError) as cm:
            instance.save()
        self.assertIn('digest', cm.exception.message_dict)

    def test_manifest_field_immutable_on_save(self):
        instance = self.make_revision()
        instance.manifest = [{'path': 'other.py', 'size': 1, 'sha256': 'd' * 64}]
        with self.assertRaises(ValidationError) as cm:
            instance.save()
        self.assertIn('manifest', cm.exception.message_dict)

    def test_file_count_and_total_size_immutable_on_save(self):
        instance = self.make_revision()
        instance.file_count = 99
        instance.total_size = 12345
        with self.assertRaises(ValidationError) as cm:
            instance.save()
        self.assertIn('file_count', cm.exception.message_dict)
        self.assertIn('total_size', cm.exception.message_dict)

    def test_status_and_validation_errors_and_activated_remain_mutable(self):
        instance = self.make_revision()
        moment = timezone.now()
        instance.status = RevisionStatusChoices.ACTIVE
        instance.validation_errors = [{'path': None, 'code': 'storage_write_failed', 'message': 'disk full'}]
        instance.activated = moment
        instance.save()

        instance.refresh_from_db()
        self.assertEqual(instance.status, RevisionStatusChoices.ACTIVE)
        self.assertEqual(instance.validation_errors[0]['code'], 'storage_write_failed')
        self.assertEqual(instance.activated, moment)

    def test_deleting_the_project_cascades_to_its_revisions(self):
        project = ScriptProject.objects.create(name='Doomed Project', key='doomed-project')
        digest = compute_digest([])
        ScriptProjectRevision.objects.create(project=project, digest=digest)
        project.delete()
        self.assertFalse(ScriptProjectRevision.objects.filter(digest=digest).exists())

    def test_ordering_is_newest_first(self):
        older = self.make_revision(digest=DIGEST_A)
        newer = self.make_revision(digest=DIGEST_B)
        ScriptProjectRevision.objects.filter(pk=older.pk).update(created=timezone.now() - timedelta(days=1))
        self.assertEqual(list(ScriptProjectRevision.objects.all()), [newer, older])

    def test_lifecycle_groupings_match_the_choice_set(self):
        # The groupings are spelled out in constants.py so that module keeps no imports, so
        # this is the guard that stops the two from drifting apart.
        valid_values = set(RevisionStatusChoices.values())
        groups = (
            constants.ACTIVATABLE_REVISION_STATUSES,
            constants.STORED_REVISION_STATUSES,
            constants.RETRYABLE_REVISION_STATUSES,
            constants.UNSTORED_REVISION_STATUSES,
            constants.PENDING_VERDICT_REVISION_STATUSES,
            constants.VERDICT_REVISION_STATUSES,
        )
        for group in groups:
            with self.subTest(group=group):
                self.assertEqual(set(group) - valid_values, set())
                self.assertEqual(len(set(group)), len(group))

    def test_lifecycle_groupings_are_internally_consistent(self):
        activatable = set(constants.ACTIVATABLE_REVISION_STATUSES)
        stored = set(constants.STORED_REVISION_STATUSES)
        retryable = set(constants.RETRYABLE_REVISION_STATUSES)
        # A revision cannot be both safe to re-drive and ready to serve.
        self.assertEqual(activatable & retryable, set())
        # Anything servable must already be on disk.
        self.assertLessEqual(activatable, stored)
        # A verdict is either still coming or already reached, never both.
        self.assertEqual(activatable & set(constants.PENDING_VERDICT_REVISION_STATUSES), set())
        # A rejected revision is terminal for the storage layer, which is what stops a
        # re-stage from clearing a validation verdict.
        self.assertNotIn(RevisionStatusChoices.INVALID, stored | retryable)
        self.assertNotIn(RevisionStatusChoices.MATERIALIZED, activatable)
        # Project validation owns VALIDATING, so the storage layer must never re-drive it.
        # Without this the validator's own transition would be reversible by a re-stage.
        self.assertNotIn(RevisionStatusChoices.VALIDATING, stored | retryable)

    def test_stored_source_needs_a_digest_and_a_finished_write(self):
        for status, digest, expected in (
            (RevisionStatusChoices.INVALID, None, False),
            (RevisionStatusChoices.STAGING, DIGEST_A, False),
            (RevisionStatusChoices.STORAGE_FAILED, DIGEST_A, False),
            (RevisionStatusChoices.MATERIALIZED, DIGEST_A, True),
            (RevisionStatusChoices.VALIDATING, DIGEST_A, True),
            (RevisionStatusChoices.VALID, DIGEST_A, True),
            (RevisionStatusChoices.INVALID, DIGEST_A, True),
            (RevisionStatusChoices.ACTIVE, DIGEST_A, True),
            (RevisionStatusChoices.RETIRED, DIGEST_A, True),
        ):
            with self.subTest(status=status, digest=digest):
                revision = ScriptProjectRevision(project=self.project, digest=digest, status=status)
                self.assertIs(revision.has_stored_source, expected)


class ScriptProjectSourceLockTestCase(TestCase):
    """The stored state an ordinary save must not write back."""

    @classmethod
    def setUpTestData(cls):
        cls.project = ScriptProject.objects.create(name='Locked Project', key='locked-project')
        cls.accepted = ScriptProjectRevision.objects.create(
            project=cls.project, digest=DIGEST_A, status=RevisionStatusChoices.MATERIALIZED
        )

    def advance_source_under(self, real_lock):
        """Return a lock that accepts a revision while holding it, as a source operation does."""

        @contextmanager
        def lock_then_advance(storage_key, *, using=DEFAULT_DB_ALIAS):
            with real_lock(storage_key, using=using):
                # update(), as _accept_source uses: no lock of its own.
                ScriptProject.objects.filter(pk=self.project.pk).update(
                    source_revision=self.accepted, source_activation_pending=True
                )
                yield

        return lock_then_advance

    def test_a_save_keeps_source_state_a_source_operation_accepted_while_it_waited(self):
        stale = ScriptProject.objects.get(pk=self.project.pk)
        self.assertIsNone(stale.source_revision_id)
        stale.description = 'edited while a synchronization ran'

        with mock.patch.object(
            project_models, 'project_write_lock', self.advance_source_under(locks.project_write_lock)
        ):
            stale.save()

        stale.refresh_from_db()
        self.assertEqual(stale.source_revision_id, self.accepted.pk)
        self.assertTrue(stale.source_activation_pending)
        self.assertEqual(stale.description, 'edited while a synchronization ran')

    def activate_under(self, real_lock, served):
        """Return a lock that activates a successor while holding it, as promotion does."""

        @contextmanager
        def lock_then_activate(storage_key, *, using=DEFAULT_DB_ALIAS):
            with real_lock(storage_key, using=using):
                # update(), not save(): a save() here would re-enter this patched lock.
                # Retire first: unique_active_revision_per_project allows one per project.
                ScriptProjectRevision.objects.filter(pk=served.pk).update(status=RevisionStatusChoices.RETIRED)
                self.successor = ScriptProjectRevision.objects.create(
                    project=self.project, digest=DIGEST_B, status=RevisionStatusChoices.ACTIVE
                )
                ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=self.successor)
                yield

        return lock_then_activate

    def test_a_save_keeps_an_activation_that_landed_while_it_waited(self):
        served = ScriptProjectRevision.objects.create(
            project=self.project, digest='2' * 64, status=RevisionStatusChoices.ACTIVE
        )
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=served)
        stale = ScriptProject.objects.get(pk=self.project.pk)
        # The form and serializer paths validate before saving, which is what caches the pointer.
        stale.full_clean()
        stale.description = 'edited while a revision was activated'

        with mock.patch.object(
            project_models, 'project_write_lock', self.activate_under(locks.project_write_lock, served)
        ):
            stale.save()

        stale.refresh_from_db()
        self.assertEqual(stale.active_revision_id, self.successor.pk)
        self.assertEqual(stale.description, 'edited while a revision was activated')


class ScriptProjectSourceStateTestCase(TestCase):
    """The source state a project reports."""

    @classmethod
    def setUpTestData(cls):
        cls.project = ScriptProject.objects.create(name='Deploy Devices', key='deploy-devices')

    def revision(self, status, digest=DIGEST_A, paths=('deploy.py',), **kwargs):
        return ScriptProjectRevision.objects.create(
            project=self.project,
            digest=digest,
            status=status,
            manifest=[{'path': path, 'size': 1, 'sha256': DIGEST_A} for path in paths] if digest else [],
            file_count=len(paths) if digest else 0,
            total_size=len(paths) if digest else 0,
            **kwargs,
        )

    def test_a_project_with_no_source_says_so(self):
        self.assertIn('No source', str(self.project.source_state))

    def test_the_newest_revision_is_returned_whatever_its_state(self):
        self.revision(RevisionStatusChoices.MATERIALIZED)
        # A rejected staging carries no digest, so current_revision skips it but this must not.
        rejected = self.revision(RevisionStatusChoices.INVALID, digest=None)
        self.assertEqual(self.project.latest_revision(), rejected)

    def test_latest_stored_revision_skips_a_write_that_never_completed(self):
        stored = self.revision(RevisionStatusChoices.MATERIALIZED, digest='a' * 64)
        self.revision(RevisionStatusChoices.STORAGE_FAILED, digest='b' * 64)
        self.revision(RevisionStatusChoices.STAGING, digest='c' * 64)
        self.assertEqual(self.project.latest_stored_revision(), stored)

    def test_latest_stored_revision_keeps_a_rejected_revision_that_holds_content(self):
        # A verdict of invalid says the code is wrong, not that the tree is absent, and the
        # next upload still has to build on it.
        invalid = self.revision(RevisionStatusChoices.INVALID, digest='d' * 64)
        self.assertEqual(self.project.latest_stored_revision(), invalid)

    def test_the_active_revision_being_newest_is_reported_as_current(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        self.project.active_revision = active
        self.project.save(update_fields=('active_revision',))
        self.assertIn('newest source', str(self.project.source_state))

    def test_reusing_an_older_revision_is_reported_as_current(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        superseded = self.revision(RevisionStatusChoices.RETIRED, digest=DIGEST_B)
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=active)
        self.project.refresh_from_db()

        self.assertEqual(self.project.latest_revision(), superseded)
        for status in (
            RevisionStatusChoices.RETIRED,
            RevisionStatusChoices.VALID,
            RevisionStatusChoices.VALIDATING,
            RevisionStatusChoices.INVALID,
        ):
            with self.subTest(status=status):
                ScriptProjectRevision.objects.filter(pk=superseded.pk).update(status=status)
                with self.assertNumQueries(1):
                    self.assertEqual(self.project.source_state, 'The active revision is the newest source.')

    def test_a_reused_revision_behind_the_active_one_is_reported_as_waiting(self):
        older = self.revision(RevisionStatusChoices.RETIRED, digest='c' * 64)
        reused = self.revision(RevisionStatusChoices.RETIRED)
        active = self.revision(RevisionStatusChoices.ACTIVE, digest=DIGEST_B)
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=reused)
        self.project.refresh_from_db()

        self.assertEqual(self.project.latest_revision(), active)
        for status, summary, offered in (
            (RevisionStatusChoices.RETIRED, 'Reused source is valid and waiting to be activated.', reused),
            (RevisionStatusChoices.VALID, 'Reused source is valid and waiting to be activated.', reused),
            (RevisionStatusChoices.MATERIALIZED, 'Reused source is waiting to be validated.', older),
            (RevisionStatusChoices.VALIDATING, 'Reused source is being validated.', older),
            (RevisionStatusChoices.INVALID, 'Reused source failed validation.', older),
        ):
            with self.subTest(status=status):
                ScriptProjectRevision.objects.filter(pk=reused.pk).update(status=status)
                with self.assertNumQueries(2):
                    self.assertEqual(self.project.source_state, summary)
                self.assertEqual(self.project.activatable_revision(), offered)

    def test_a_reused_revision_is_reported_over_a_newer_superseded_one(self):
        reused = self.revision(RevisionStatusChoices.RETIRED)
        active = self.revision(RevisionStatusChoices.ACTIVE, digest=DIGEST_B)
        newer = self.revision(RevisionStatusChoices.VALID, digest='c' * 64)
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=reused)
        self.project.refresh_from_db()

        self.assertEqual(self.project.latest_revision(), newer)
        for status, summary in (
            (RevisionStatusChoices.VALID, 'Reused source is valid and waiting to be activated.'),
            (RevisionStatusChoices.VALIDATING, 'Reused source is valid and waiting to be activated.'),
            (RevisionStatusChoices.INVALID, 'Reused source is valid and waiting to be activated.'),
            (RevisionStatusChoices.RETIRED, 'Reused source is valid and waiting to be activated.'),
            (RevisionStatusChoices.MATERIALIZED, 'New source is waiting to be validated.'),
            (RevisionStatusChoices.STAGING, 'New source is being stored.'),
            (RevisionStatusChoices.STORAGE_FAILED, 'New source could not be stored.'),
        ):
            with self.subTest(status=status):
                ScriptProjectRevision.objects.filter(pk=newer.pk).update(status=status)
                self.assertEqual(self.project.source_state, summary)
                self.assertEqual(self.project.activatable_revision(), reused)

        self.revision(RevisionStatusChoices.INVALID, digest=None)
        self.assertEqual(self.project.source_state, 'New source was rejected before storage.')
        self.assertEqual(self.project.activatable_revision(), reused)

    def test_a_reused_revision_without_an_active_revision_is_reported(self):
        reused = self.revision(RevisionStatusChoices.RETIRED)
        self.revision(RevisionStatusChoices.RETIRED, digest=DIGEST_B)
        ScriptProject.objects.filter(pk=self.project.pk).update(source_revision=reused)
        self.project.refresh_from_db()

        self.assertEqual(self.project.source_state, 'Reused source is valid and waiting to be activated.')
        self.assertEqual(self.project.activatable_revision(), reused)

    def test_an_active_accepted_source_still_offers_the_newest_other_revision(self):
        older = self.revision(RevisionStatusChoices.RETIRED)
        active = self.revision(RevisionStatusChoices.ACTIVE, digest=DIGEST_B)
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=active)
        self.project.refresh_from_db()

        with self.assertNumQueries(1):
            self.assertEqual(self.project.activatable_revision(), older)

    def test_an_explicit_rollback_keeps_the_retired_revision_summary(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        accepted = self.revision(RevisionStatusChoices.RETIRED, digest=DIGEST_B)
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=accepted)
        self.project.refresh_from_db()

        self.assertEqual(self.project.source_state, 'The newest revision has been retired.')

    def test_a_retired_revision_without_an_active_revision_is_reported(self):
        retired = self.revision(RevisionStatusChoices.RETIRED)
        for source_id in (None, retired.pk):
            with self.subTest(source_id=source_id):
                ScriptProject.objects.filter(pk=self.project.pk).update(source_revision_id=source_id)
                self.project.refresh_from_db()

                self.assertEqual(self.project.source_state, 'The newest revision has been retired.')

    def test_an_active_revision_without_an_accepted_source_keeps_the_retired_summary(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        self.revision(RevisionStatusChoices.RETIRED, digest=DIGEST_B)
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active)
        self.project.refresh_from_db()

        self.assertEqual(self.project.source_state, 'The newest revision has been retired.')

    def test_newer_pending_and_failed_source_attempts_remain_visible(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=active)
        cases = (
            (RevisionStatusChoices.STAGING, 'b' * 64, False, 'New source is being stored.'),
            (RevisionStatusChoices.STORAGE_FAILED, 'c' * 64, False, 'New source could not be stored.'),
            (RevisionStatusChoices.INVALID, None, False, 'New source was rejected before storage.'),
            (RevisionStatusChoices.MATERIALIZED, '1' * 64, False, 'New source is waiting to be validated.'),
            (RevisionStatusChoices.MATERIALIZED, 'd' * 64, True, 'New source is waiting to be validated.'),
            (RevisionStatusChoices.VALIDATING, 'e' * 64, True, 'New source is being validated.'),
            (RevisionStatusChoices.VALID, 'f' * 64, True, 'New source is valid and waiting to be activated.'),
            (RevisionStatusChoices.INVALID, '0' * 64, True, 'New source failed validation.'),
        )
        for status, digest, accepted, summary in cases:
            with self.subTest(status=status, accepted=accepted):
                revision = self.revision(status, digest=digest)
                ScriptProject.objects.filter(pk=self.project.pk).update(
                    source_revision=revision if accepted else active
                )
                self.project.refresh_from_db()

                self.assertEqual(self.project.source_state, summary)

    def test_a_valid_revision_awaiting_activation_is_reported(self):
        self.revision(RevisionStatusChoices.VALID)
        self.assertIn('waiting to be activated', str(self.project.source_state))

    def test_a_failed_validation_is_reported(self):
        self.revision(RevisionStatusChoices.INVALID)
        self.assertEqual(self.project.source_state, 'New source failed validation.')

    def test_every_status_that_can_be_newest_and_not_active_has_a_summary(self):
        # A status with no summary falls through to the generic phrase, which tells an operator
        # nothing about what the project is waiting on. ACTIVE is excluded because a revision
        # cannot legitimately be ACTIVE without being the pointer: activation sets both in one
        # transaction, and that case is answered by the earlier branch instead.
        revision = self.revision(RevisionStatusChoices.STAGING)
        for status in RevisionStatusChoices.values():
            if status == RevisionStatusChoices.ACTIVE:
                continue
            with self.subTest(status=status):
                # Moved with update() rather than recreated, because this fixture's manifest is
                # not a real one, and the deletion signal refuses a revision whose manifest it
                # cannot validate. Status is not a frozen field, so the move is legitimate.
                ScriptProjectRevision.objects.filter(pk=revision.pk).update(status=status)
                self.assertNotIn('A newer revision exists', str(self.project.source_state))

    def test_a_path_only_an_invalid_revision_holds_is_not_awaiting_activation(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        self.revision(RevisionStatusChoices.INVALID, digest=DIGEST_B, paths=('deploy.py', 'added.py'))
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active)
        self.project.refresh_from_db()

        self.assertEqual(self.project.paths_awaiting_activation(), set())

    def test_an_invalid_newest_revision_does_not_mask_an_activatable_one_behind_it(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        valid = self.revision(RevisionStatusChoices.VALID, digest=DIGEST_B, paths=('deploy.py', 'added.py'))
        self.revision(RevisionStatusChoices.INVALID, digest='c' * 64)
        # Explicit, since the legacy fallback orders by created and two inserts can share a timestamp.
        ScriptProjectRevision.objects.filter(pk=active.pk).update(created=timezone.now() - timedelta(hours=2))
        ScriptProjectRevision.objects.filter(pk=valid.pk).update(created=timezone.now() - timedelta(hours=1))
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active)
        self.project.refresh_from_db()

        self.assertEqual(self.project.paths_awaiting_activation(), {'added.py'})

    def test_nothing_awaits_activation_while_the_accepted_source_is_active(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        self.revision(RevisionStatusChoices.RETIRED, digest=DIGEST_B, paths=('deploy.py', 'added.py'))
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=active)
        self.project.refresh_from_db()

        with self.assertNumQueries(0):
            self.assertEqual(self.project.paths_awaiting_activation(), set())

    def test_a_path_an_older_accepted_revision_holds_awaits_activation(self):
        accepted = self.revision(RevisionStatusChoices.RETIRED, paths=('deploy.py', 'added.py'))
        active = self.revision(RevisionStatusChoices.ACTIVE, digest=DIGEST_B)
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=accepted)
        self.project.refresh_from_db()

        self.assertEqual(self.project.paths_awaiting_activation(), {'added.py'})

    def test_a_path_a_pending_accepted_source_holds_awaits_activation(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        pending = self.revision(RevisionStatusChoices.MATERIALIZED, digest=DIGEST_B, paths=('deploy.py', 'added.py'))
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=pending)
        self.project.refresh_from_db()

        self.assertEqual(self.project.paths_awaiting_activation(), {'added.py'})

    def test_a_superseded_valid_revision_does_not_stand_in_for_an_invalid_accepted_source(self):
        active = self.revision(RevisionStatusChoices.ACTIVE)
        self.revision(RevisionStatusChoices.VALID, digest=DIGEST_B, paths=('deploy.py', 'added.py'))
        invalid = self.revision(RevisionStatusChoices.INVALID, digest='c' * 64, paths=('deploy.py', 'added.py'))
        ScriptProject.objects.filter(pk=self.project.pk).update(active_revision=active, source_revision=invalid)
        self.project.refresh_from_db()

        self.assertEqual(self.project.paths_awaiting_activation(), set())

    def test_a_short_digest_is_the_prefix_a_revision_is_named_by(self):
        revision = self.revision(RevisionStatusChoices.MATERIALIZED)
        self.assertEqual(revision.short_digest, DIGEST_A[:12])

    def test_a_rejected_revision_has_no_short_digest(self):
        revision = self.revision(RevisionStatusChoices.INVALID, digest=None)
        self.assertEqual(revision.short_digest, '')


class ScriptProjectConcurrentWriteTestCase(TransactionTestCase):
    """Script Project writes from two database sessions, which need real commits."""

    def test_a_concurrent_directory_create_fails_once_the_root_commits(self):
        data_source = DataSource.objects.create(name='Race Source', type='local', source_url='file:///tmp/race/')
        root = ScriptProject(
            name='Race Root',
            key='race-root',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='',
        )
        directory = ScriptProject(
            name='Race Directory',
            key='race-directory',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='scripts',
        )

        with created_in_another_session(root) as blocked:
            # Passes, because validation cannot see the uncommitted root.
            directory.full_clean()
            with self.assertRaisesMessage(AbortRequest, 'project "Race Root" (the data source root)'):
                directory.save()

        self.assertTrue(blocked.is_set())
        self.assertEqual(
            list(ScriptProject.objects.filter(data_source=data_source).values_list('data_path', flat=True)), ['']
        )

    def test_the_database_refuses_a_concurrent_directory_insert_once_the_root_commits(self):
        data_source = DataSource.objects.create(
            name='Insert Race Source', type='local', source_url='file:///tmp/insert-race/'
        )
        root = ScriptProject(
            name='Race Root',
            key='race-root',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='',
        )
        directory = ScriptProject(
            name='Race Directory',
            key='race-directory',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='scripts',
        )

        # bulk_create() skips save(), so only the exclusion constraint refuses the directory.
        with (
            created_in_another_session(root) as blocked,
            self.assertRaisesMessage(IntegrityError, 'exclude_root_beside_directory'),
            transaction.atomic(),
        ):
            ScriptProject.objects.bulk_create([directory])

        self.assertTrue(blocked.is_set())
        self.assertEqual(
            list(ScriptProject.objects.filter(data_source=data_source).values_list('data_path', flat=True)), ['']
        )

    def test_a_concurrent_path_move_fails_once_a_create_commits(self):
        data_source = DataSource.objects.create(
            name='Move Race Source', type='local', source_url='file:///tmp/move-race/'
        )
        tools = ScriptProject.objects.create(
            name='Tools',
            key='tools',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='tools',
        )
        directory = ScriptProject(
            name='Automation',
            key='automation',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation',
        )

        tools.data_path = 'automation/netbox'
        with created_in_another_session(directory) as blocked:
            tools.full_clean()
            with self.assertRaisesMessage(AbortRequest, 'project "Automation" (automation)'):
                tools.save()

        self.assertTrue(blocked.is_set())
        tools.refresh_from_db()
        self.assertEqual(tools.data_path, 'tools')

    def test_a_concurrent_subdirectory_create_fails_once_its_directory_commits(self):
        data_source = DataSource.objects.create(
            name='Nested Race Source', type='local', source_url='file:///tmp/nested-race/'
        )
        directory = ScriptProject(
            name='Automation',
            key='automation',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation',
        )
        subdirectory = ScriptProject(
            name='Automation Netbox',
            key='automation-netbox',
            source_type=ProjectSourceTypeChoices.DATA_SOURCE,
            data_source=data_source,
            data_path='automation/netbox',
        )

        with created_in_another_session(directory) as blocked:
            subdirectory.full_clean()
            with self.assertRaisesMessage(AbortRequest, 'project "Automation" (automation)'):
                subdirectory.save()

        self.assertTrue(blocked.is_set())
        self.assertEqual(
            list(ScriptProject.objects.filter(data_source=data_source).values_list('data_path', flat=True)),
            ['automation'],
        )
