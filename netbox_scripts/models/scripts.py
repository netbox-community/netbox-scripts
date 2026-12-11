from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models, router, transaction
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.utils.translation import ngettext

from core.choices import JobNotificationChoices
from netbox.models import PrimaryModel
from netbox.models.features import JobsMixin
from utilities.data import normalize_update_fields

from ..choices import FileDiscoveryStatusChoices
from ..constants import (
    DISCOVERED_SCRIPT_FILE_FIELDS,
    MAX_SCRIPT_CLASS_NAME_LENGTH,
    MAX_SCRIPT_DISPLAY_NAME_LENGTH,
    MAX_SCRIPT_MODULE_PATH_LENGTH,
    PUBLISHED_SCRIPT_FIELDS,
)
from ..storage.exceptions import UnsafePathError
from ..storage.locks import project_write_lock
from ..storage.paths import case_insensitive_nodes, normalize_source_path
from ..utils import source_path_to_dotted_name


class NetBoxScript(JobsMixin, PrimaryModel):
    """
    One Script class published by a validated revision.

    A script is identified by its project and by the dotted module path and class name of
    the module that defines it, so a class re-exported by a second script file publishes
    once, and a class that moves between files becomes a new identity. The publishing
    script file is provenance recorded in the revision snapshot, not a relational parent,
    because a helper file can publish a class without being a script file itself.

    Synchronization manages the fields listed in PUBLISHED_SCRIPT_FIELDS. A full save restores
    their stored values to prevent stale edits from overwriting a newer publication.

    Administrators manage enabled and the execution overrides. Scripts removed from a revision are
    retired so their identity and Job history are preserved.
    """

    project = models.ForeignKey(
        to='netbox_scripts.ScriptProject',
        on_delete=models.CASCADE,
        related_name='scripts',
    )
    module_path = models.CharField(
        verbose_name=_('module path'),
        max_length=MAX_SCRIPT_MODULE_PATH_LENGTH,
        db_collation='natural_sort',
        help_text=_('Dotted path of the project module that defines the Script class.'),
    )
    class_name = models.CharField(
        verbose_name=_('class name'),
        max_length=MAX_SCRIPT_CLASS_NAME_LENGTH,
        db_collation='natural_sort',
    )
    display_name = models.CharField(
        verbose_name=_('display name'),
        max_length=MAX_SCRIPT_DISPLAY_NAME_LENGTH,
        editable=False,
    )
    # Overrides the abstract base field. The authoring API bounds Meta.description nowhere,
    # so the inherited 200-character field would have forced a lossy truncation.
    description = models.TextField(
        verbose_name=_('description'),
        blank=True,
        editable=False,
    )
    enabled = models.BooleanField(
        verbose_name=_('enabled'),
        default=True,
    )
    commit_default_override = models.BooleanField(
        verbose_name=_('commit default override'),
        blank=True,
        null=True,
        help_text=_('Overrides the class commit default. Leave unset to follow the class.'),
    )
    job_timeout_override = models.PositiveIntegerField(
        verbose_name=_('job timeout override'),
        blank=True,
        null=True,
        # A zero-second timeout is not a setting. rq cancels the alarm outright for it, so it
        # would read as "no timeout" while the row says otherwise.
        validators=[MinValueValidator(1)],
        help_text=_('Overrides the class run timeout, in seconds. Leave unset to follow the class.'),
    )
    notifications_default_override = models.CharField(
        verbose_name=_('notifications default override'),
        max_length=30,
        choices=JobNotificationChoices,
        blank=True,
        help_text=_('Overrides the class notification policy. Leave unset to follow the class.'),
    )
    is_retired = models.BooleanField(
        verbose_name=_('retired'),
        default=False,
        editable=False,
        help_text=_('Set when the active revision no longer publishes this Script.'),
    )
    last_seen_revision = models.ForeignKey(
        to='netbox_scripts.ScriptProjectRevision',
        verbose_name=_('last seen revision'),
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='+',
        editable=False,
    )
    metadata = models.JSONField(
        verbose_name=_('metadata'),
        default=dict,
        blank=True,
        editable=False,
        help_text=_('Execution defaults the most recent validation read from the class.'),
    )
    # Discovery position in the last revision that published this Script.
    _position = models.PositiveIntegerField(
        blank=True,
        null=True,
        editable=False,
    )

    class Meta:
        app_label = 'netbox_scripts'
        # Project names can repeat, so the Project ID keeps each Project's rows together.
        # Retired Scripts can share a position with a Script in the current revision.
        ordering = ('project__name', 'project_id', 'module_path', 'is_retired', '_position', 'class_name')
        verbose_name = _('script')
        verbose_name_plural = _('scripts')
        # Their own actions, not forms of changing the row. The codename is the bare action,
        # because the permission picker offers it verbatim and the backend composes
        # f'{app}.{action}_{model}' from what an administrator ticked.
        permissions = (
            ('run', 'Can run a Script'),
            ('schedule', 'Can schedule a Script'),
        )
        constraints = [
            models.UniqueConstraint(
                fields=('project', 'module_path', 'class_name'),
                name='unique_project_module_class',
            ),
        ]

    def __str__(self):
        return self.display_name

    @property
    def full_name(self):
        """Dotted name of the class within its project."""
        return f'{self.module_path}.{self.class_name}'

    # Validation writes the four class defaults as one JSON record, which every activation
    # replaces, so an operator's override lives in a column of its own. These accessors are the
    # one place the precedence is resolved: the override, then the class, then the built-in.

    @property
    def commit_default(self):
        """Whether the run form's commit toggle starts on, an override winning over the class."""
        if self.commit_default_override is not None:
            return self.commit_default_override
        return bool(self.metadata.get('commit_default', True))

    @property
    def scheduling_enabled(self):
        """Whether the published class allows this Script to be scheduled."""
        return bool(self.metadata.get('scheduling_enabled', True))

    @property
    def job_timeout(self):
        """The run timeout in seconds, or None to use the system default."""
        # Empty is spent on inherit, so overriding a declared timeout back to the system default
        # is not expressible. An operator sets the number they want instead.
        if self.job_timeout_override is not None:
            return self.job_timeout_override
        return self.metadata.get('job_timeout')

    @property
    def job_timeout_display(self):
        """The run timeout as a phrase, since no timeout is a real setting rather than a gap."""
        # Lazy, because runtime.introspection imports the authoring form module.
        from ..runtime.exceptions import ScriptMetadataError
        from ..runtime.introspection import validate_job_timeout

        if self.job_timeout is None:
            return _('System default')
        try:
            seconds = validate_job_timeout(self.job_timeout)
        except ScriptMetadataError:
            # A run refuses this value, so the page the operator is sent to has to render it.
            return _('Invalid: {value}').format(value=self.job_timeout)
        return ngettext('%(count)d second', '%(count)d seconds', seconds) % {'count': seconds}

    @property
    def notifications_default(self):
        """Who is notified when a run of this Script finishes."""
        return (
            self.notifications_default_override
            or self.metadata.get('notifications_default')
            or JobNotificationChoices.NOTIFICATION_ALWAYS
        )

    def get_notifications_default_display(self):
        """Label for the notification policy, following the accessor ChoiceAttr looks for."""
        return dict(JobNotificationChoices).get(self.notifications_default, self.notifications_default)

    def run_settings(self, *, notifications=None):
        """
        Return the (job_timeout, notifications) one run is queued with, the override first, then the class.

        Raises ValidationError for a recorded or overridden value a run cannot be queued with.
        """
        # Lazy, for the reason job_timeout_display gives.
        from ..runtime.exceptions import ScriptMetadataError
        from ..runtime.introspection import validate_job_timeout, validate_notification_policy

        try:
            timeout = None if self.job_timeout is None else validate_job_timeout(self.job_timeout, name=self.class_name)
            policy = validate_notification_policy(notifications or self.notifications_default, name=self.class_name)
        except ScriptMetadataError as error:
            raise ValidationError(
                _('"{script}" cannot be run until its execution settings are corrected. {reason}').format(
                    script=self, reason=error
                )
            ) from error
        return timeout, policy

    @property
    def is_executable(self):
        """Whether every enabling condition for running this script currently holds."""
        return self.run_refusal_reason is None

    @property
    def run_refusal_reason(self):
        """The first unmet condition for running this script, phrased for an operator, or None."""
        if not self.enabled:
            return _('It is disabled.')
        if self.is_retired:
            return _('It is retired, so its Project no longer publishes it.')
        if not self.project.enabled:
            return _('Its Project is disabled.')
        # Checked in its own right rather than inferred from retirement: deactivation retires
        # every script in the same transaction, but that is two code paths agreeing, not a guarantee.
        if self.project.active_revision_id is None:
            return _('Its Project is serving no revision.')
        return None

    def save(self, *args, **kwargs):
        """Restore what publication owns, so a full save cannot write an instance's stale copy back."""
        if self._state.adding or normalize_update_fields(kwargs) is not None:
            return super().save(*args, **kwargs)
        using = kwargs.get('using') or self._state.db or router.db_for_write(type(self), instance=self)
        # The row rather than the project: synchronization writes this row under the project lock
        # and holds that lock across a whole-tree hash, so waiting on it would stall an ordinary
        # edit for as long as a backend takes. Locking the row serializes against the only write
        # that competes, and takes nothing synchronization is not already about to take.
        with transaction.atomic(using=using):
            original = (
                type(self)
                .objects.using(using)
                # The default ordering joins the Project, and FOR UPDATE would lock that row too.
                .order_by('pk')
                .select_for_update()
                .filter(pk=self.pk)
                .values(*PUBLISHED_SCRIPT_FIELDS)
                .first()
            )
            if original:
                for name, value in original.items():
                    setattr(self, name, value)
            return super().save(*args, **kwargs)


class ScriptFile(PrimaryModel):
    """
    One declared executable file within a Script Project.

    A Script File names one Python file of the project's source tree that discovery imports
    and publishes Scripts from. Helper files need no Script File row, they stay importable by
    the script files without being one. Enabled script file declarations are snapshotted into
    each revision at staging time, so editing them changes future revisions and never
    what an existing revision was validated against. The discovery fields describe the
    most recent validation of the current declaration and are system-managed. A
    declaration is identified by its project and source path, both frozen after creation,
    so a file that moves is a new declaration rather than a repointed one carrying results
    from a path it no longer names.
    """

    project = models.ForeignKey(
        to='netbox_scripts.ScriptProject',
        on_delete=models.CASCADE,
        related_name='script_files',
    )
    source_path = models.CharField(
        verbose_name=_('source path'),
        max_length=1000,
        db_collation='natural_sort',
        help_text=_('POSIX-style relative path of the script file within the project source tree.'),
    )
    enabled = models.BooleanField(
        verbose_name=_('enabled'),
        default=True,
    )
    discovery_status = models.CharField(
        verbose_name=_('discovery status'),
        max_length=50,
        choices=FileDiscoveryStatusChoices,
        default=FileDiscoveryStatusChoices.PENDING,
        editable=False,
    )
    discovery_error = models.TextField(
        verbose_name=_('discovery error'),
        blank=True,
        editable=False,
    )
    last_discovered_revision = models.ForeignKey(
        to='netbox_scripts.ScriptProjectRevision',
        verbose_name=_('last discovered revision'),
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='+',
        editable=False,
    )

    class Meta:
        app_label = 'netbox_scripts'
        ordering = ('project', 'source_path')
        verbose_name = _('script file')
        verbose_name_plural = _('script files')
        constraints = [
            models.UniqueConstraint(
                fields=('project', 'source_path'),
                name='unique_project_source_path',
            ),
        ]

    def __str__(self):
        return f'{self.project}: {self.source_path}'

    @cached_property
    def served_position(self):
        """The Project's current revision and this file's index in its manifest, each None when absent."""
        revision = self.project.current_revision
        if revision is None:
            return None, None
        return revision, next(
            (index for index, entry in enumerate(revision.manifest) if entry['path'] == self.source_path), None
        )

    def clean(self):
        """Canonicalize the source path, validate it declares an importable script file, and freeze identity."""
        super().clean()
        errors = {}

        try:
            self.source_path = normalize_source_path(self.source_path)
        except UnsafePathError as error:
            errors['source_path'] = str(error)

        if 'source_path' not in errors:
            try:
                source_path_to_dotted_name(self.source_path)
            except ValidationError as error:
                errors['source_path'] = error

        if 'source_path' not in errors and self.project_id:
            conflict = self._sibling_path_conflict()
            if conflict is not None:
                errors['source_path'] = conflict

        if self.last_discovered_revision_id and self.last_discovered_revision.project_id != self.project_id:
            errors['last_discovered_revision'] = _('The last discovered revision must belong to this project.')

        # Compared after canonicalization, so a re-spelling of the stored path is not a change.
        if not self._state.adding:
            original = (
                type(self)
                .objects.using(self._read_alias())
                .filter(pk=self.pk)
                .values('project_id', 'source_path')
                .first()
            )
            if original:
                if original['project_id'] != self.project_id:
                    errors['project'] = _('The project cannot be changed once the script file has been created.')
                if 'source_path' not in errors and original['source_path'] != self.source_path:
                    errors['source_path'] = _(
                        'The source path cannot be changed once the script file has been created.'
                    )

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        """Persist the declaration under its project's transaction-scoped source lock."""
        using = kwargs.get('using') or self._state.db or router.db_for_write(type(self), instance=self)
        with project_write_lock(self.project.storage_key, using=using):
            return self._save_declaration(*args, **kwargs)

    def _save_declaration(self, *args, **kwargs):
        """Persist a canonical importable path and refuse identity changes."""
        # Snapshot building reads rows straight from the ORM, so canonical form is an
        # at-rest invariant rather than a clean() nicety. QuerySet.update() bypasses this
        # and must supply canonical values itself.
        try:
            self.source_path = normalize_source_path(self.source_path)
        except UnsafePathError as error:
            raise ValidationError({'source_path': str(error)}) from error
        # Same reason: an unimportable path freezes into a snapshot activation can only reject.
        try:
            source_path_to_dotted_name(self.source_path)
        except ValidationError as error:
            raise ValidationError({'source_path': error}) from error
        # A collision is only introduced by a new row or a moved path, and the constraint
        # behind this one is case-sensitive, so it cannot catch the pair itself.
        update_fields = kwargs.get('update_fields')
        if (self._state.adding or update_fields is None or 'source_path' in update_fields) and self.project_id:
            conflict = self._sibling_path_conflict()
            if conflict is not None:
                raise ValidationError({'source_path': conflict})

        # clean() gives the identity fields friendly per-field errors on the form and REST
        # paths. This guard is the backstop for ORM writes that skip validation.
        if not self._state.adding:
            # The persisted row is read from the alias this save writes to. Reading it from
            # anywhere else compares the new value against a different database.
            using = kwargs.get('using') or self._state.db or router.db_for_write(type(self), instance=self)
            original = (
                type(self)
                .objects.using(using)
                # Locked, so a discovery result landing after this read is not restored over by
                # the save below. project_write_lock has the transaction this needs open.
                .select_for_update()
                .filter(pk=self.pk)
                .values('project_id', 'source_path', *DISCOVERED_SCRIPT_FILE_FIELDS)
                .first()
            )
            if original:
                errors = {}
                if original['project_id'] != self.project_id:
                    errors['project'] = _('The project cannot be changed once the script file has been created.')
                if original['source_path'] != self.source_path:
                    errors['source_path'] = _(
                        'The source path cannot be changed once the script file has been created.'
                    )
                if errors:
                    raise ValidationError(errors)
                # Written by validation, never by a stale edit form.
                if normalize_update_fields(kwargs) is None:
                    for name in DISCOVERED_SCRIPT_FILE_FIELDS:
                        setattr(self, name, original[name])
        super().save(*args, **kwargs)

    def get_discovery_status_color(self):
        """Return the badge color configured for this script file's discovery status."""
        return FileDiscoveryStatusChoices.colors.get(self.discovery_status)

    def _read_alias(self):
        """Return the alias this instance's persisted state should be read from."""
        return self._state.db or router.db_for_read(type(self), instance=self)

    @staticmethod
    def path_conflict(path, siblings):
        """Return why an importable path cannot be declared beside the sibling paths of its project, or None."""
        # Per node, because "Lib/deploy.py" against "lib/audit.py" collides in the directory.
        mine = case_insensitive_nodes(path)
        dotted = source_path_to_dotted_name(path)
        for other_path in siblings:
            for form, node in case_insensitive_nodes(other_path).items():
                if form in mine and mine[form] != node:
                    return _(
                        'This path collides with script file "{path}" of the same project, because "{mine}" and '
                        '"{theirs}" differ only in letter case.'
                    ).format(path=other_path, mine=mine[form], theirs=node)
            try:
                if source_path_to_dotted_name(other_path) == dotted:
                    return _(
                        'This path imports as "{name}", the same module name as "{path}" of the same project.'
                    ).format(name=dotted, path=other_path)
            except ValidationError:
                continue  # A sibling that cannot import claims no module name.
        return None

    def _sibling_path_conflict(self):
        """Return the error for a sibling declaration this path cannot coexist with, or None."""
        siblings = (
            type(self)
            .objects.using(self._read_alias())
            .filter(project=self.project_id)
            .exclude(pk=self.pk)
            .values_list('source_path', flat=True)
        )
        return self.path_conflict(self.source_path, siblings)
