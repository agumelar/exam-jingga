"""Detail Live Monitoring per paket: pilihan jadwal hanya hari ini dengan label yang bisa dibedakan, otomatis memilih
yang sedang berlangsung, filter kelas, dan daftar siswa ringkas 50 per halaman dengan yang perlu tindakan di atas."""
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.urls import reverse
from django.utils import timezone

from apps.exam_engine.models import ExamSession
from apps.master_data.models import ClassRoom, TeacherAssignment
from apps.schedules.models import Schedule

from .test_exam_engine_integrity import World

User = get_user_model()
PAGE = reverse('reports:session_monitoring')
TABLE = reverse('reports:session_monitoring_table')


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


@pytest.fixture
def admin(db):
    return User.objects.create_superuser(username='admin_detail', email='d@x.id', password='x-Strong-1')


def _other_package(w, start, tag):
    """Paket lain dengan mapel sama, untuk jadwal hari lain atau jam lain."""
    exam = type(w.exam).objects.get(pk=w.exam.pk)
    exam.pk = None
    exam.title = f'PAS {tag}'
    exam.save()
    return Schedule.objects.create(exam=exam, class_room=w.cls, teacher=w.teacher, start_time=start,
                                   end_time=start + timedelta(minutes=90), token='TKN123')


@pytest.mark.django_db
def test_schedule_picker_lists_only_today_with_distinguishable_labels(client, admin):
    w = World('pilih', exam_type='PAS')
    besok = _other_package(w, timezone.now() + timedelta(days=1), 'besok')
    client.force_login(admin)
    res = client.get(PAGE)
    ids = {s.id for s in res.context['schedules']}
    assert w.schedule.id in ids and besok.id not in ids
    html = res.content.decode()
    start = timezone.localtime(w.schedule.start_time).strftime('%H.%M')
    assert f'{start}' in html and 'Mapel pilih' in html and 'Kelas 10' in html and 'Guru pilih' in html


@pytest.mark.django_db
def test_default_selection_is_the_running_package_not_the_latest_one(client, admin):
    w = World('jalan', exam_type='PAS')
    _other_package(w, timezone.now() + timedelta(hours=3), 'nanti')
    client.force_login(admin)
    assert client.get(PAGE).context['selected_schedule'].id == w.schedule.id


@pytest.mark.django_db
def test_other_day_can_be_opened_by_date(client, admin):
    w = World('tanggal', exam_type='PAS')
    besok = _other_package(w, timezone.now() + timedelta(days=1), 'besok')
    client.force_login(admin)
    day = timezone.localtime(besok.start_time).date().isoformat()
    res = client.get(PAGE, {'date': day})
    assert {s.id for s in res.context['schedules']} == {besok.id}
    assert res.context['selected_schedule'].id == besok.id


@pytest.mark.django_db
def test_class_filter_is_offered_and_applied(client, admin):
    w = World('kelas', exam_type='PAS')
    TeacherAssignment.objects.create(teacher=w.teacher, subject=w.subject, class_room=w.other_cls)
    Schedule.objects.create(exam=w.exam, class_room=w.other_cls, teacher=w.teacher, start_time=w.schedule.start_time,
                            end_time=w.schedule.end_time, token='TKN123')
    w.student('9001')
    w.student('9002', cls=w.other_cls)
    client.force_login(admin)
    html = client.get(PAGE, {'schedule_id': w.schedule.id}).content.decode()
    assert 'name="class_id"' in html and w.other_cls.name in html
    rows = client.get(TABLE, {'schedule_id': w.schedule.id, 'class_id': w.other_cls.id}, HTTP_HX_REQUEST='true').context['participants']
    assert [r['student'].nis for r in rows] == ['9002']


def _many_students(client, w, n=60):
    students = [w.student(f'95{i:03d}') for i in range(n)]
    now = timezone.now()
    first = w.start(client, students[10])[1]
    ExamSession.objects.filter(pk=first.pk).update(status='finished', score=90, last_seen_at=now)
    locked = w.start(client, students[55])[1]
    ExamSession.objects.filter(pk=locked.pk).update(status='locked', violation_count=3, last_seen_at=now)
    client.logout()
    return students


@pytest.mark.django_db
def test_participants_are_paged_by_fifty_with_locked_first(client, admin):
    w = World('halaman', exam_type='PAS')
    students = _many_students(client, w)
    client.force_login(admin)
    page1 = client.get(TABLE, {'schedule_id': w.schedule.id}, HTTP_HX_REQUEST='true')
    rows = page1.context['participants']
    assert len(rows) == 50
    assert rows[0]['student'].id == students[55].id
    assert page1.context['locked_count'] == 1 and page1.context['total_count'] == 60
    html = page1.content.decode()
    assert 'name="page" value="1"' in html and 'Halaman 1 dari 2' in html
    assert 'Menampilkan 1–50 dari 60 siswa' in html

    page2 = client.get(TABLE, {'schedule_id': w.schedule.id, 'page': 2}, HTTP_HX_REQUEST='true')
    rows2 = page2.context['participants']
    assert len(rows2) == 10
    assert rows2[-1]['student'].id == students[10].id, 'yang sudah selesai paling bawah'
    assert page2.headers['ETag'] != page1.headers['ETag']


@pytest.mark.django_db
def test_changing_a_filter_goes_back_to_page_one(client, admin):
    w = World('reset', exam_type='PAS')
    _many_students(client, w)
    client.force_login(admin)
    res = client.get(TABLE, {'schedule_id': w.schedule.id, 'page': 2, 'status': 'all'},
                     HTTP_HX_REQUEST='true', HTTP_HX_TRIGGER='filter-form')
    assert res.context['page'] == 1


@pytest.mark.django_db
def test_rows_are_compact_not_cards(client, admin):
    w = World('ringkas', exam_type='PAS')
    _many_students(client, w)
    client.force_login(admin)
    html = client.get(TABLE, {'schedule_id': w.schedule.id}, HTTP_HX_REQUEST='true').content.decode()
    assert 'Nama Peserta' not in html
    assert len(html.encode()) < 80_000, "50 baris ringkas (dengan foto) jauh di bawah ~520 KB versi kartu"
