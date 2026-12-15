import json
from unittest import mock
import pytest
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from tests import factories as f
from tests.integration.test_task_duplication import seed as task_seed
from taiga.projects.userstories.models import RolePoints, UserStory
from taiga.projects.userstories.duplication import duplicate_user_story
from taiga.projects.userstories.validators import DuplicateUserStoryValidator
from taiga.projects.epics.models import RelatedUserStory
from taiga.projects.history.services import make_key_from_model_object, get_history_queryset_by_model_instance

pytestmark = pytest.mark.django_db
FLAGS = ['points', 'status', 'tags', 'epics', 'assignees', 'watchers', 'description', 'comments', 'attachments', 'tasks']


def seed():
    task, task_attachment, users = task_seed()
    source = task.user_story
    project = source.project
    project.default_us_status = f.UserStoryStatusFactory(project=project, is_closed=False)
    project.save()
    source.status = f.UserStoryStatusFactory(project=project, is_closed=True)
    source.assigned_to = users[0]
    source.tags = ['story-tag']
    for value in [0, 3, 8, None]:
        role = f.RoleFactory(project=project, computable=True)
        points = f.PointsFactory(project=project, value=value)
        RolePoints.objects.update_or_create(user_story=source, role=role, defaults={'points': points})
    source.save()
    source.assigned_users.set(users)
    source.add_watcher(users[1])
    attachment = f.AttachmentFactory(project=project, content_type=ContentType.objects.get_for_model(UserStory), object_id=source.id)
    source.description = 'image: '+attachment.attached_file.url
    source.save()
    epic = f.create_epic(project=project)
    RelatedUserStory.objects.create(user_story=source, epic=epic)
    f.HistoryEntryFactory(project=project, key=make_key_from_model_object(source),
                          user={'pk': users[0].id}, diff={}, values={}, comment='Story comment')
    return source, task, attachment, epic, users


def options(**overrides):
    result = dict(subject='Story copy', **{'maintain_'+flag:True for flag in FLAGS})
    result.update(overrides)
    return result


@pytest.mark.parametrize('disabled', [None]+FLAGS)
def test_story_copy_and_each_option(disabled):
    source, task, attachment, epic, users = seed()
    result = duplicate_user_story(source, source.project.owner, options(**({'maintain_'+disabled:False} if disabled else {})))
    assert result.id != source.id and result.ref != source.ref
    assert result.subject == 'Story copy' and result.owner == source.project.owner
    assert result.milestone == source.milestone
    assert result.status == (source.project.default_us_status if disabled == 'status' else source.status)
    assert result.tags == ([] if disabled == 'tags' else source.tags)
    source_points = dict(source.role_points.values_list('role_id', 'points_id'))
    copied_points = dict(result.role_points.values_list('role_id', 'points_id'))
    if disabled == 'points':
        assert all(points_id == source.project.default_points_id for points_id in copied_points.values())
        assert copied_points != source_points
    else:
        assert copied_points == source_points
        assert result.get_total_points() == source.get_total_points()
    assert result.assigned_to == (None if disabled == 'assignees' else users[0])
    assert set(result.assigned_users.all()) == (set() if disabled == 'assignees' else set(users))
    assert list(result.get_watchers()) == ([] if disabled == 'watchers' else [users[1]])
    assert list(result.relateduserstory_set.values_list('epic_id',flat=True)) == ([] if disabled == 'epics' else [epic.id])
    assert bool(result.description) == (disabled != 'description')
    comments = get_history_queryset_by_model_instance(result).exclude(comment='')
    assert comments.count() == (0 if disabled == 'comments' else 1)
    assert result.attachments.count() == (0 if disabled == 'attachments' else 1)
    if disabled != 'attachments':
        copied = result.attachments.get()
        assert copied.attached_file.name != attachment.attached_file.name
        if disabled != 'description':
            assert copied.attached_file.url in result.description
            assert attachment.attached_file.url not in result.description
    assert result.tasks.count() == (0 if disabled == 'tasks' else 1)
    if disabled != 'tasks':
        child = result.tasks.get()
        assert child.id != task.id and child.subject == task.subject
        assert child.milestone == result.milestone
        assert child.status == source.project.default_task_status
        assert child.tags == task.tags
        assert child.assigned_to_id == task.assigned_to_id
        assert set(child.assigned_users.all()) == set(task.assigned_users.all())
        assert list(child.get_watchers()) == list(task.get_watchers())
        assert child.description == task.description
        assert child.attachments.count() == 0
        assert get_history_queryset_by_model_instance(child).exclude(comment='').count() == 0
    source.refresh_from_db()
    task.refresh_from_db()
    assert source.tasks.count() == 1 and task.user_story_id == source.id
    assert dict(source.role_points.values_list('role_id', 'points_id')) == source_points
    assert source.attachments.count() == 1 and source.relateduserstory_set.count() == 1


def test_atomic_failure_cleans_story_tasks_and_files():
    source, task, attachment, epic, users = seed()
    before_stories = UserStory.objects.count()
    before_tasks = task.__class__.objects.count()
    with mock.patch('taiga.projects.userstories.duplication.take_snapshot', side_effect=RuntimeError('fail')):
        with mock.patch.object(attachment.attached_file.storage, 'delete', wraps=attachment.attached_file.storage.delete) as delete:
            with pytest.raises(RuntimeError):
                duplicate_user_story(source, source.project.owner, options())
            assert delete.call_count == 1  # only the story attachment is copied
    assert UserStory.objects.count() == before_stories
    assert task.__class__.objects.count() == before_tasks


def test_defaults_and_api_permissions(client):
    source, task, attachment, epic, users = seed()
    validator = DuplicateUserStoryValidator(data={'subject':'Copy'})
    assert validator.is_valid(), validator.errors
    for flag in FLAGS:
        assert validator.data['maintain_'+flag] == (flag not in ['status','comments','attachments'])
    url = reverse('userstories-duplicate', args=[source.id])
    client.login(source.project.owner)
    response = client.json.post(url, json.dumps({'subject':'API copy'}))
    assert response.status_code == 201, response.content
    result = UserStory.objects.get(pk=response.json()['id'])
    assert result.status == source.project.default_us_status
    assert result.tasks.count() == 1 and result.relateduserstory_set.count() == 1
    assert not result.attachments.exists()
    assert not result.tasks.get().attachments.exists()
    for title in ['', ' ', 'x'*501]:
        assert client.json.post(url, json.dumps({'subject':title})).status_code == 400
    viewer = f.UserFactory()
    role = f.RoleFactory(project=source.project, permissions=['view_us'])
    member = f.MembershipFactory(project=source.project, role=role, user=viewer)
    client.login(viewer)
    assert client.json.post(url, json.dumps({'subject':'No permissions'})).status_code == 403
    role.permissions = ['view_us','add_us']
    role.save()
    assert client.json.post(url, json.dumps({'subject':'No task permission', 'maintain_epics':False})).status_code == 403
    assert client.json.post(url, json.dumps({'subject':'No epic permission', 'maintain_tasks':False})).status_code == 403
    data = {'subject':'Story only', 'maintain_tasks':False, 'maintain_epics':False}
    assert client.json.post(url, json.dumps(data)).status_code == 201


@pytest.mark.parametrize('backlog', [True, False])
def test_duplicate_location_moves_story_and_copied_tasks(client, backlog):
    source, task, attachment, epic, users = seed()
    destination = None if backlog else f.MilestoneFactory(project=source.project)
    client.login(source.project.owner)
    data = {'subject': 'Located copy', 'milestone_id': destination.id if destination else 0}
    response = client.json.post(reverse('userstories-duplicate', args=[source.id]), json.dumps(data))
    assert response.status_code == 201, response.content
    result = UserStory.objects.get(pk=response.json()['id'])
    assert result.milestone_id == (destination.id if destination else None)
    assert result.tasks.get().milestone_id == result.milestone_id
    source.refresh_from_db()
    task.refresh_from_db()
    assert source.milestone_id is not None
    assert task.milestone_id == source.milestone_id


def test_duplicate_location_must_be_in_source_project(client):
    source, task, attachment, epic, users = seed()
    client.login(source.project.owner)
    url = reverse('userstories-duplicate', args=[source.id])
    foreign = f.MilestoneFactory()
    before = UserStory.objects.count()
    assert client.json.post(url, json.dumps({'subject':'Invalid', 'milestone_id':foreign.id})).status_code == 404
    assert client.json.post(url, json.dumps({'subject':'Invalid', 'milestone_id':-1})).status_code == 400
    assert UserStory.objects.count() == before
