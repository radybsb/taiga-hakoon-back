"""Duplicate a story and optional children as independent records."""
import copy

from django.db import transaction
from taiga.projects.epics.models import RelatedUserStory
from taiga.projects.history.services import take_snapshot
from taiga.projects.tasks.duplication import copy_content, duplicate_task
from taiga.projects.milestones.models import Milestone
from .models import RolePoints, UserStory


def duplicate_user_story(source, user, options):
    files = []
    try:
        with transaction.atomic():
            milestone = source.milestone
            if options.get('milestone_id') is not None:
                milestone = Milestone.objects.get(pk=options['milestone_id'], project=source.project) if options['milestone_id'] else None
            status = source.status if options['maintain_status'] else source.project.default_us_status
            story = UserStory.objects.create(
                project=source.project, owner=user, subject=options['subject'].strip(),
                milestone=milestone, swimlane=source.swimlane, status=status,
                description=source.description if options['maintain_description'] else '',
                tags=copy.deepcopy(source.tags) if options['maintain_tags'] else [],
                assigned_to=source.assigned_to if options['maintain_assignees'] else None,
            )
            if options.get('maintain_points', True):
                # Preserve each role's estimate, including zero/unestimated
                # values, rather than reconstructing points from their total.
                for role_id, points_id in source.role_points.values_list('role_id', 'points_id'):
                    RolePoints.objects.update_or_create(
                        user_story=story, role_id=role_id, defaults={'points_id': points_id},
                    )
            if options['maintain_assignees']:
                story.assigned_users.set(source.assigned_users.all())
            copy_content(source, story, options, files)
            if options['maintain_epics']:
                RelatedUserStory.objects.bulk_create([
                    RelatedUserStory(user_story=story, epic=link.epic)
                    for link in source.relateduserstory_set.select_related('epic').order_by('order', 'id')
                ])
            if options['maintain_tasks']:
                for task in source.tasks.select_related('project', 'status', 'user_story', 'milestone').order_by('us_order', 'id'):
                    # Story keep flags apply to the story. Its child copies
                    # always preserve these four fields and start fresh otherwise.
                    task_options = {
                        'subject': task.subject,
                        'maintain_status': False,
                        'maintain_tags': True,
                        'maintain_assignees': True,
                        'maintain_watchers': True,
                        'maintain_description': True,
                        'maintain_comments': False,
                        'maintain_attachments': False,
                    }
                    duplicate_task(task, user, task_options, destination=story, copied_files=files)
            # Child creation can advance the automatic workflow. Honor the
            # explicitly selected status once the complete copy exists.
            story.refresh_from_db()
            if story.status_id != getattr(status, 'id', None):
                story.status = status
                story.save(update_fields=['status', 'modified_date'])
            take_snapshot(story, user=user)
            return story
    except Exception:
        for storage, name in files:
            storage.delete(name)
        raise
