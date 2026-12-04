import json
from unittest import mock

import pytest
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse

from tests import factories as f
from taiga.projects.tasks.models import Task
from taiga.projects.tasks.validators import DuplicateTaskValidator
from taiga.projects.tasks.duplication import duplicate_task
from taiga.projects.history.services import make_key_from_model_object, get_history_queryset_by_model_instance
from taiga.projects.attachments.services import generate_refresh_fragment

pytestmark = pytest.mark.django_db
FLAGS = ['status', 'tags', 'assignees', 'watchers', 'description', 'comments', 'attachments']


def seed():
    story = f.create_userstory()
    project = story.project
    f.MembershipFactory(project=project, user=project.owner, is_admin=True)
    default = f.TaskStatusFactory(project=project, is_closed=False)
    project.default_task_status = default
    project.save()
    status = f.TaskStatusFactory(project=project, is_closed=True)
    users = [f.UserFactory(), f.UserFactory()]
    for user in users:
        f.MembershipFactory(project=project, user=user)
    task = f.TaskFactory(project=project, user_story=story, milestone=story.milestone,
                         status=status, assigned_to=users[0], tags=['copy-me'])
    task.assigned_users.set(users)
    task.add_watcher(users[1])
    attachment = f.AttachmentFactory(project=project, content_type=ContentType.objects.get_for_model(Task),
                                    object_id=task.pk, from_comment=True, order=5)
    url = attachment.attached_file.url + '#' + generate_refresh_fragment(attachment)
    task.description = 'image: ' + url
    task.save()
    f.HistoryEntryFactory(project=project, diff={}, values={}, key=make_key_from_model_object(task),
                          user={'pk': users[0].id}, comment=url, comment_html='<img src="'+url+'">')
    f.HistoryEntryFactory(project=project, diff={}, values={}, key=make_key_from_model_object(task), user={'pk': None}, comment='deleted',
                          delete_comment_date=task.created_date)
    return task, attachment, users


def options(**overrides):
    data = dict(subject='Copy', **{'maintain_'+flag: True for flag in FLAGS})
    data.update(overrides)
    return data


@pytest.mark.parametrize('disabled', [None] + FLAGS)
def test_copy_flags_and_independent_data(disabled):
    source, attachment, users = seed()
    data = options(**({'maintain_'+disabled: False} if disabled else {}))
    result = duplicate_task(source, source.owner, data)
    assert result.pk != source.pk and result.ref != source.ref
    assert result.subject == 'Copy' and result.owner == source.owner
    assert result.user_story == source.user_story
    assert result.status_id == (source.project.default_task_status_id if disabled == 'status' else source.status_id)
    assert result.tags == ([] if disabled == 'tags' else source.tags)
    assert set(result.assigned_users.all()) == (set() if disabled == 'assignees' else set(users))
    assert result.assigned_to_id == (None if disabled == 'assignees' else users[0].id)
    assert list(result.get_watchers()) == ([] if disabled == 'watchers' else [users[1]])
    comments = get_history_queryset_by_model_instance(result).exclude(comment='')
    assert comments.count() == (0 if disabled == 'comments' else 1)
    assert result.attachments.count() == (0 if disabled == 'attachments' else 1)
    assert bool(result.description) == (disabled != 'description')
    if disabled != 'attachments':
        copied = result.attachments.get()
        assert copied.pk != attachment.pk
        assert copied.attached_file.name != attachment.attached_file.name
        with copied.attached_file.open('rb') as new_file, attachment.attached_file.open('rb') as old_file:
            assert new_file.read() == old_file.read()
        assert copied.order == 5 and copied.from_comment
        if disabled != 'description':
            assert copied.attached_file.url in result.description
            assert generate_refresh_fragment(copied) in result.description
            assert attachment.attached_file.url not in result.description
        if disabled != 'comments':
            assert copied.attached_file.url in comments.get().comment
            assert copied.attached_file.url in comments.get().comment_html
    source.refresh_from_db()
    assert source.assigned_to_id == users[0].id
    assert source.attachments.count() == 1


def test_destination_and_atomic_rollback():
    source, attachment, users = seed()
    destination = f.create_userstory(project=source.project, milestone=None)
    result = duplicate_task(source, source.owner, options(), destination)
    assert result.user_story == destination and result.milestone is None
    before = Task.objects.count()
    with mock.patch('taiga.projects.tasks.duplication.take_snapshot', side_effect=RuntimeError('fail')):
        with pytest.raises(RuntimeError):
            duplicate_task(source, source.owner, options())
    assert Task.objects.count() == before


def test_endpoint_validation_and_permissions(client):
    source, attachment, users = seed()
    url = reverse('tasks-duplicate', args=[source.pk])
    client.login(source.project.owner)
    result = client.json.post(url, json.dumps({'subject':'API copy'}))
    assert result.status_code == 201, result.content
    task = Task.objects.get(pk=result.json()['id'])
    assert task.user_story_id == source.user_story_id
    destination = f.create_userstory(project=source.project, milestone=None)
    data = {'subject': 'Minimal copy', 'user_story_id': destination.id,
            **{'maintain_'+flag: False for flag in FLAGS}}
    result = client.json.post(url, json.dumps(data))
    assert result.status_code == 201, result.content
    minimal = Task.objects.get(pk=result.json()['id'])
    assert minimal.user_story_id == destination.id and minimal.milestone_id is None
    assert not minimal.description and not minimal.tags and not minimal.assigned_to_id
    assert not minimal.assigned_users.exists() and not minimal.get_watchers().exists()
    assert not minimal.attachments.exists()
    assert not get_history_queryset_by_model_instance(minimal).exclude(comment='').exists()
    source.refresh_from_db()
    assert source.user_story_id != destination.id
    for subject in ['', ' ', 'x'*501]:
        assert client.json.post(url, json.dumps({'subject':subject})).status_code == 400
    outsider_story = f.create_userstory()
    assert client.json.post(url, json.dumps({'subject':'Wrong', 'user_story_id':outsider_story.pk})).status_code == 404
    viewer = f.UserFactory()
    role = f.RoleFactory(project=source.project, permissions=['view_tasks'])
    f.MembershipFactory(project=source.project, user=viewer, role=role)
    client.login(viewer)
    assert client.json.post(url, json.dumps({'subject':'No permission'})).status_code == 403
    client.logout()
    assert client.json.post(url, json.dumps({'subject':'Anonymous'})).status_code in [401,403,404]


def test_defaults_and_validation():
    validator = DuplicateTaskValidator(data={'subject':'Copy'})
    assert validator.is_valid(), validator.errors
    assert all(validator.data['maintain_'+flag] for flag in FLAGS)
