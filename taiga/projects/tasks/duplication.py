"""Create independent task copies without altering their source."""
import copy
import os

from django.contrib.contenttypes.models import ContentType
from django.core.files import File
from django.db import transaction

from taiga.projects.attachments.models import Attachment
from taiga.projects.attachments.services import generate_refresh_fragment
from taiga.projects.history.choices import HistoryType
from taiga.projects.history.models import HistoryEntry
from taiga.projects.history.services import (
    get_history_queryset_by_model_instance, make_key_from_model_object, take_snapshot,
)
from taiga.projects.notifications.models import Watched
from .models import Task


def duplicate_task(source, user, options, destination=None, copied_files=None):
    files = [] if copied_files is None else copied_files
    try:
        with transaction.atomic():
            story = destination if destination is not None else source.user_story
            task = Task.objects.create(
                project=source.project, owner=user, subject=options['subject'].strip(),
                user_story=story, milestone=story.milestone if story else source.milestone,
                status=source.status if options['maintain_status'] else source.project.default_task_status,
                tags=copy.deepcopy(source.tags) if options['maintain_tags'] else [],
                description=source.description if options['maintain_description'] else '',
                assigned_to=source.assigned_to if options['maintain_assignees'] else None,
            )
            if options['maintain_assignees']:
                task.assigned_users.set(source.assigned_users.all())
            copy_content(source, task, options, files)
            # Record the new task, without replaying old edits or notifications.
            take_snapshot(task, user=user)
            return task
    except Exception:
        # Database rollback cannot roll back storage writes.
        if copied_files is None:
            for storage, name in files:
                storage.delete(name)
        raise


def copy_content(source, task, options, files):
    content_type = ContentType.objects.get_for_model(task)
    if options['maintain_watchers']:
        Watched.objects.bulk_create([
            Watched(content_type=content_type, object_id=task.id,
                    project=task.project, user=watcher)
            for watcher in source.get_watchers()
        ])
    replacements = []
    if options['maintain_attachments']:
        for attachment in source.attachments.all():
            duplicate = Attachment(
                owner=attachment.owner, project=task.project,
                content_type=content_type, object_id=task.id,
                name=attachment.name, size=attachment.size,
                description=attachment.description, order=attachment.order,
                is_deprecated=attachment.is_deprecated, from_comment=attachment.from_comment,
            )
            if attachment.attached_file:
                with attachment.attached_file.open('rb') as original:
                    duplicate.attached_file.save(os.path.basename(attachment.attached_file.name), File(original), save=False)
                files.append((duplicate.attached_file.storage, duplicate.attached_file.name))
            duplicate.save()
            if attachment.attached_file:
                replacements.append((
                    attachment.attached_file.url + '#' + generate_refresh_fragment(attachment),
                    duplicate.attached_file.url + '#' + generate_refresh_fragment(duplicate),
                ))
                replacements.append((attachment.attached_file.url, duplicate.attached_file.url))

    def rewrite(text):
        for old, new in replacements:
            text = text.replace(old, new)
        return text

    if options['maintain_description'] and replacements:
        task.description = rewrite(task.description)
        task.save(update_fields=['description', 'modified_date'])
    if options['maintain_comments']:
        entries = get_history_queryset_by_model_instance(source).exclude(comment='').filter(
            delete_comment_date__isnull=True, is_hidden=False,
        )
        HistoryEntry.objects.bulk_create([
            HistoryEntry(
                project=task.project, key=make_key_from_model_object(task),
                type=HistoryType.change, user=entry.user, created_at=entry.created_at,
                diff={}, values={}, values_diff_cache={},
                comment=rewrite(entry.comment), comment_html=rewrite(entry.comment_html),
            ) for entry in entries
        ])
