from core.models import ObjectType
from netbox.plugins import PluginTemplateExtension

from .execution.inputs import format_input_summary
from .models import NetBoxScript


class RunInputs(PluginTemplateExtension):
    """The Inputs card on the NetBox page of a Script run's Job."""

    models = ['core.job']

    def left_page(self):
        """Render the Inputs card on a Script run's Job page."""
        job = self.context['object']
        # NetBox also renders left_page on the Job's Log tab.
        if (
            self.context['request'].resolver_match.view_name != 'core:job'
            or job.object_type_id != ObjectType.objects.get_for_model(NetBoxScript).pk
        ):
            return ''
        return self.render(
            'netbox_scripts/inc/run_inputs.html',
            extra_context={'inputs': format_input_summary((job.data or {}).get('input_summary'))},
        )


template_extensions = [RunInputs]
