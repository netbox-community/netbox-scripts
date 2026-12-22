__author__ = 'NetBox Labs'
__email__ = 'support@netboxlabs.com'
__version__ = '0.4.0'


from netbox.plugins import PluginConfig
from netbox_scripts import constants


class AppConfig(PluginConfig):
    """NetBox Scripts configuration."""

    name = 'netbox_scripts'
    label = 'netbox_scripts'
    verbose_name = 'NetBox Scripts'
    description = 'Custom Scripts for NetBox'
    version = __version__
    author = __author__
    author_email = __email__
    base_url = 'netbox-scripts'
    min_version = '4.7.5'
    max_version = '4.8.99'

    default_settings = {
        'max_file_size': constants.DEFAULT_MAX_FILE_SIZE,
        'max_project_size': constants.DEFAULT_MAX_PROJECT_SIZE,
        'max_file_count': constants.DEFAULT_MAX_FILE_COUNT,
        # The runtime cache defaults to a directory under the system temporary directory.
        'runtime_cache_root': None,
    }

    def ready(self):
        super().ready()
        from django.core.checks import register as register_check

        from core.tables import JobTable
        from netbox_scripts import branching, compat, signals  # noqa: F401
        from netbox_scripts.storage import config as storage_config
        from netbox_scripts.tables import ScriptInputsColumn
        from utilities.tables import register_table_column

        # The plugin's models are installation-global, so branching is asked to route them
        # to the main schema. Registration is best effort: the check reports unsafe routing and the
        # storage operations refuse it, so nothing here needs to prevent NetBox from starting.
        branching.register()
        register_check(branching.check_routing)
        compat.install()
        # The project storage entry is required. The check reports the gap and the storage
        # operations refuse it, following the same split as the branching check above.
        register_check(storage_config.check_storage_configured)
        register_table_column(ScriptInputsColumn(), 'script_inputs', JobTable)


config = AppConfig

# The authoring API (netbox_scripts.scripts) is re-exported lazily via PEP 562.
# Django imports this package before app setup, so nothing here may import Django form
# machinery eagerly.
__all__ = (
    'AbortScript',
    'BaseScript',
    'BooleanVar',
    'ChoiceVar',
    'DateTimeVar',
    'DateVar',
    'DecimalVar',
    'FileVar',
    'IPAddressVar',
    'IPAddressWithMaskVar',
    'IPNetworkVar',
    'IntegerVar',
    'LogLevelChoices',
    'MultiChoiceVar',
    'MultiObjectVar',
    'ObjectVar',
    'Script',
    'ScriptVariable',
    'StringVar',
    'TextVar',
    'ValidationError',
)


def __getattr__(name):
    if name in __all__:
        from netbox_scripts import scripts

        return getattr(scripts, name)
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def __dir__():
    return sorted({*globals(), *__all__})
