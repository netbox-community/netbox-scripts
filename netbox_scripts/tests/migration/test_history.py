import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import django_rq
import netaddr
from django.contrib.auth import get_user_model
from django.core.exceptions import NON_FIELD_ERRORS, ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone
from rq.job import Job as RQJob
from rq.timeouts import JobTimeoutException

from core.choices import JobStatusChoices
from core.events import OBJECT_CREATED
from core.models import Job, ObjectChange, ObjectType
from dcim.models import Site
from extras.choices import EventRuleActionChoices
from extras.jobs import ScriptJob
from extras.models import EventRule, Script, ScriptModule, Tag, Webhook
from netbox_scripts.choices import MigrationStateChoices
from netbox_scripts.jobs import MigrationReferencesJob
from netbox_scripts.migration import cleanup, cutover, mapping, references
from netbox_scripts.models import NetBoxScript, ScriptProjectRevision
from netbox_scripts.runtime.cache import local_revision_dir
from netbox_scripts.runtime.exceptions import ScriptFileImportError
from netbox_scripts.runtime.naming import PRIVATE_ROOT, revision_module_name
from netbox_scripts.scripts import BaseScript
from netbox_scripts.storage import config
from netbox_scripts.storage.exceptions import RevisionCorruptError
from netbox_scripts.tests.migration.test_references import ReferenceMigrationMixin
from netbox_scripts.tests.plugin_testing import discard_tree
from netbox_scripts.tests.projects.test_validation import IO_REASON, STORAGE_REASON
from users.models import ObjectPermission
from utilities.testing.mixins import RQQueueTestMixin

# A legacy script with a variable, so the journal's primary keys have something to resolve back to.
VARIABLE_SCRIPT = b"""from extras.scripts import ObjectVar, Script
from dcim.models import Site


class Retire(Script):
    site = ObjectVar(model=Site)

    def run(self, data, commit):
        return data['site'].name
"""

# Two are optional, so a value lost in the journal would replay blank rather than fail validation.
TYPED_SCRIPT = b"""from extras.scripts import DecimalVar, IPAddressVar, IPNetworkVar, Script


class Allocate(Script):
    amount = DecimalVar()
    address = IPAddressVar()
    network = IPNetworkVar()
    spare_amount = DecimalVar(required=False)
    spare_address = IPAddressVar(required=False)

    def run(self, data, commit):
        pass
"""

# In a directory of its own, so it migrates into a Project apart from Deploy's.
AUDIT_SCRIPT = b"""from extras.scripts import Script


class Audit(Script):
    def run(self, data, commit):
        return 'audited'
"""

# Adds a Tag only when the run's user holds the permission, and reports that user.
LABEL_SCRIPT = b"""from extras.models import Tag
from extras.scripts import Script


class Label(Script):
    def run(self, data, commit):
        if self.request is None:
            return 'no request'
        if self.request.user.has_perm('extras.add_tag'):
            Tag.objects.create(name='Label', slug='label')
        return self.request.user.username
"""

# Patching time.sleep lets tests raise an exception with the revision's own frame in the traceback.
LOOKUP_SCRIPT = b"""import time

from extras.scripts import Script, StringVar


def look_up(value):
    time.sleep(0)


class HostnameVar(StringVar):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.field_attrs['validators'] = [look_up]


class Lookup(Script):
    hostname = HostnameVar()

    def run(self, data, commit):
        return data['hostname']
"""

FORM_REASON = (
    "An unexpected error occurred while preparing or validating the Script's run form. Check the server logs for "
    'details.'
)


class LegacyJobMixin(RQQueueTestMixin, ReferenceMigrationMixin):
    """The built-in content plus a Job history and a queue to read schedules out of."""

    def setUp(self):
        super().setUp()
        self.variable_module = self.legacy_synced_module('automation/retire.py', VARIABLE_SCRIPT)
        self.variable_script = Script.objects.get(module=self.variable_module, name='Retire')
        self.site = Site.objects.create(name='HQ', slug='hq')
        self.queue = django_rq.get_queue('default')

    def legacy_job(self, *, script=None, status=JobStatusChoices.STATUS_COMPLETED, **fields):
        """One built-in Custom Script Job row, in whatever state the case needs."""
        return Job.objects.create(
            name='Deploy',
            object_type=self.script_type,
            object_id=(script or self.script).pk,
            job_id=uuid.uuid4(),
            status=status,
            queue_name='default',
            **fields,
        )

    def legacy_schedule(self, *, script=None, data=None, commit=True, scheduled=None, interval=None, timeout=600):
        """One waiting built-in Job with a fetchable task, which is where its input lives."""
        job = self.legacy_job(
            script=script,
            status=JobStatusChoices.STATUS_SCHEDULED if scheduled else JobStatusChoices.STATUS_PENDING,
            scheduled=scheduled,
            interval=interval,
        )
        task = RQJob.create(
            func='netbox.jobs.JobRunner.handle',
            kwargs={'data': data or {}, 'commit': commit},
            connection=self.queue.connection,
            id=str(job.job_id),
            timeout=timeout,
        )
        task.save()
        return job

    def plugin_script(self, class_name='Deploy'):
        return NetBoxScript.objects.get(class_name=class_name)

    def log_messages(self, reference_job, level):
        """Return the messages a completed MigrationReferencesJob logged at one level, joined into one string."""
        reference_job.refresh_from_db()
        return ' '.join(entry['message'] for entry in reference_job.log_entries if entry['level'] == level)

    def built_in_task(self, **schedule):
        """Queue one built-in run through NetBox, and return its Job and the task copy a worker would hold."""
        with self.captureOnCommitCallbacks(execute=True):
            job = Job.enqueue(
                ScriptJob.handle,
                instance=self.variable_script,
                name=self.variable_script.name,
                data={'site': self.site},
                commit=False,
                **schedule,
            )
        return job, RQJob.fetch(str(job.job_id), connection=self.queue.connection)


class RepointJobHistoryTestCase(LegacyJobMixin, TestCase):
    """Job history moves onto the Script before anything can delete it."""

    def test_a_completed_job_is_reachable_from_the_netbox_script(self):
        job = self.legacy_job()
        self.cross_over()

        counts, warnings = self.warnings_added(references.repoint_job_history, self.migration)

        script = self.plugin_script()
        job.refresh_from_db()
        self.assertEqual(job.object_id, script.pk)
        self.assertEqual(job.object_type_id, ObjectType.objects.get_for_model(NetBoxScript).pk)
        # The Jobs tab reads this relation, so being reachable through it is the whole point.
        self.assertIn(job.pk, [item.pk for item in script.jobs.all()])
        self.assertEqual(counts['moved'], 1)
        self.assertEqual(warnings, [])

    def test_a_failed_job_moves_with_the_rest(self):
        # History is history: a run that failed is what an operator most wants to still find.
        job = self.legacy_job(status=JobStatusChoices.STATUS_FAILED)
        self.cross_over()

        references.repoint_job_history(self.migration)

        job.refresh_from_db()
        self.assertEqual(job.object_id, self.plugin_script().pk)

    def test_every_job_of_one_script_moves_in_one_statement(self):
        jobs = [self.legacy_job() for _ in range(3)]
        self.cross_over()

        counts = references.repoint_job_history(self.migration)

        self.assertEqual(counts['moved'], 3)
        script = self.plugin_script()
        for job in jobs:
            job.refresh_from_db()
            self.assertEqual(job.object_id, script.pk)

    def test_a_job_whose_script_does_not_resolve_is_left_where_it_is(self):
        job = self.legacy_job()
        self.cross_over()
        # An orphaned history row beats a wrong one, so this is reported rather than guessed at.
        self.plugin_script().delete()

        counts, warnings = self.warnings_added(references.repoint_job_history, self.migration)

        job.refresh_from_db()
        self.assertEqual(job.object_id, self.script.pk)
        self.assertEqual(job.object_type_id, self.script_type.pk)
        self.assertEqual(counts['unresolved'], 1)
        self.assertTrue(any(str(self.script.pk) in warning for warning in warnings))
        # Left open, or repairing the Project would meet a pass that returns and does nothing.
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(references.HISTORY_STEP))

    def test_a_repaired_script_gets_its_history_moved_on_the_next_pass(self):
        job = self.legacy_job()
        self.cross_over()
        self.plugin_script().delete()
        references.repoint_job_history(self.migration)
        self.migration.refresh_from_db()

        # Activation is re-runnable, and its promotion callback recreates the derived rows.
        cutover.activate_staged(self.migration)
        self.migration.refresh_from_db()
        counts = references.repoint_job_history(self.migration)

        self.assertEqual(counts['unresolved'], 0)
        job.refresh_from_db()
        self.assertEqual(job.object_id, self.plugin_script().pk)
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.HISTORY_STEP))

    def test_a_job_naming_a_built_in_module_is_reported_rather_than_repointed(self):
        # A Script Project holds no jobs, and this key could collide with a Script's, which
        # is why the queries scope on the object type rather than on the key alone.
        module_type = ObjectType.objects.get_for_model(ScriptModule, for_concrete_model=False)
        job = Job.objects.create(
            name='sync',
            object_type=module_type,
            object_id=self.synced.pk,
            job_id=uuid.uuid4(),
            queue_name='default',
            status=JobStatusChoices.STATUS_COMPLETED,
        )
        self.cross_over()

        counts, warnings = self.warnings_added(references.repoint_job_history, self.migration)

        job.refresh_from_db()
        self.assertEqual(job.object_type_id, module_type.pk)
        self.assertEqual(job.object_id, self.synced.pk)
        self.assertEqual(counts['modules'], 1)
        self.assertTrue(any('module' in warning for warning in warnings))

    def test_a_second_pass_returns_the_recorded_counts_and_leaves_a_later_job(self):
        self.legacy_job()
        self.cross_over()
        first = references.repoint_job_history(self.migration)
        self.migration.refresh_from_db()
        late = self.legacy_job()

        second, warnings = self.warnings_added(references.repoint_job_history, self.migration)

        self.assertEqual(second, first)
        self.assertEqual(warnings, [])
        late.refresh_from_db()
        self.assertEqual(late.object_type_id, self.script_type.pk)
        self.assertEqual(late.object_id, self.script.pk)

    def test_a_waiting_or_running_job_stays_on_the_built_in_script(self):
        self.cross_over()
        finished = [self.legacy_job(status=status) for status in JobStatusChoices.TERMINAL_STATE_CHOICES]
        unfinished = [self.legacy_job(status=status) for status in JobStatusChoices.ENQUEUED_STATE_CHOICES]

        counts, warnings = self.warnings_added(references.repoint_job_history, self.migration)

        moved = (ObjectType.objects.get_for_model(NetBoxScript).pk, self.plugin_script().pk)
        for job in finished:
            job.refresh_from_db()
            self.assertEqual((job.object_type_id, job.object_id), moved)
        for job in unfinished:
            job.refresh_from_db()
            self.assertEqual((job.object_type_id, job.object_id), (self.script_type.pk, self.script.pk))
        self.assertEqual(counts, {'moved': 3, 'unresolved': 0, 'modules': 0, 'outstanding': 0, 'unfinished': 1})
        # One per Script, though three of its Jobs are unfinished.
        self.assertEqual(len(warnings), 1)
        self.assertIn(f'Waiting or running Jobs of built-in Custom Script {self.script.pk} were left', str(warnings[0]))
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(references.HISTORY_STEP))

    def test_a_run_queued_after_cutover_keeps_its_built_in_script_until_it_ends(self):
        self.cross_over()
        job, task = self.built_in_task(schedule_at=timezone.now() + timedelta(days=1))
        kept = (self.script_type.pk, self.variable_script.pk)

        reference_job = MigrationReferencesJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual((job.object_type_id, job.object_id), kept)
        self.assertIn(
            f'Waiting or running Jobs of built-in Custom Script {self.variable_script.pk} were left',
            self.log_messages(reference_job, 'warning'),
        )
        self.assertIn('1 script(s) with waiting or running Jobs', self.log_messages(reference_job, 'info'))
        self.migration.refresh_from_db()
        with self.assertRaises(cutover.CutoverRefused) as refused:
            cleanup.retire_legacy(self.migration)
        self.assertIn(references.HISTORY_STEP, str(refused.exception))
        self.assertTrue(Script.objects.filter(pk=self.variable_script.pk).exists())

        with patch.object(ScriptJob, 'run'):
            task.func(*task.args, **task.kwargs)

        job.refresh_from_db()
        self.assertEqual((job.object_type_id, job.object_id, job.status), (*kept, JobStatusChoices.STATUS_COMPLETED))

        MigrationReferencesJob.enqueue(immediate=True)

        job.refresh_from_db()
        moved = (ObjectType.objects.get_for_model(NetBoxScript).pk, self.plugin_script('Retire').pk)
        self.assertEqual((job.object_type_id, job.object_id), moved)
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.HISTORY_STEP))

    def test_a_deleted_projects_unfinished_run_holds_cleanup_but_not_the_history_step(self):
        self.cross_over()
        job = self.legacy_job(status=JobStatusChoices.STATUS_RUNNING)
        self.plugin_script().project.delete()

        MigrationReferencesJob.enqueue(immediate=True)

        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.HISTORY_STEP))
        counts = cleanup.retire_legacy(self.migration)
        self.assertEqual((counts['blocked'], counts['retained']), (1, 0))

        job.status = JobStatusChoices.STATUS_COMPLETED
        job.save(update_fields=('status',))
        counts = cleanup.retire_legacy(self.migration)

        self.assertEqual((counts['blocked'], counts['retained']), (0, 1))
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.MIGRATED)
        job.refresh_from_db()
        self.assertEqual((job.object_type_id, job.object_id), (self.script_type.pk, self.script.pk))


class RecreateSchedulesTestCase(LegacyJobMixin, TestCase):
    """Every schedule the fence cancelled goes back into service against the Script."""

    def future(self):
        return timezone.now() + timedelta(days=1)

    def past(self):
        return timezone.now() - timedelta(hours=1)

    def new_jobs(self):
        """Return the plugin's own Jobs, which are the ones a recreation produced."""
        return Job.objects.filter(object_type=ObjectType.objects.get_for_model(NetBoxScript))

    def grant_site_view(self, user, constraints):
        """Give one account permission to view the sites its constraints match."""
        permission = ObjectPermission(name='view sites', actions=['view'], constraints=constraints)
        permission.save()
        permission.users.add(user)
        permission.object_types.add(self.site_type)

    def cached_revision_dir(self):
        """Return the runtime cache directory of the revision the migrated Project serves."""
        project = self.plugin_script().project
        return local_revision_dir(project.storage_key, project.active_revision.digest)

    def label_script(self):
        """Return the built-in Label script, from a module of its own."""
        module = self.legacy_synced_module('automation/label.py', LABEL_SCRIPT)
        return Script.objects.get(module=module, name='Label')

    def grant_tag_add(self, user):
        """Give one account permission to add Tags, and return the grant."""
        permission = ObjectPermission(name='add tags', actions=['add'])
        permission.save()
        permission.users.add(user)
        permission.object_types.add(ObjectType.objects.get_for_model(Tag))
        return permission

    def run_recreated(self):
        """Run the one task the pass queued, as a worker would, and return its Job."""
        task = self.queue.jobs[0]
        task.func(*task.args, **task.kwargs)
        return self.new_jobs().get()

    def lookup_before_deploy(self):
        """Prepare two schedules for replay, with Lookup processed before Deploy, and return both built-in Jobs."""
        module = self.legacy_synced_module('inventory/lookup.py', LOOKUP_SCRIPT)
        lookup = Script.objects.get(module=module, name='Lookup')
        deploy_schedule = self.legacy_schedule(scheduled=self.future())
        lookup_schedule = self.legacy_schedule(script=lookup, data={'hostname': 'edge-1'}, scheduled=self.future())
        self.cross_over()
        self.assertEqual(
            [entry['job_pk'] for entry in self.migration.journal['schedules']], [lookup_schedule.pk, deploy_schedule.pk]
        )
        return lookup_schedule, deploy_schedule

    def test_a_pending_schedule_comes_back_with_its_input_resolved(self):
        # The captured value is a key, and a form is what turns it back into the instance an
        # ObjectVar hands the script.
        self.legacy_schedule(script=self.variable_script, data={'site': self.site}, commit=False)
        self.cross_over()

        with self.captureOnCommitCallbacks(execute=True):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 1)
        # Warned rather than silent: a queued run has no time to keep, so it is replayed at once.
        self.assertTrue(any('run at once' in warning for warning in warnings))
        self.assertEqual(self.queue.count, 1)
        task = self.queue.jobs[0]
        self.assertEqual(task.kwargs['data'], {'site': self.site})
        self.assertFalse(task.kwargs['commit'])
        self.assertEqual(task.timeout, 600)

    def test_a_recreated_schedule_records_the_summary_of_its_input(self):
        self.legacy_schedule(script=self.variable_script, data={'site': self.site}, scheduled=self.future())
        self.cross_over()

        references.recreate_schedules(self.migration)

        self.assertEqual(
            self.new_jobs().get().data['input_summary']['fields'],
            [
                {
                    'name': 'site',
                    'label': 'Site',
                    'state': 'recorded',
                    'value': {'object_type': 'dcim.site', 'id': self.site.pk, 'display': 'HQ'},
                },
            ],
        )

    def test_decimal_and_ip_input_comes_back_as_the_run_was_queued_with_it(self):
        module = self.legacy_synced_module('automation/allocate.py', TYPED_SCRIPT)
        data = {
            'amount': Decimal('1.25'),
            'address': netaddr.IPAddress('192.0.2.1'),
            'network': netaddr.IPNetwork('192.0.2.0/24'),
            'spare_amount': Decimal('0.50'),
            'spare_address': netaddr.IPAddress('192.0.2.7'),
        }
        self.legacy_schedule(script=Script.objects.get(module=module, name='Allocate'), data=data)
        self.cross_over()

        with self.captureOnCommitCallbacks(execute=True):
            counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)
        self.assertEqual(self.queue.jobs[0].kwargs['data'], data)

    def test_a_schedule_with_input_the_cutover_could_not_record_is_held(self):
        self.legacy_schedule(script=self.variable_script, data={'site': self.site, 'upload': object()})
        self.cross_over()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 0})
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('upload' in warning for warning in warnings))

    def test_a_future_schedule_keeps_its_time_and_pins_the_active_revision(self):
        due = self.future()
        self.legacy_schedule(scheduled=due)
        self.cross_over()

        counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)
        job = self.new_jobs().get()
        self.assertEqual(job.scheduled, due)
        self.assertEqual(job.status, JobStatusChoices.STATUS_SCHEDULED)
        self.assertEqual(job.object_id, self.plugin_script().pk)
        self.assertIsNotNone(job.data['revision_id'])

    def test_a_schedule_naming_a_module_is_skipped_rather_than_resolved_by_key(self):
        # Both built-in types are captured and their key sequences are independent.
        module_type = ObjectType.objects.get_for_model(ScriptModule, for_concrete_model=False)
        job = self.legacy_schedule(scheduled=self.future())
        Job.objects.filter(pk=job.pk).update(object_type=module_type, object_id=self.plugin_script_pk())
        self.cross_over()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual(counts['skipped'], 1)
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('script module' in warning for warning in warnings))

    def plugin_script_pk(self):
        """A built-in Custom Script key to collide with, which is what makes the bare lookup unsafe."""
        return self.script.pk

    def test_a_queued_run_is_recreated_to_run_at_once_and_says_so(self):
        # The one case where this pass executes an operator's script, so it has to be reported.
        self.legacy_schedule()
        self.cross_over()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 1)
        job = self.new_jobs().get()
        self.assertIsNone(job.scheduled)
        self.assertIsNone(job.interval)
        self.assertTrue(any('run at once' in warning for warning in warnings))

    def test_a_recreated_schedule_keeps_its_note_when_a_later_replay_fails(self):
        failing = self.legacy_schedule()
        queued = self.legacy_schedule()
        self.cross_over()
        self.assertEqual([entry['job_pk'] for entry in self.migration.journal['schedules']], [queued.pk, failing.pk])
        recreate = references._recreate

        def fail_the_older(run, entry, *args):
            if entry['job_pk'] == failing.pk:
                raise RuntimeError('queue unavailable')
            return recreate(run, entry, *args)

        with patch.object(references, '_recreate', side_effect=fail_the_older), self.assertRaises(RuntimeError):
            references.recreate_schedules(self.migration)

        self.migration.refresh_from_db()
        self.assertEqual(list(self.migration.journal['recreated_schedules']), [str(queued.pk)])
        self.assertTrue(
            any(f'(Job {queued.pk})' in warning and 'run at once' in warning for warning in self.migration.warnings)
        )

    def test_a_recurrence_keeps_its_interval_and_pins_nothing(self):
        # A recurrence resolves the active revision per occurrence, so a pin would freeze it.
        self.legacy_schedule(scheduled=self.future(), interval=60)
        self.cross_over()

        counts = references.recreate_schedules(self.migration)

        job = self.new_jobs().get()
        self.assertEqual(job.interval, 60)
        self.assertIsNone(job.data['revision_id'])
        self.assertEqual(counts['shifted'], 0)

    def test_a_one_shot_whose_time_has_passed_is_refused_rather_than_run(self):
        # rq runs a past-due job the moment it is enqueued, and a migration must not run an
        # operator's script unasked.
        self.legacy_schedule(scheduled=self.past())
        self.cross_over()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 0})
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('has passed' in warning for warning in warnings))
        # Nothing a re-run would clear, so this must not hold the step open forever.
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_recurrence_whose_time_has_passed_starts_now_and_keeps_its_interval(self):
        self.legacy_schedule(scheduled=self.past(), interval=30)
        self.cross_over()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        job = self.new_jobs().get()
        self.assertIsNone(job.scheduled)
        self.assertEqual(job.interval, 30)
        self.assertEqual(counts, {'recreated': 1, 'skipped': 0, 'shifted': 1, 'outstanding': 0})
        self.assertTrue(any('30 minute interval' in warning for warning in warnings))

    def test_input_that_no_longer_validates_is_reported_and_skipped(self):
        self.legacy_schedule(script=self.variable_script, data={'site': self.site})
        self.cross_over()
        # An operator deleted the object the schedule named, which is their decision, not ours.
        self.site.delete()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['outstanding'], 0)
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('site' in warning for warning in warnings))
        # The operator removed what it named, so re-running would report the same thing forever.
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_values_the_script_refuses_are_reported_and_skipped(self):
        job = self.legacy_schedule(script=self.variable_script, data={'site': self.site}, scheduled=self.future())
        self.cross_over()
        error = ValidationError({'site': 'Retire a site with no devices.', NON_FIELD_ERRORS: 'Wait for the audit.'})

        with patch.object(BaseScript, 'validate_inputs', side_effect=error):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        warning = (
            f'Schedule "Deploy" (Job {job.pk}) has invalid input for {self.plugin_script("Retire")} or selects an '
            "object its owner cannot view, so it was not recreated: ['site: Retire a site with no devices.', "
            "'Wait for the audit.']"
        )
        self.assertEqual(counts, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 0})
        self.assertEqual(warnings, [warning])
        self.assertFalse(self.new_jobs().exists())

    def test_a_retired_script_is_reported_rather_than_scheduled(self):
        self.legacy_schedule()
        self.cross_over()
        NetBoxScript.objects.filter(pk=self.plugin_script().pk).update(is_retired=True)

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['skipped'], 1)
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('retired' in warning for warning in warnings))

    def test_a_schedule_whose_script_does_not_resolve_is_reported(self):
        self.legacy_schedule()
        self.cross_over()
        self.plugin_script().delete()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['outstanding'], 1)
        self.assertTrue(any(str(self.script.pk) in warning for warning in warnings))
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_load_failure_outside_the_narrow_set_is_warned_rather_than_killing_the_pass(self):
        # Not rooted in StorageError, so it escaped the replay clause and killed the job mid-step.
        self.legacy_schedule(scheduled=self.future())
        self.cross_over()

        with patch(
            'netbox_scripts.migration.references.script_class_context',
            side_effect=ScriptFileImportError('deploy imports a module that is not there', {}),
        ):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['outstanding'], 1)
        self.assertTrue(any('not there' in warning for warning in warnings))
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(references.SCHEDULES_STEP))

    def test_an_unsafe_cache_directory_is_warned_without_its_path(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        project_dir = self.cached_revision_dir().parent
        project_dir.chmod(0o770)

        with self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged:
            reference_job = MigrationReferencesJob.enqueue(immediate=True)

        warning = (
            f'Schedule "Deploy" (Job {job.pk}) could not be recreated against {self.plugin_script()}: {STORAGE_REASON}'
        )
        job_warnings = self.log_messages(reference_job, 'warning')
        self.assertEqual(reference_job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertIn(warning, job_warnings)
        self.assertNotIn(str(self.cache_root), job_warnings)
        self.migration.refresh_from_db()
        self.assertIn(warning, self.migration.warnings)
        self.assertNotIn(str(self.cache_root), ' '.join(self.migration.warnings))
        self.assertFalse(self.migration.step_done(references.SCHEDULES_STEP))
        self.assertIn(str(project_dir), '\n'.join(logged.output))

    def test_a_source_storage_failure_is_warned_without_its_location(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        # Only a cache miss reads the stored source.
        discard_tree(self.cached_revision_dir())
        error = PermissionError(13, 'Permission denied', '/srv/netbox/private/netbox-scripts/deploy.py')

        with (
            patch.object(config.get_storage(), 'open', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged,
        ):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        warning = (
            f'Schedule "Deploy" (Job {job.pk}) could not be recreated against {self.plugin_script()}: {STORAGE_REASON}'
        )
        self.assertEqual(counts, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 1})
        self.assertEqual(warnings, [warning])
        self.assertIn(error.filename, '\n'.join(logged.output))

    def test_an_io_error_from_the_script_itself_is_warned_with_a_fixed_reason(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        private_path = '/srv/netbox/private/settings.yaml'
        error = PermissionError(13, 'Permission denied', private_path)

        # Validation constructs the class too, so the failure is injected after the cutover.
        with (
            patch.object(BaseScript, '__init__', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged,
        ):
            reference_job = MigrationReferencesJob.enqueue(immediate=True)

        warning = f'Schedule "Deploy" (Job {job.pk}) could not be recreated against {self.plugin_script()}: {IO_REASON}'
        job_warnings = self.log_messages(reference_job, 'warning')
        self.assertIn(warning, job_warnings)
        self.assertNotIn(private_path, job_warnings)
        self.migration.refresh_from_db()
        self.assertIn(warning, self.migration.warnings)
        self.assertNotIn(private_path, ' '.join(self.migration.warnings))
        self.assertIs(logged.records[0].exc_info[1], error)
        self.assertIn(private_path, '\n'.join(logged.output))

        counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)

    def test_an_unexpected_run_form_error_is_warned_without_runtime_details(self):
        lookup_schedule, deploy_schedule = self.lookup_before_deploy()
        script = self.plugin_script('Lookup')
        storage_key = str(script.project.storage_key)
        digest = script.project.active_revision.digest
        failure = RuntimeError('Inventory lookup failed for edge-1')

        with (
            patch('time.sleep', side_effect=failure) as pause,
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged,
        ):
            reference_job = MigrationReferencesJob.enqueue(immediate=True)
            reference_job.refresh_from_db()
            self.migration.refresh_from_db()
            job_log = '\n'.join(entry['message'] for entry in reference_job.log_entries)
            persisted = '\n'.join((job_log, reference_job.error, str(reference_job.data), *self.migration.warnings))
            # Checked inside the capture, so a pass that leaks fails here and prints what NetBox stored.
            for private in (
                storage_key,
                uuid.UUID(storage_key).hex,
                digest,
                str(self.cache_root),
                PRIVATE_ROOT,
                str(failure),
            ):
                self.assertNotIn(private, persisted)

        pause.assert_called_once_with(0)
        warning = (
            f'Schedule "{lookup_schedule.name}" (Job {lookup_schedule.pk}) could not be recreated against {script}: '
            f'{FORM_REASON}'
        )
        self.assertEqual(reference_job.status, JobStatusChoices.STATUS_COMPLETED)
        self.assertEqual(reference_job.error, '')
        self.assertIn(warning, job_log)
        self.assertIn(warning, self.migration.warnings)
        kept = dict(self.migration.journal['recreated_schedules'])
        self.assertEqual(list(kept), [str(deploy_schedule.pk)])
        self.assertFalse(self.migration.step_done(references.SCHEDULES_STEP))
        self.assertEqual(
            [record.getMessage() for record in logged.records],
            [f'Could not recreate schedule for built-in Job {lookup_schedule.pk} against Script {script.pk}.'],
        )
        self.assertIs(logged.records[0].exc_info[1], failure)
        self.assertIn(str(local_revision_dir(storage_key, digest)), '\n'.join(logged.output))

        repeated = MigrationReferencesJob.enqueue(immediate=True)

        repeated.refresh_from_db()
        self.assertEqual(repeated.status, JobStatusChoices.STATUS_COMPLETED)
        self.migration.refresh_from_db()
        replayed = self.migration.journal['recreated_schedules']
        self.assertEqual(sorted(replayed), sorted([str(deploy_schedule.pk), str(lookup_schedule.pk)]))
        self.assertEqual(replayed[str(deploy_schedule.pk)], kept[str(deploy_schedule.pk)])
        self.assertCountEqual(
            self.new_jobs().filter(status=JobStatusChoices.STATUS_SCHEDULED).values_list('pk', flat=True),
            replayed.values(),
        )
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_an_unexpected_error_from_the_script_constructor_is_warned_with_a_fixed_reason(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        error = AttributeError("'NoneType' object has no attribute 'site'")

        with (
            patch.object(BaseScript, '__init__', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged,
        ):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 1})
        self.assertEqual(
            warnings,
            [f'Schedule "Deploy" (Job {job.pk}) could not be recreated against {self.plugin_script()}: {FORM_REASON}'],
        )
        self.assertIs(logged.records[0].exc_info[1], error)

    def test_a_validation_error_from_the_script_constructor_keeps_its_own_warning(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        error = ValidationError('Choose a site in %(region)s first.', params={'region': 'EMEA'})

        with (
            patch.object(BaseScript, '__init__', side_effect=error),
            self.assertNoLogs('netbox.plugins.netbox_scripts.migration', 'ERROR'),
        ):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        warning = (
            f'Schedule "Deploy" (Job {job.pk}) has invalid input for {self.plugin_script()} or selects an object its '
            "owner cannot view, so it was not recreated: ['Choose a site in EMEA first.']"
        )
        self.assertEqual(counts, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 0})
        self.assertEqual(warnings, [warning])

    def test_a_validation_message_that_cannot_be_rendered_is_warned_with_a_fixed_reason(self):
        lookup_schedule, deploy_schedule = self.lookup_before_deploy()
        # Its params lack the placeholder's key, so rendering the form's errors raises KeyError.
        error = ValidationError('Host %(host)s does not resolve.', params={'name': 'edge-1'})

        with (
            patch('time.sleep', side_effect=error) as pause,
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged,
        ):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        pause.assert_called_once_with(0)
        warning = (
            f'Schedule "{lookup_schedule.name}" (Job {lookup_schedule.pk}) could not be recreated against '
            f'{self.plugin_script("Lookup")}: {FORM_REASON}'
        )
        self.assertEqual(counts, {'recreated': 1, 'skipped': 1, 'shifted': 0, 'outstanding': 1})
        self.assertEqual(warnings, [warning])
        self.assertEqual(repr(logged.records[0].exc_info[1]), "KeyError('host')")
        self.migration.refresh_from_db()
        self.assertEqual(list(self.migration.journal['recreated_schedules']), [str(deploy_schedule.pk)])

    def test_a_validation_error_the_script_raises_that_cannot_be_rendered_is_warned_with_a_fixed_reason(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()

        for method in ('__init__', 'as_form'):
            with self.subTest(method=method):
                # Its params lack the placeholder's key, so rendering its messages raises KeyError.
                error = ValidationError('Host %(host)s does not resolve.', params={'name': 'edge-1'})
                with (
                    patch.object(BaseScript, method, side_effect=error),
                    self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged,
                ):
                    counts = references.recreate_schedules(self.migration)

                self.assertEqual(counts, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 1})
                self.assertEqual(repr(logged.records[0].exc_info[1]), "KeyError('host')")
                self.assertIs(logged.records[0].exc_info[1].__context__, error)

        self.migration.refresh_from_db()
        self.assertIn(
            f'Schedule "Deploy" (Job {job.pk}) could not be recreated against {self.plugin_script()}: {FORM_REASON}',
            self.migration.warnings,
        )

    def test_an_unexpected_error_from_the_input_summary_is_warned_with_a_fixed_reason(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        error = TypeError('__str__ returned non-string (type NoneType)')

        with (
            patch('netbox_scripts.migration.references.summarize_inputs', side_effect=error),
            self.assertLogs('netbox.plugins.netbox_scripts.migration', 'ERROR') as logged,
        ):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 1})
        self.assertEqual(
            warnings,
            [f'Schedule "Deploy" (Job {job.pk}) could not be recreated against {self.plugin_script()}: {FORM_REASON}'],
        )
        self.assertIs(logged.records[0].exc_info[1], error)

    def test_a_missing_stored_revision_keeps_its_own_warning(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        reason = f'The stored revision {self.plugin_script().project.active_revision.digest[:12]} is missing.'

        with (
            patch(
                'netbox_scripts.execution.context.resolve_script_class',
                side_effect=RevisionCorruptError(reason, ['prefix_missing']),
            ),
            self.assertNoLogs('netbox.plugins.netbox_scripts.migration', 'ERROR'),
        ):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['outstanding'], 1)
        self.assertEqual(
            warnings,
            [f'Schedule "Deploy" (Job {job.pk}) could not be recreated against {self.plugin_script()}: {reason}'],
        )

    def test_an_invalid_module_path_keeps_its_own_warning(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        revision = self.plugin_script().project.active_revision
        # Validation never publishes from an unimportable path, so the test changes the stored snapshot to name one.
        records = [{**record, 'script_file_path': 'invalid-name.py'} for record in revision.discovered_scripts]
        ScriptProjectRevision.objects.filter(pk=revision.pk).update(discovered_scripts=records)
        reason = '"invalid-name" is not a valid Python identifier, so this path cannot be imported.'

        with self.assertNoLogs('netbox.plugins.netbox_scripts.migration', 'ERROR'):
            counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

            self.assertEqual(counts['outstanding'], 1)
            self.assertEqual(
                warnings,
                [f'Schedule "Deploy" (Job {job.pk}) could not be recreated against {self.plugin_script()}: {reason}'],
            )

    def test_a_repaired_script_gets_its_schedule_recreated_on_the_next_pass(self):
        self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        self.plugin_script().delete()
        references.recreate_schedules(self.migration)
        self.migration.refresh_from_db()

        cutover.activate_staged(self.migration)
        self.migration.refresh_from_db()
        counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)
        self.assertEqual(counts['outstanding'], 0)
        self.assertEqual(self.new_jobs().get().object_id, self.plugin_script().pk)
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_schedule_naming_a_departed_class_does_not_hold_the_step_open(self):
        # The frozen map excludes a soft-deleted class, so this entry can never resolve and
        # holding the step open for it would leave a migration that can never close.
        departed = Script.objects.create(module=self.synced, name='Gone')
        self.legacy_schedule(script=departed, scheduled=self.future())
        Script.objects.filter(pk=departed.pk).update(is_executable=False)
        self.cross_over()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['outstanding'], 0)
        self.assertTrue(any('left its file' in warning for warning in warnings))
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_project_deleted_after_activation_lets_the_migration_complete(self):
        history = self.legacy_job()
        schedule = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        project = self.plugin_script().project
        project.delete()

        MigrationReferencesJob.enqueue(immediate=True)

        self.migration.refresh_from_db()
        self.assertTrue(cleanup.ready(self.migration))
        self.assertFalse(self.new_jobs().exists())
        left = [warning for warning in self.migration.warnings if project.key in warning]
        self.assertTrue(any(f'Custom Script {self.script.pk} was left' in warning for warning in left))
        self.assertTrue(any(f'(Job {schedule.pk})' in warning and 'by hand' in warning for warning in left))

        counts = cleanup.retire_legacy(self.migration)

        self.assertEqual((counts['retained'], counts['blocked']), (1, 0))
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.state, MigrationStateChoices.MIGRATED)
        for job in (history, schedule):
            job.refresh_from_db()
            self.assertEqual((job.object_type_id, job.object_id), (self.script_type.pk, self.script.pk))

    def test_a_project_recreated_under_its_key_does_not_hold_the_steps_open(self):
        self.legacy_job()
        self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        self.recreate_project(self.plugin_script().project)

        jobs = references.repoint_job_history(self.migration)
        schedules = references.recreate_schedules(self.migration)

        self.assertEqual(jobs['outstanding'], 0)
        self.assertEqual(schedules, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 0})
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.HISTORY_STEP))
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_an_occurrence_a_worker_took_is_not_recreated(self):
        self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        self.migration.journal['schedules'][0]['cancellation'] = 'executed'
        self.migration.save(update_fields=('journal',))

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['outstanding'], 0)
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('already taken it' in warning for warning in warnings))
        self.migration.refresh_from_db()
        # Counting it outstanding instead would leave this step, and the whole migration, open.
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_an_occurrence_whose_row_vanished_is_held_back(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        Job.objects.filter(pk=job.pk).delete()
        self.migration.journal['schedules'][0]['cancellation'] = 'vanished'
        self.migration.save(update_fields=('journal',))

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['outstanding'], 0)
        self.assertFalse(self.new_jobs().exists())
        self.assertEqual(
            warnings,
            [
                (
                    f'Schedule "Deploy" (Job {job.pk}) has not been recreated because its Job was deleted before the '
                    'cutover could confirm its cancellation. Check its execution outcome and any recurring successor '
                    'before running or scheduling it again.'
                )
            ],
        )
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_vanished_occurrence_already_recreated_is_left_alone(self):
        # Earlier versions replayed a vanished run, so their journal can already map one.
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        Job.objects.filter(pk=job.pk).delete()
        self.migration.journal['schedules'][0]['cancellation'] = 'vanished'
        self.migration.journal['recreated_schedules'] = {str(job.pk): 999999}
        self.migration.save(update_fields=('journal',))

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts, {'recreated': 0, 'skipped': 0, 'shifted': 0, 'outstanding': 0})
        self.assertEqual(warnings, [])
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['recreated_schedules'], {str(job.pk): 999999})

    def test_a_vanished_occurrence_with_a_failed_unstarted_row_is_held_back(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        self.migration.journal['schedules'][0]['cancellation'] = 'vanished'
        self.migration.save(update_fields=('journal',))
        # Failed and unstarted, the state a cancelled run still replays from.
        self.assertTrue(
            Job.objects.filter(pk=job.pk, status=JobStatusChoices.STATUS_FAILED, started__isnull=True).exists()
        )

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts, {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 0})
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any(f'(Job {job.pk}) has not been recreated because' in warning for warning in warnings))

    def test_a_run_whose_job_is_deleted_while_it_runs_is_held_back(self):
        job, task = self.built_in_task(schedule_at=self.past(), interval=60)
        self.stage_and_validate()
        # Interrupted between the capture and the cancellations.
        with patch.object(cutover, '_close', side_effect=RuntimeError('stopped')), self.assertRaises(RuntimeError):
            cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        self.assertNotIn('cancellation', self.migration.journal['schedules'][0])
        seen = []

        def delete_and_resume(*args, **kwargs):
            seen.append(Job.objects.values_list('status', 'started').get(pk=job.pk))
            # Deleted on the Jobs page while a worker runs it, then cutover is entered again.
            Job.objects.get(pk=job.pk).delete()
            cutover.enter_cutover(self.migration)

        with patch.object(ScriptJob, 'run', side_effect=delete_and_resume):
            task.func(*task.args, **task.kwargs)

        # Asserted here, since NetBox's handle() turns an exception raised in the run into an errored Job.
        self.assertEqual(len(seen), 1)
        status, started = seen[0]
        self.assertEqual(status, JobStatusChoices.STATUS_RUNNING)
        self.assertIsNotNone(started)
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['schedules'][0]['cancellation'], 'vanished')
        self.assertTrue(self.migration.step_done(cutover.STEP))
        cutover.activate_staged(self.migration)

        reference_job = MigrationReferencesJob.enqueue(immediate=True)

        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal.get('recreated_schedules', {}), {})
        self.assertEqual(
            self.migration.recorded_counts(references.SCHEDULES_STEP),
            {'recreated': 0, 'skipped': 1, 'shifted': 0, 'outstanding': 0},
        )
        self.assertIn(
            f'(Job {job.pk}) has not been recreated because its Job was deleted',
            self.log_messages(reference_job, 'warning'),
        )

    def test_a_cancelled_run_that_started_on_the_built_in_side_is_not_recreated(self):
        running = self.legacy_schedule(scheduled=self.future())
        failed = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        Job.objects.filter(pk=running.pk).update(status=JobStatusChoices.STATUS_RUNNING, started=timezone.now())
        # A run requeued after the cutover that failed again keeps its start.
        Job.objects.filter(pk=failed.pk).update(started=timezone.now())

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual(counts['skipped'], 2)
        self.assertFalse(self.new_jobs().exists())
        self.assertEqual(sum('changed after cancellation' in warning for warning in warnings), 2)

    def test_a_cancelled_run_whose_task_reappears_is_still_recreated(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        # NetBox will not start the failed row, so the reappearing task holds nothing back.
        RQJob.create(
            func='netbox.jobs.JobRunner.handle', kwargs={}, connection=self.queue.connection, id=str(job.job_id)
        ).save()

        counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)
        self.assertEqual(self.new_jobs().count(), 1)

    def test_a_cancelled_run_that_started_is_held_back_once_history_has_moved(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        Job.objects.filter(pk=job.pk).update(
            status=JobStatusChoices.STATUS_COMPLETED, started=timezone.now(), completed=timezone.now()
        )

        reference_job = MigrationReferencesJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.object_type_id, ObjectType.objects.get_for_model(NetBoxScript).pk)
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal.get('recreated_schedules', {}), {})
        self.assertIn('changed after cancellation', self.log_messages(reference_job, 'warning'))

    def test_a_stale_task_neither_runs_nor_recurs_once_its_run_is_recreated(self):
        # A copy of the task held across its deletion by the cutover, then queued again.
        job, stale = self.built_in_task(schedule_at=self.future(), interval=60)
        self.cross_over()
        self.queue.enqueue_job(stale)
        MigrationReferencesJob.enqueue(immediate=True)
        cancelled = Job.objects.filter(pk=job.pk).values().get()
        count = Job.objects.count()

        with patch.object(ScriptJob, 'run') as run, self.assertLogs('netbox.jobs', 'WARNING'):
            stale.func(*stale.args, **stale.kwargs)

        run.assert_not_called()
        self.assertEqual(Job.objects.filter(pk=job.pk).values().get(), cancelled)
        self.assertEqual(Job.objects.count(), count)
        self.assertEqual(self.new_jobs().exclude(pk=job.pk).count(), 1)

    def test_a_stale_task_cannot_restore_a_cancelled_run_whose_job_was_deleted(self):
        job, stale = self.built_in_task(schedule_at=self.future())
        self.cross_over()
        # Deleted on the Jobs page, so the pass recreates the run.
        Job.objects.get(pk=job.pk).delete()
        MigrationReferencesJob.enqueue(immediate=True)
        count = Job.objects.count()

        with patch.object(ScriptJob, 'run') as run, self.assertLogs('netbox.jobs', 'WARNING'):
            stale.func(*stale.args, **stale.kwargs)

        run.assert_not_called()
        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        self.assertEqual(Job.objects.count(), count)
        self.assertEqual(self.new_jobs().count(), 1)

    @override_settings(QUEUE_MAPPINGS={'script': 'high'})
    def test_a_schedule_saved_without_a_queue_name_is_recreated_on_its_captured_queue(self):
        job = self.legacy_schedule(scheduled=self.future())
        Job.objects.filter(pk=job.pk).update(queue_name='')
        self.cross_over()
        references.repoint_job_history(self.migration)

        counts = references.recreate_schedules(self.migration)

        job.refresh_from_db()
        self.assertEqual(job.object_type_id, ObjectType.objects.get_for_model(NetBoxScript).pk)
        self.assertEqual(counts['recreated'], 1)
        self.assertEqual(self.new_jobs().exclude(pk=job.pk).get().queue_name, 'high')

    def test_a_resumed_pass_still_holds_back_a_requeued_schedule(self):
        user = self.owned_schedule()
        job = Job.objects.get(user=user)
        self.cross_over()
        MigrationReferencesJob.enqueue(immediate=True)

        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.HISTORY_STEP))
        self.assertFalse(self.migration.step_done(references.SCHEDULES_STEP))

        # The first pass moved this row, so swapping the two passes would not rescue a lookup by type.
        # What Requeue and Enqueue leave: waiting again, with no start.
        Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_PENDING, completed=None, error='')
        self.grant_run(user)
        reference_job = MigrationReferencesJob.enqueue(immediate=True)

        job.refresh_from_db()
        self.assertEqual(job.object_type_id, ObjectType.objects.get_for_model(NetBoxScript).pk)
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal.get('recreated_schedules', {}), {})
        self.assertIn('changed after cancellation', self.log_messages(reference_job, 'warning'))

    def test_a_cancelled_unstarted_schedule_is_recreated_exactly_once(self):
        job = self.legacy_schedule(scheduled=self.future())
        self.cross_over()

        reference_job = MigrationReferencesJob.enqueue(immediate=True)

        self.migration.refresh_from_db()
        self.assertEqual(len(self.migration.journal['recreated_schedules']), 1)
        self.assertEqual(self.new_jobs().exclude(pk=job.pk).count(), 1)
        self.assertIn('Recreated 1 schedule(s)', self.log_messages(reference_job, 'info'))

    def test_an_entry_recorded_before_outcomes_were_kept_is_still_recreated(self):
        # A journal written by an earlier build carries no outcome at all, and a gate written as
        # "not cancelled" would silently drop every schedule such a run had captured.
        self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        del self.migration.journal['schedules'][0]['cancellation']
        self.migration.save(update_fields=('journal',))

        counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)

    def test_an_occurrence_that_ran_during_the_cutover_is_never_replayed(self):
        # The whole finding in one pass. The two halves live in separate modules and until now
        # nothing exercised the chain between them.
        job = self.legacy_schedule(scheduled=self.future())
        capture = cutover._capture

        def run_it(run, project_map):
            capture(run, project_map)
            Job.objects.filter(pk=job.pk).update(status=JobStatusChoices.STATUS_COMPLETED)

        with patch.object(cutover, '_capture', run_it):
            self.cross_over()

        counts = references.recreate_schedules(self.migration)

        self.assertEqual(self.migration.journal['schedules'][0]['cancellation'], 'executed')
        self.assertEqual(counts['recreated'], 0)
        self.assertFalse(self.new_jobs().exists())

    def test_a_successor_whose_task_arrives_late_is_recreated_once_and_its_predecessor_is_not(self):
        due = self.future()
        predecessor = self.legacy_schedule(
            script=self.variable_script, data={'site': self.site}, commit=False, scheduled=due, interval=60
        )
        self.stage_and_validate()
        cutover._capture(self.migration, mapping.build_map())
        Job.objects.filter(pk=predecessor.pk).update(
            status=JobStatusChoices.STATUS_COMPLETED, started=timezone.now(), completed=timezone.now()
        )
        # Its row is saved and its task not yet queued while the publish is held.
        with self.captureOnCommitCallbacks() as publish:
            successor = Job.enqueue(
                ScriptJob.handle,
                instance=self.variable_script,
                name=self.variable_script.name,
                schedule_at=due + timedelta(hours=1),
                interval=60,
                data={'site': self.site},
                commit=False,
            )

        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(cutover.STEP))

        for callback in publish:
            callback()
        cutover.enter_cutover(self.migration)
        self.migration.refresh_from_db()
        cutover.activate_staged(self.migration)
        self.migration.refresh_from_db()
        references.repoint_job_history(self.migration)
        with self.captureOnCommitCallbacks(execute=True):
            counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)
        self.assertEqual(counts['skipped'], 1)
        replacement = self.new_jobs().exclude(pk__in=[predecessor.pk, successor.pk]).get()
        self.assertEqual(replacement.scheduled, due + timedelta(hours=1))
        self.assertEqual(replacement.interval, 60)

    def owned_schedule(self, username='scheduler', **schedule):
        """Capture one schedule owned by a named account, and return the account."""
        user = get_user_model().objects.create_user(username=username)
        job = self.legacy_schedule(**schedule)
        Job.objects.filter(pk=job.pk).update(user=user)
        return user

    def grant_run(self, user):
        """Give one account permission to run every Script."""
        permission = ObjectPermission(name='run scripts', actions=['run'])
        permission.save()
        permission.users.add(user)
        permission.object_types.add(ObjectType.objects.get_for_model(NetBoxScript))

    def test_a_schedule_belonging_to_a_deleted_user_is_not_replayed_unowned(self):
        user = self.owned_schedule('departed')
        self.cross_over()
        user.delete()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual(counts['skipped'], 1)
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('no longer exists' in warning for warning in warnings))
        # Permanent: nothing a later run could do brings the account back.
        self.assertEqual(counts['outstanding'], 0)
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_schedule_whose_owner_is_deactivated_is_not_replayed_and_does_not_hold_the_step_open(self):
        user = self.owned_schedule('deactivated')
        # Granted, so the grant is not what refuses it.
        self.grant_run(user)
        self.cross_over()
        user.is_active = False
        user.save()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['outstanding'], 0)
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('deactivated' in warning for warning in warnings))
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_schedule_whose_owner_cannot_run_the_script_holds_the_step_open(self):
        self.owned_schedule()
        self.cross_over()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual(counts['outstanding'], 1)
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('can no longer run' in warning for warning in warnings))
        self.migration.refresh_from_db()
        self.assertFalse(self.migration.step_done(references.SCHEDULES_STEP))

    def test_the_owner_being_granted_lets_the_next_pass_replay_it(self):
        user = self.owned_schedule()
        self.cross_over()
        references.recreate_schedules(self.migration)
        self.migration.refresh_from_db()
        # Refused and still open, which is what the grant below clears.
        self.assertFalse(self.new_jobs().exists())
        self.assertFalse(self.migration.step_done(references.SCHEDULES_STEP))

        self.grant_run(user)
        with self.captureOnCommitCallbacks(execute=True):
            counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)
        self.assertEqual(self.new_jobs().get().user, user)
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_schedule_selecting_an_object_its_owner_cannot_view_is_skipped(self):
        user = self.owned_schedule(script=self.variable_script, data={'site': self.site}, scheduled=self.future())
        self.grant_run(user)
        self.cross_over()

        counts, warnings = self.warnings_added(references.recreate_schedules, self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['outstanding'], 0)
        self.assertFalse(self.new_jobs().exists())
        self.assertTrue(any('its owner cannot view' in warning and 'site: ' in warning for warning in warnings))
        self.migration.refresh_from_db()
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_view_grant_whose_constraints_exclude_the_object_skips_the_schedule(self):
        user = self.owned_schedule(script=self.variable_script, data={'site': self.site}, scheduled=self.future())
        self.grant_run(user)
        self.grant_site_view(user, {'slug': 'branch'})
        self.cross_over()

        counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual(counts['skipped'], 1)
        self.assertEqual(counts['outstanding'], 0)
        self.assertFalse(self.new_jobs().exists())

    def test_an_owner_who_can_view_the_object_has_the_schedule_replayed(self):
        user = self.owned_schedule(script=self.variable_script, data={'site': self.site})
        self.grant_run(user)
        self.grant_site_view(user, {'slug': 'hq'})
        self.cross_over()

        with self.captureOnCommitCallbacks(execute=True):
            counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)
        self.assertEqual(self.new_jobs().get().user, user)
        self.assertEqual(self.queue.jobs[0].kwargs['data'], {'site': self.site})

    def test_a_schedule_that_never_had_an_owner_is_replayed_as_it_was(self):
        # Unowned before the migration and unowned after, so no permission stands in the way.
        self.legacy_schedule()
        self.cross_over()

        with self.captureOnCommitCallbacks(execute=True):
            counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 1)
        self.assertIsNone(self.new_jobs().get().user)

    def test_a_recreated_schedule_records_its_changes_against_its_owner(self):
        user = self.owned_schedule(script=self.label_script())
        self.grant_run(user)
        self.grant_tag_add(user)
        self.cross_over()
        with self.captureOnCommitCallbacks(execute=True):
            references.recreate_schedules(self.migration)
        webhook = Webhook.objects.create(name='Tag hook', payload_url='http://localhost:9/hook')
        rule = EventRule.objects.create(
            name='On a new tag',
            event_types=[OBJECT_CREATED],
            action_type=EventRuleActionChoices.WEBHOOK,
            action_object=webhook,
        )
        rule.object_types.set([ObjectType.objects.get_for_model(Tag)])
        # Queued without a request, as v0.1.0 queued every replay, so the run itself attributes it.
        self.assertIsNone(self.queue.jobs[0].kwargs['request'])

        with patch('extras.event_rules.get_queue') as get_queue:
            job = self.run_recreated()

        self.assertEqual(job.data['output'], 'scheduler')
        self.assertEqual(ObjectChange.objects.get(changed_object_type=ObjectType.objects.get_for_model(Tag)).user, user)
        get_queue.return_value.enqueue.assert_called_once()
        self.assertEqual(get_queue.return_value.enqueue.call_args.kwargs['event_rule'], rule)

    def test_a_recreated_schedule_reads_its_owners_permissions_when_it_runs(self):
        user = self.owned_schedule(script=self.label_script())
        self.grant_run(user)
        grant = self.grant_tag_add(user)
        self.cross_over()
        with self.captureOnCommitCallbacks(execute=True):
            references.recreate_schedules(self.migration)
        # The pass checked the owner's run grant, which cached every grant on its copy of the user.
        grant.delete()

        job = self.run_recreated()

        self.assertEqual(job.data['output'], 'scheduler')
        self.assertFalse(Tag.objects.filter(slug='label').exists())

    def test_a_recreated_schedule_without_an_owner_stays_unattributed(self):
        self.legacy_schedule(script=self.label_script())
        # Present, so a stand-in owner would show.
        get_user_model().objects.create_user(username='admin', is_superuser=True)
        self.cross_over()
        with self.captureOnCommitCallbacks(execute=True):
            references.recreate_schedules(self.migration)

        job = self.run_recreated()

        self.assertEqual(job.data['output'], 'no request')

    def test_a_second_pass_creates_no_duplicate(self):
        # The one step in the phase that is not naturally idempotent, so the journal is the guard.
        legacy = self.legacy_schedule()
        self.cross_over()
        references.recreate_schedules(self.migration)
        self.migration.refresh_from_db()
        created = self.new_jobs().get()
        # What a crash between the enqueue and the step record leaves behind.
        self.migration.journal['steps'].pop(references.SCHEDULES_STEP)
        self.migration.save(update_fields=('journal',))

        counts = references.recreate_schedules(self.migration)

        self.assertEqual(counts['recreated'], 0)
        self.assertEqual([job.pk for job in self.new_jobs()], [created.pk])
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal['recreated_schedules'], {str(legacy.pk): created.pk})

    def test_a_second_pass_refreshes_a_stale_run_before_recreating_schedules(self):
        self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        stale = type(self.migration).objects.get(pk=self.migration.pk)
        counts = references.recreate_schedules(self.migration)
        first = list(self.new_jobs().values_list('pk', flat=True))
        repeated = references.recreate_schedules(stale)
        self.assertEqual(list(self.new_jobs().values_list('pk', flat=True)), first)
        self.assertEqual(counts['recreated'], 1)
        self.assertEqual(repeated['recreated'], 1)

    def test_a_stored_source_timeout_preserves_recreated_schedules(self):
        audit = Script.objects.get(module=self.legacy_synced_module('network/audit.py', AUDIT_SCRIPT), name='Audit')
        # Captured newest first, by the Job model's ordering, so Deploy's schedule replays before Audit's.
        audit_schedule = self.legacy_schedule(script=audit, scheduled=self.future())
        deploy_schedule = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        self.assertEqual(
            [entry['job_pk'] for entry in self.migration.journal['schedules']], [deploy_schedule.pk, audit_schedule.pk]
        )
        storage = config.get_storage()
        real_open = storage.open
        held_back = str(self.plugin_script('Audit').project.storage_key)
        timeout = JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')
        cold_cache = self.cache_root / 'cold'
        cold_cache.mkdir(mode=0o700)

        def time_out_for_project(name, mode='rb'):
            if held_back in name:
                raise timeout
            return real_open(name, mode)

        with (
            override_settings(PLUGINS_CONFIG={'netbox_scripts': {'runtime_cache_root': str(cold_cache)}}),
            patch.object(storage, 'open', side_effect=time_out_for_project),
        ):
            interrupted = MigrationReferencesJob.enqueue(immediate=True)

        interrupted.refresh_from_db()
        self.assertEqual(interrupted.status, JobStatusChoices.STATUS_ERRORED)
        self.migration.refresh_from_db()
        kept = dict(self.migration.journal['recreated_schedules'])
        self.assertEqual(list(kept), [str(deploy_schedule.pk)])
        self.assertFalse(self.migration.step_done(references.SCHEDULES_STEP))

        repeated = MigrationReferencesJob.enqueue(immediate=True)

        repeated.refresh_from_db()
        self.assertEqual(repeated.status, JobStatusChoices.STATUS_COMPLETED)
        self.migration.refresh_from_db()
        replayed = self.migration.journal['recreated_schedules']
        self.assertEqual(sorted(replayed), sorted([str(deploy_schedule.pk), str(audit_schedule.pk)]))
        self.assertEqual(replayed[str(deploy_schedule.pk)], kept[str(deploy_schedule.pk)])
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_script_import_timeout_stops_the_pass_and_the_next_pass_continues(self):
        module = self.legacy_synced_module('network/audit.py', b'import time\ntime.sleep(0)\n' + AUDIT_SCRIPT)
        audit = Script.objects.get(module=module, name='Audit')
        # Captured newest first, so Audit's schedule replays between Deploy's two.
        last = self.legacy_schedule(scheduled=self.future())
        middle = self.legacy_schedule(script=audit, scheduled=self.future())
        first = self.legacy_schedule(scheduled=self.future())
        self.cross_over()
        self.assertEqual(
            [entry['job_pk'] for entry in self.migration.journal['schedules']], [first.pk, middle.pk, last.pk]
        )
        timeout = JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')

        with patch('time.sleep', side_effect=timeout) as pause:
            interrupted = MigrationReferencesJob.enqueue(immediate=True)

        pause.assert_called_once_with(0)
        interrupted.refresh_from_db()
        self.assertEqual(interrupted.status, JobStatusChoices.STATUS_ERRORED)
        self.migration.refresh_from_db()
        kept = dict(self.migration.journal['recreated_schedules'])
        self.assertEqual(list(kept), [str(first.pk)])
        self.assertFalse(self.migration.step_done(references.SCHEDULES_STEP))

        repeated = MigrationReferencesJob.enqueue(immediate=True)

        repeated.refresh_from_db()
        self.assertEqual(repeated.status, JobStatusChoices.STATUS_COMPLETED)
        self.migration.refresh_from_db()
        replayed = self.migration.journal['recreated_schedules']
        self.assertEqual(sorted(replayed), sorted(str(job.pk) for job in (first, middle, last)))
        self.assertEqual(replayed[str(first.pk)], kept[str(first.pk)])
        self.assertCountEqual(
            self.new_jobs().filter(status=JobStatusChoices.STATUS_SCHEDULED).values_list('pk', flat=True),
            replayed.values(),
        )
        self.assertTrue(self.migration.step_done(references.SCHEDULES_STEP))

    def test_a_script_import_timeout_keeps_runtime_identities_out_of_the_job(self):
        module = self.legacy_synced_module('network/audit.py', b'import time\ntime.sleep(0)\n' + AUDIT_SCRIPT)
        audit = Script.objects.get(module=module, name='Audit')
        self.legacy_schedule(script=audit, scheduled=self.future())
        self.cross_over()
        project = self.plugin_script('Audit').project
        storage_key = str(project.storage_key)
        digest = project.active_revision.digest
        namespace = revision_module_name(storage_key, digest)
        runtime_path = local_revision_dir(storage_key, digest) / 'audit.py'
        cases = (
            ('rq', 'Task exceeded maximum timeout value (300 seconds)'),
            ('private', f'Timeout importing {namespace} from {runtime_path}'),
        )

        for case, message in cases:
            with self.subTest(case=case):
                timeout = JobTimeoutException(message)
                with (
                    patch('time.sleep', side_effect=timeout) as pause,
                    self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR') as logged,
                ):
                    job = MigrationReferencesJob.enqueue(immediate=True)

                pause.assert_called_once_with(0)
                job.refresh_from_db()
                self.assertEqual(job.status, JobStatusChoices.STATUS_ERRORED)
                self.assertEqual(job.error, "JobTimeoutException('Migration reference pass timed out.')")
                job_log = '\n'.join(entry['message'] for entry in job.log_entries)
                self.assertIn('The reference pass timed out. Run it again to complete the remaining work.', job_log)
                self.assertIn('JobTimeoutException: Migration reference pass timed out.', job_log)
                self.migration.refresh_from_db()
                persisted = '\n'.join((job_log, job.error, str(job.data), *self.migration.warnings))
                for private in (storage_key, uuid.UUID(storage_key).hex, digest, str(self.cache_root), PRIVATE_ROOT):
                    self.assertNotIn(private, persisted)
                self.assertIn(str(local_revision_dir(storage_key, digest)), '\n'.join(logged.output))
                self.assertIs(logged.records[0].exc_info[1], timeout)

    def test_a_timeout_in_the_run_form_still_stops_the_pass(self):
        lookup_schedule, _deploy_schedule = self.lookup_before_deploy()
        timeout = JobTimeoutException('Task exceeded maximum timeout value (300 seconds)')

        with (
            patch('time.sleep', side_effect=timeout) as pause,
            self.assertLogs('netbox.plugins.netbox_scripts.jobs', 'ERROR') as logged,
        ):
            reference_job = MigrationReferencesJob.enqueue(immediate=True)

        pause.assert_called_once_with(0)
        reference_job.refresh_from_db()
        self.assertEqual(reference_job.status, JobStatusChoices.STATUS_ERRORED)
        self.assertEqual(reference_job.error, "JobTimeoutException('Migration reference pass timed out.')")
        self.assertIs(logged.records[0].exc_info[1], timeout)
        self.migration.refresh_from_db()
        self.assertEqual(self.migration.journal.get('recreated_schedules', {}), {})
        self.assertFalse(any(f'(Job {lookup_schedule.pk})' in warning for warning in self.migration.warnings))
