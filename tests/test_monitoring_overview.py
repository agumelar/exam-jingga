"""Live Monitoring ringan: ringkasan semua paket hari ini dan daftar "Perlu tindakan" lintas paket (dicache
bersama beberapa detik), serta tabel detail per paket yang menjawab 304 bila tidak ada yang berubah."""
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.exam_engine.models import ExamSession

from .test_exam_engine_integrity import World

User = get_user_model()
OVERVIEW = 'reports:session_monitoring_overview'


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def admin(db):
    return User.objects.create_superuser(username='admin_pantau', email='p@x.id', password='x-Strong-1')


def _world_with_sessions(client):
    w = World('pantau', exam_type='PAS')
    students = [w.student(f'81{i:02d}') for i in range(5)]
    sessions = [w.start(client, s)[1] for s in students[:4]]
    now = timezone.now()
    ExamSession.objects.filter(pk=sessions[0].pk).update(status='locked', violation_count=3, last_seen_at=now)
    ExamSession.objects.filter(pk=sessions[1].pk).update(last_seen_at=now - timedelta(minutes=3))
    ExamSession.objects.filter(pk=sessions[2].pk).update(last_seen_at=now)
    ExamSession.objects.filter(pk=sessions[3].pk).update(status='finished', score=80, last_seen_at=now)
    client.logout()
    return w, students, sessions


@pytest.mark.django_db
def test_overview_counts_every_package_of_today(client, admin):
    w, _, _ = _world_with_sessions(client)
    client.force_login(admin)
    ctx = client.get(reverse(OVERVIEW)).context
    [pkg] = ctx['packages']
    assert pkg['exam_id'] == w.exam.id
    assert (pkg['expected'], pkg['active'], pkg['locked'], pkg['finished'], pkg['not_started']) == (5, 2, 1, 1, 1)


@pytest.mark.django_db
def test_attention_lists_locked_and_disconnected_students_only(client, admin):
    _, students, sessions = _world_with_sessions(client)
    client.force_login(admin)
    html = client.get(reverse(OVERVIEW)).content.decode()
    items = client.get(reverse(OVERVIEW)).context['attention']
    assert [(i['session_id'], i['reason']) for i in items] == [(sessions[0].id, 'locked'), (sessions[1].id, 'offline')]
    assert students[0].full_name in html and students[1].full_name in html
    assert students[2].full_name not in html and students[3].full_name not in html
    assert reverse('reports:session_unlock', args=[sessions[0].id]) in html


@pytest.mark.django_db
def test_overview_is_shared_from_cache_until_a_session_action(client, admin):
    w, students, sessions = _world_with_sessions(client)
    client.force_login(admin)
    client.get(reverse(OVERVIEW))
    ExamSession.objects.filter(pk=sessions[2].pk).update(status='locked', violation_count=3)
    assert client.get(reverse(OVERVIEW)).context['packages'][0]['locked'] == 1, 'masih dari cache'

    client.post(reverse('reports:session_unlock', args=[sessions[0].id]), {'reason': 'dibina'}, HTTP_HX_REQUEST='true')
    assert client.get(reverse(OVERVIEW)).context['packages'][0]['locked'] == 1, 'satu dibuka, satu baru terkunci'
    attention = client.get(reverse(OVERVIEW)).context['attention']
    assert sessions[2].id in [i['session_id'] for i in attention]


@pytest.mark.django_db
def test_overview_is_for_school_admins_only(client, db):
    guru = User.objects.create_user(username='guru_pantau', password='x-Strong-1', role=Role.GURU)
    client.force_login(guru)
    assert client.get(reverse(OVERVIEW)).status_code == 403


@pytest.mark.django_db
def test_monitoring_page_polls_overview_often_and_details_rarely(client, admin):
    _world_with_sessions(client)
    client.force_login(admin)
    html = client.get(reverse('reports:session_monitoring')).content.decode()
    assert reverse(OVERVIEW) in html
    assert "every 10s [document.visibilityState === 'visible' && document.activeElement?.id !== 'tindakan-search']" in html
    assert "every 30s [document.visibilityState === 'visible']" in html
    assert 'every 5s' not in html


@pytest.mark.django_db
def test_detail_table_answers_not_modified_when_nothing_changed(client, admin):
    w, _, sessions = _world_with_sessions(client)
    client.force_login(admin)
    url = reverse('reports:session_monitoring_table') + f'?schedule_id={w.schedule.id}&room_name=all&status=all&q='
    first = client.get(url, HTTP_HX_REQUEST='true')
    etag = first.headers['ETag']
    assert first.status_code == 200 and 'no-cache' in first.headers['Cache-Control']

    assert client.get(url, HTTP_HX_REQUEST='true', HTTP_IF_NONE_MATCH=etag).status_code == 304

    ExamSession.objects.filter(pk=sessions[2].pk).update(status='locked', violation_count=3)
    changed = client.get(url, HTTP_HX_REQUEST='true', HTTP_IF_NONE_MATCH=etag)
    assert changed.status_code == 200 and changed.headers['ETag'] != etag


@pytest.mark.django_db
def test_detail_table_accepts_the_weak_etag_nginx_sends_back(client, admin):
    # Nginx mengubah ETag menjadi W/"..." saat mengompres; browser mengirim balik bentuk itu
    w, _, _ = _world_with_sessions(client)
    client.force_login(admin)
    url = reverse('reports:session_monitoring_table') + f'?schedule_id={w.schedule.id}&room_name=all&status=all&q='
    etag = client.get(url, HTTP_HX_REQUEST='true').headers['ETag']
    assert client.get(url, HTTP_HX_REQUEST='true', HTTP_IF_NONE_MATCH='W/' + etag).status_code == 304


@pytest.mark.django_db
def test_attention_panel_has_a_search_box_that_survives_refresh(client, admin):
    _, students, sessions = _world_with_sessions(client)
    client.force_login(admin)
    html = client.get(reverse(OVERVIEW)).content.decode()
    assert 'id="tindakan-search"' in html and 'hx-preserve' in html
    assert 'type="search"' in html and 'Cari nama, NIS, atau kelas' in html
    locked = students[0]
    assert f'data-search="{locked.full_name.lower()} {locked.nis} {locked.class_room.name.lower()}' in html


@pytest.mark.django_db
def test_overview_does_not_refresh_while_the_search_box_is_in_use(client, admin):
    _world_with_sessions(client)
    client.force_login(admin)
    page = client.get(reverse('reports:session_monitoring')).content.decode()
    assert "document.activeElement?.id !== 'tindakan-search'" in page
    assert 'function filterTindakan()' in page
