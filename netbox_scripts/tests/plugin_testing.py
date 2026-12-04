import pickle
import shutil
import sys

from django.db import DEFAULT_DB_ALIAS, OperationalError, connections
from django.test.html import parse_html

from core.models import Job, ObjectType
from netbox_scripts.jobs import ProjectScriptFileRefreshJob
from netbox_scripts.models import NetBoxScript, ScriptProject
from netbox_scripts.runtime.naming import PRIVATE_ROOT
from netbox_scripts.storage.locks import advisory_key
from users.models import ObjectPermission
from utilities.testing import (  # noqa: F401
    APIViewTestCases,
    ChangeLoggedFilterSetTestMixin,
    ViewTestCases,
)

#
# Constants
#

IN_MEMORY_STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    'netbox_scripts': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
}


#
# Helpers
#


def discard_tree(root):
    """Remove one test tree, restoring the write bits publishing dropped."""
    if root.exists():
        root.chmod(0o755)
        for base, directories, _files in root.walk():
            for name in directories:
                (base / name).chmod(0o755)
    shutil.rmtree(root, ignore_errors=True)


def purge_namespace():
    """Drop the runtime namespace from sys.modules, so one test cannot see another's imports."""
    for name in [n for n in sys.modules if n == PRIVATE_ROOT or n.startswith(f'{PRIVATE_ROOT}.')]:
        del sys.modules[name]


def pickle_queued_objects(events):
    """Pickle each queued event's object, as a platform EVENTS_PIPELINE consumer may."""
    for event in events:
        pickle.loads(pickle.dumps(event['object']))


def refresh_count(project):
    """Return how many Script File refresh Jobs are recorded for one Project."""
    return Job.objects.filter(name=ProjectScriptFileRefreshJob.name, data__project_id=project.pk).count()


def create_scripts_out_of_default_order():
    """Create Scripts out of default order, interleaving two Projects, and return their primary keys."""
    zeta = ScriptProject.objects.create(name='Zeta Project', key='zeta-project')
    alpha = ScriptProject.objects.create(name='Alpha Project', key='alpha-project')
    return [
        NetBoxScript.objects.create(project=project, module_path='deploy', class_name=name, display_name=name).pk
        for project, name in ((zeta, 'Zeta'), (alpha, 'Mid'), (zeta, 'Alpha'))
    ]


def recorded_inputs(site):
    """Return a version-one input summary recording a Site by name and redacting a token."""
    return {
        'version': 1,
        'fields': [
            {
                'name': 'site',
                'label': 'Site',
                'state': 'recorded',
                'value': {'object_type': 'dcim.site', 'id': 3, 'display': site},
            },
            {'name': 'token', 'label': 'Token', 'state': 'redacted'},
        ],
    }


#
# Database sessions
#


class SecondSession:
    """
    A separate database session, used to observe what this connection holds.

    A session-level advisory lock is only meaningful against another session, so proving
    exclusion needs a real second connection rather than a second cursor.
    """

    def __enter__(self):
        self.connection = connections.create_connection(DEFAULT_DB_ALIAS)
        self.connection.ensure_connection()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.connection.close()
        return False

    def can_lock(self, storage_key):
        """Report whether this other session could take one project's lock right now."""
        namespace, key = advisory_key(storage_key)
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT pg_try_advisory_lock(%s, %s)', (namespace, key))
            acquired = cursor.fetchone()[0]
            if acquired:
                cursor.execute('SELECT pg_advisory_unlock(%s, %s)', (namespace, key))
        return acquired

    def row_locked(self, model, pk):
        """Report whether another session already holds a row lock on one row."""
        with self.connection.cursor() as cursor:
            try:
                # NOWAIT so the answer is an error rather than a wait this thread cannot end.
                cursor.execute(f'SELECT 1 FROM {model._meta.db_table} WHERE id = %s FOR UPDATE NOWAIT', (pk,))
            except OperationalError:
                self.connection.rollback()
                return True
            self.connection.rollback()
            return False


#
# Test mixins
#


class ObjectPermissionTestMixin:
    """
    Grant one model's actions to the test user as a single Object Permission.

    Core's TestCase.add_permissions covers the unconstrained case, but it takes no constraints
    and keys off an <app>.<action>_<model> name rather than a model class, so a suite testing
    constrained grants needs this instead. A suite that always grants on one model overrides
    grant() to bind it.
    """

    def grant(self, model, *actions, constraints=None):
        permission = ObjectPermission(
            name=f'{model._meta.model_name} {"/".join(actions)}',
            actions=list(actions),
            constraints=constraints,
        )
        permission.save()
        permission.users.add(self.user)
        permission.object_types.add(ObjectType.objects.get_for_model(model))
        return permission


class DisabledButtonTestMixin:
    """Assertions for tooltips on disabled buttons."""

    def _iter_elements(self, node):
        """Yield all descendant HTML elements."""
        for child in node.children:
            if not isinstance(child, str):
                yield child
                yield from self._iter_elements(child)

    def assertDisabledButtonTooltip(self, content, title_prefix, reason=None):
        """Assert that a disabled button has a focusable tooltip wrapper."""
        holders = [
            element
            for element in self._iter_elements(parse_html(content))
            if dict(element.attributes).get('title', '').startswith(title_prefix)
        ]
        self.assertEqual(len(holders), 1)
        attributes = dict(holders[0].attributes)
        if reason is not None:
            self.assertIn(reason, attributes['title'])
        # Disabled buttons do not receive pointer events.
        self.assertNotIn('disabled', attributes)
        self.assertNotIn('disabled', attributes.get('class', '').split())
        self.assertEqual(attributes.get('data-bs-toggle'), 'tooltip')
        self.assertEqual(attributes.get('tabindex'), '0')
        buttons = [dict(element.attributes) for element in self._iter_elements(holders[0]) if element.name == 'button']
        self.assertEqual(len(buttons), 1)
        self.assertIn('disabled', buttons[0])


#
# View test cases
#


class PluginViewTestCase:
    """Prepend the ``plugins:`` namespace when reversing UI view names."""

    def _get_base_url(self):
        viewname = super()._get_base_url()
        return f'plugins:{viewname}'


class PluginAPIViewTestCase:
    """Point the API test case at the plugin's ``plugins-api:`` namespace."""

    def _get_view_namespace(self):
        return f'plugins-api:{self.model._meta.app_label}-api'


class PluginTestCases:
    """Plugin-aware variants of NetBox's view test cases.

    NetBox plugin URLs live under the ``plugins:`` (UI) and
    ``plugins-api:`` (REST API) namespaces. ``PluginViewTestCase`` /
    ``PluginAPIViewTestCase`` route ``reverse()`` through the right
    namespace. Compose them with ``ViewTestCases.PrimaryObjectViewTestCase``
    so all standard primary-object views (Get / Edit / Delete / List /
    BulkEdit / BulkDelete / BulkImport) test cleanly.
    """

    class PrimaryObjectViewTestCase(
        PluginViewTestCase,
        ViewTestCases.PrimaryObjectViewTestCase,
    ):
        """Composite for first-class plugin models."""

        maxDiff = None

    class NestedObjectViewTestCase(
        PluginViewTestCase,
        ViewTestCases.GetObjectViewTestCase,
        ViewTestCases.GetObjectChangelogViewTestCase,
        ViewTestCases.EditObjectViewTestCase,
        ViewTestCases.ListObjectsViewTestCase,
    ):
        """Composite for a model created and removed through its parent, so read and edit only."""

        maxDiff = None

    class DerivedObjectViewTestCase(
        PluginViewTestCase,
        ViewTestCases.GetObjectViewTestCase,
        ViewTestCases.GetObjectChangelogViewTestCase,
        ViewTestCases.EditObjectViewTestCase,
        ViewTestCases.ListObjectsViewTestCase,
        ViewTestCases.BulkEditObjectsViewTestCase,
    ):
        """Composite for a model whose rows are derived, so no create, delete, or import."""

        maxDiff = None


class PluginAPIViewTestCases:
    """Plugin-aware variants of the standard API view test cases.

    ``APIViewTestCases.APIViewTestCase`` (from NetBox) covers Get / List /
    Create / Update / Delete / Bulk operations plus GraphQL. Both composites
    below route via the ``plugins-api:`` namespace, the second dropping Create
    and Delete for a viewset that refuses them by method.
    """

    class APIViewTestCase(
        PluginAPIViewTestCase,
        APIViewTestCases.GetObjectViewTestCase,
        APIViewTestCases.ListObjectsViewTestCase,
        APIViewTestCases.CreateObjectViewTestCase,
        APIViewTestCases.UpdateObjectViewTestCase,
        APIViewTestCases.DeleteObjectViewTestCase,
        APIViewTestCases.GraphQLTestCase,
    ):
        """Composite for first-class plugin models."""

    class NestedObjectAPIViewTestCase(
        PluginAPIViewTestCase,
        APIViewTestCases.GetObjectViewTestCase,
        APIViewTestCases.ListObjectsViewTestCase,
        APIViewTestCases.UpdateObjectViewTestCase,
        APIViewTestCases.GraphQLTestCase,
    ):
        """Composite for a model whose viewset refuses POST and DELETE by method."""
