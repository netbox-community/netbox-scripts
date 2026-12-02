import uuid

from django.urls import reverse

from core.models import Job, ObjectType
from netbox_scripts.models import NetBoxScript, ScriptProject
from netbox_scripts.tests.plugin_testing import recorded_inputs
from utilities.testing import TestCase


class RunInputsTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        project = ScriptProject.objects.create(name='Inputs Project', key='inputs-project')
        cls.script = NetBoxScript.objects.create(project=project, module_path='deploy', class_name='Deploy')

    def test_a_script_run_shows_its_inputs_on_its_job_page(self):
        self.add_permissions('core.view_job')
        job = Job.objects.create(
            name='Run Script',
            job_id=uuid.uuid4(),
            object_type=ObjectType.objects.get_for_model(NetBoxScript),
            object_id=self.script.pk,
            data={'input_summary': recorded_inputs('DC 1')},
        )

        response = self.client.get(job.get_absolute_url())
        log_tab = self.client.get(reverse('core:job_log', kwargs={'pk': job.pk}))

        self.assertHttpStatus(response, 200)
        self.assertTemplateUsed(response, 'netbox_scripts/inc/run_inputs.html')
        self.assertContains(response, 'DC 1 (dcim.site:3)')
        self.assertTemplateNotUsed(log_tab, 'netbox_scripts/inc/run_inputs.html')

    def test_other_jobs_show_no_inputs_card(self):
        self.add_permissions('core.view_job')
        job = Job.objects.create(
            name='Other', job_id=uuid.uuid4(), data={'input_summary': recorded_inputs('Elsewhere')}
        )

        response = self.client.get(job.get_absolute_url())

        self.assertHttpStatus(response, 200)
        self.assertTemplateNotUsed(response, 'netbox_scripts/inc/run_inputs.html')
        self.assertNotContains(response, 'Elsewhere (dcim.site:3)')
