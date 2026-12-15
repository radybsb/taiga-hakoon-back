"""Comment deletion is restricted to its author on every work-item history."""
import pytest
from django.contrib.auth.models import AnonymousUser
from django.urls import reverse
from types import SimpleNamespace

from tests import factories as f
from taiga.projects.history.services import make_key_from_model_object
from taiga.projects.history.permissions import IsCommentOwner

pytestmark = pytest.mark.django_db
KINDS = [('epic','EpicFactory'), ('userstory','UserStoryFactory'),
         ('task','TaskFactory'), ('issue','IssueFactory'), ('wiki','WikiPageFactory')]


@pytest.mark.parametrize('kind,factory', KINDS)
@pytest.mark.parametrize('actor', ['author','member','admin','superuser','anonymous'])
def test_only_comment_author_can_delete(client, kind, factory, actor):
    author = f.UserFactory()
    admin = f.UserFactory()
    member = f.UserFactory()
    superuser = f.UserFactory(is_superuser=True)
    project = f.ProjectFactory(owner=admin, is_private=False, anon_permissions=['view_project'], public_permissions=['view_project'])
    for user, is_admin in [(author,False),(member,False),(admin,True)]:
        f.MembershipFactory(project=project, user=user, is_admin=is_admin,
                            role__project=project, role__permissions=['view_project','modify_project'])
    item = getattr(f, factory)(project=project, owner=author)
    entry = f.HistoryEntryFactory(project=project, key=make_key_from_model_object(item),
                                  user={'pk':author.pk,'name':author.full_name},
                                  comment='Original comment', diff={}, values={})
    user = {'author':author,'member':member,'admin':admin,'superuser':superuser,'anonymous':None}[actor]
    if user:
        client.login(user)
    url = reverse(kind+'-history-delete-comment', args=[item.pk])+'?id='+entry.id
    result = client.json.post(url)
    entry.refresh_from_db()
    assert entry.comment == 'Original comment'
    if actor == 'author':
        assert result.status_code == 200, result.content
        assert entry.delete_comment_date is not None
        assert entry.delete_comment_user['pk'] == author.pk
    else:
        assert result.status_code in ([401,403] if actor == 'anonymous' else [403]), result.content
        assert entry.delete_comment_date is None
        assert entry.delete_comment_user is None


@pytest.mark.parametrize('kind,factory', KINDS)
def test_system_comment_has_no_deletable_human_owner(client, kind, factory):
    user = f.UserFactory(is_superuser=True)
    project = f.ProjectFactory(owner=user)
    item = getattr(f, factory)(project=project, owner=user)
    entry = f.HistoryEntryFactory(project=project, key=make_key_from_model_object(item),
                                  user={'pk':None,'name':'System'}, comment='System comment', diff={}, values={})
    client.login(user)
    result = client.json.post(reverse(kind+'-history-delete-comment', args=[item.pk])+'?id='+entry.id)
    assert result.status_code == 403
    entry.refresh_from_db()
    assert entry.delete_comment_date is None
    assert not IsCommentOwner().check_permissions(SimpleNamespace(user=AnonymousUser()), None, entry)
