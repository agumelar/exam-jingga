"""Unit test sinkronisasi pas foto siswa (ETag/401/5xx/null) dan keamanan akses RBAC."""
import logging
import uuid
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.master_data.models import ClassRoom, Major, Student, Teacher, TeacherAssignment
from apps.master_data.services.student_photos import (
    resolve_photo_file,
    save_photo_bytes,
    sync_student_photos,
)
from apps.reports.models import StudentLogistic
from apps.schedules.models import Exam, Schedule

User = get_user_model()

FAKE_JPEG = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9'
FAKE_JPEG_V2 = b'\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x02UPDATED\xff\xd9'


def _mock_response(status_code=200, content=FAKE_JPEG, content_type='image/jpeg', etag=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    headers = {}
    if content_type:
        headers['Content-Type'] = content_type
    if etag:
        headers['ETag'] = etag
    resp.headers = headers
    return resp


@pytest.fixture
def photo_env(settings, tmp_path, db):
    photos_dir = tmp_path / 'private_student_photos'
    settings.PRIVATE_STUDENT_PHOTOS_DIR = photos_dir

    major = Major.objects.create(code='PPLG', name='Pengembangan Perangkat Lunak dan Gim')
    cls_a = ClassRoom.objects.create(name='XI PPLG 1', level=11, major=major)
    cls_b = ClassRoom.objects.create(name='XII TKJ 1', level=12, major=major)

    u_admin = User.objects.create_user(username='admin_foto', password='x', role=Role.ADMIN)
    u_teacher = User.objects.create_user(username='guru_foto', password='x', role=Role.GURU)
    teacher = Teacher.objects.create(user=u_teacher, full_name='Guru Pengampu', email='guru_foto@smkn1rongga.sch.id')
    TeacherAssignment.objects.create(teacher=teacher, class_room=cls_a, subject_name='Produktif')

    u_s1 = User.objects.create_user(username='242510001', password='x', role=Role.SISWA, nis='242510001')
    s1 = Student.objects.create(user=u_s1, nis='242510001', full_name='Alya Putri', class_room=cls_a, status='aktif')

    u_s2 = User.objects.create_user(username='242510002', password='x', role=Role.SISWA, nis='242510002')
    s2 = Student.objects.create(user=u_s2, nis='242510002', full_name='Budi Santoso', class_room=cls_b, status='aktif')

    return {
        'photos_dir': photos_dir,
        'cls_a': cls_a,
        'cls_b': cls_b,
        'admin': u_admin,
        'teacher_user': u_teacher,
        'teacher': teacher,
        's1': s1,
        'u_s1': u_s1,
        's2': s2,
        'u_s2': u_s2,
    }


@pytest.mark.django_db
def test_sync_downloads_new_photo_and_skips_when_etag_unchanged(photo_env):
    s1 = photo_env['s1']
    remote_id = str(uuid.uuid4())
    raw_students = [{
        'id': remote_id,
        'nis': s1.nis,
        'photo': {'updatedAt': '2026-12-01T12:04:11.000Z', 'etag': '"60e6b41e0d7c0bc3"'},
    }]

    with patch('apps.master_data.services.student_photos.requests.get') as mock_get:
        mock_get.return_value = _mock_response(200, FAKE_JPEG, 'image/jpeg', '"60e6b41e0d7c0bc3"')
        stats = sync_student_photos(
            raw_students,
            base_url='https://data.smkn1rongga.sch.id/v1',
            token_provider=lambda: 'tok-initial',
            initial_token='tok-initial',
            sleep_fn=lambda _: None,
        )

    assert stats == {'downloaded': 1, 'skipped': 0, 'deleted': 0, 'failed': 0}
    assert mock_get.call_count == 1
    assert mock_get.call_args.args[0] == f'https://data.smkn1rongga.sch.id/v1/students/{remote_id}/photo'

    s1.refresh_from_db()
    assert s1.photo_path == f'{remote_id}.jpg'
    assert s1.photo_etag == '"60e6b41e0d7c0bc3"'
    assert s1.photo_content_type == 'image/jpeg'
    assert s1.photo_updated_at is not None
    saved = resolve_photo_file(s1.photo_path)
    assert saved is not None and saved.read_bytes() == FAKE_JPEG

    # Sinkron kedua dengan ETag sama -> tidak boleh ada request foto lagi
    with patch('apps.master_data.services.student_photos.requests.get') as mock_get_2:
        stats_2 = sync_student_photos(
            raw_students,
            base_url='https://data.smkn1rongga.sch.id/v1',
            token_provider=lambda: 'tok-initial',
            initial_token='tok-initial',
            sleep_fn=lambda _: None,
        )

    assert stats_2 == {'downloaded': 0, 'skipped': 1, 'deleted': 0, 'failed': 0}
    assert mock_get_2.call_count == 0


@pytest.mark.django_db
def test_sync_redownloads_when_etag_changes(photo_env):
    s1 = photo_env['s1']
    remote_id = str(uuid.uuid4())
    save_photo_bytes(f'{remote_id}.jpg', FAKE_JPEG)
    Student.objects.filter(pk=s1.pk).update(
        photo_path=f'{remote_id}.jpg',
        photo_etag='"old-etag"',
        photo_content_type='image/jpeg',
    )

    raw_students = [{
        'id': remote_id,
        'nis': s1.nis,
        'photo': {'updatedAt': '2026-12-01T13:00:00.000Z', 'etag': '"new-etag"'},
    }]

    with patch('apps.master_data.services.student_photos.requests.get') as mock_get:
        mock_get.return_value = _mock_response(200, FAKE_JPEG_V2, 'image/jpeg', '"new-etag"')
        stats = sync_student_photos(
            raw_students,
            base_url='https://data.smkn1rongga.sch.id/v1',
            token_provider=lambda: 'tok-1',
            initial_token='tok-1',
            sleep_fn=lambda _: None,
        )

    assert stats == {'downloaded': 1, 'skipped': 0, 'deleted': 0, 'failed': 0}
    assert mock_get.call_args.kwargs['headers']['If-None-Match'] == '"old-etag"'
    s1.refresh_from_db()
    assert s1.photo_etag == '"new-etag"'
    assert resolve_photo_file(s1.photo_path).read_bytes() == FAKE_JPEG_V2


@pytest.mark.django_db
def test_sync_deletes_local_photo_when_remote_is_null(photo_env):
    s1 = photo_env['s1']
    remote_id = str(uuid.uuid4())
    save_photo_bytes(f'{remote_id}.jpg', FAKE_JPEG)
    Student.objects.filter(pk=s1.pk).update(
        photo_path=f'{remote_id}.jpg',
        photo_etag='"etag-del"',
        photo_content_type='image/jpeg',
        photo_updated_at=timezone.now(),
    )

    with patch('apps.master_data.services.student_photos.requests.get') as mock_get:
        stats = sync_student_photos(
            [{'id': remote_id, 'nis': s1.nis, 'photo': None}],
            base_url='https://data.smkn1rongga.sch.id/v1',
            token_provider=lambda: 'tok-1',
            initial_token='tok-1',
        )

    assert stats == {'downloaded': 0, 'skipped': 0, 'deleted': 1, 'failed': 0}
    assert mock_get.call_count == 0
    s1.refresh_from_db()
    assert s1.photo_path == ''
    assert s1.photo_etag == ''
    assert s1.photo_updated_at is None
    assert resolve_photo_file(f'{remote_id}.jpg') is None


@pytest.mark.django_db
def test_sync_refreshes_token_on_401_and_does_not_log_secrets(photo_env, caplog):
    s1 = photo_env['s1']
    remote_id = str(uuid.uuid4())
    secret_old = 'SUPER_SECRET_EXPIRED_TOKEN_123'
    secret_new = 'SUPER_SECRET_FRESH_TOKEN_456'
    token_calls = []

    def provider():
        token_calls.append(1)
        return secret_new

    with caplog.at_level(logging.DEBUG, logger='apps.master_data.services.student_photos'):
        with patch('apps.master_data.services.student_photos.requests.get') as mock_get:
            mock_get.side_effect = [
                _mock_response(401, b''),
                _mock_response(200, FAKE_JPEG, 'image/jpeg', '"etag-401"'),
            ]
            stats = sync_student_photos(
                [{'id': remote_id, 'nis': s1.nis, 'photo': {'etag': '"etag-401"'}}],
                base_url='https://data.smkn1rongga.sch.id/v1',
                token_provider=provider,
                initial_token=secret_old,
                sleep_fn=lambda _: None,
            )

    assert stats == {'downloaded': 1, 'skipped': 0, 'deleted': 0, 'failed': 0}
    assert len(token_calls) == 1
    assert mock_get.call_args_list[0].kwargs['headers']['Authorization'] == f'Bearer {secret_old}'
    assert mock_get.call_args_list[1].kwargs['headers']['Authorization'] == f'Bearer {secret_new}'
    assert secret_old not in caplog.text
    assert secret_new not in caplog.text
    assert 'JFIF' not in caplog.text


@pytest.mark.django_db
def test_sync_retries_5xx_with_backoff_and_handles_404_and_304(photo_env):
    s1, s2 = photo_env['s1'], photo_env['s2']
    id1, id2 = str(uuid.uuid4()), str(uuid.uuid4())
    sleeps = []

    # 503 lalu 200 untuk s1
    with patch('apps.master_data.services.student_photos.requests.get') as mock_get:
        mock_get.side_effect = [
            _mock_response(503, b''),
            _mock_response(200, FAKE_JPEG, 'image/jpeg', '"etag-retry"'),
        ]
        stats = sync_student_photos(
            [{'id': id1, 'nis': s1.nis, 'photo': {'etag': '"etag-retry"'}}],
            base_url='https://data.smkn1rongga.sch.id/v1',
            token_provider=lambda: 'tok',
            initial_token='tok',
            backoff_base=0.25,
            sleep_fn=sleeps.append,
        )
    assert stats['downloaded'] == 1
    assert sleeps == [0.25]

    # 304 untuk s1 saat etag lokal berbeda string tapi server bilang 304
    with patch('apps.master_data.services.student_photos.requests.get') as mock_get:
        mock_get.return_value = _mock_response(304, b'', etag='"etag-304"')
        stats_304 = sync_student_photos(
            [{'id': id1, 'nis': s1.nis, 'photo': {'etag': '"etag-304"'}}],
            base_url='https://data.smkn1rongga.sch.id/v1',
            token_provider=lambda: 'tok',
            initial_token='tok',
            sleep_fn=lambda _: None,
        )
    assert stats_304 == {'downloaded': 0, 'skipped': 1, 'deleted': 0, 'failed': 0}

    # 404 untuk s2 yang belum punya foto -> skipped tanpa error
    with patch('apps.master_data.services.student_photos.requests.get') as mock_get:
        mock_get.return_value = _mock_response(404, b'')
        stats_404 = sync_student_photos(
            [{'id': id2, 'nis': s2.nis, 'photo': {'etag': '"ghost"'}}],
            base_url='https://data.smkn1rongga.sch.id/v1',
            token_provider=lambda: 'tok',
            initial_token='tok',
            sleep_fn=lambda _: None,
        )
    assert stats_404 == {'downloaded': 0, 'skipped': 1, 'deleted': 0, 'failed': 0}


@pytest.mark.django_db
def test_student_photo_endpoint_rbac_etag_and_headers(client, photo_env):
    s1, s2 = photo_env['s1'], photo_env['s2']
    filename = f'{uuid.uuid4()}.jpg'
    save_photo_bytes(filename, FAKE_JPEG)
    Student.objects.filter(pk=s1.pk).update(
        photo_path=filename,
        photo_etag='"abc12345"',
        photo_content_type='image/jpeg',
        photo_updated_at=timezone.now(),
    )
    s1.refresh_from_db()
    url = reverse('master_data:student_photo', kwargs={'student_id': s1.id})
    url2 = reverse('master_data:student_photo', kwargs={'student_id': s2.id})

    # 1. Tanpa login -> 302 redirect ke login (tidak bocor gambar)
    resp = client.get(url)
    assert resp.status_code == 302

    # 2. Siswa lain -> 403 Forbidden
    client.force_login(photo_env['u_s2'])
    resp = client.get(url)
    assert resp.status_code == 403

    # 3. Siswa pemilik foto -> 200 + header privat + ETag
    client.force_login(photo_env['u_s1'])
    resp = client.get(url)
    assert resp.status_code == 200
    assert resp['Content-Type'] == 'image/jpeg'
    assert 'private' in resp['Cache-Control']
    assert resp['X-Content-Type-Options'] == 'nosniff'
    assert resp['ETag'] == '"abc12345"'
    assert b''.join(resp.streaming_content) == FAKE_JPEG

    # 3b. Strong & Weak ETag (Nginx) -> 304 Not Modified
    resp_304 = client.get(url, HTTP_IF_NONE_MATCH='"abc12345"')
    assert resp_304.status_code == 304
    resp_weak = client.get(url, HTTP_IF_NONE_MATCH='W/"abc12345"')
    assert resp_weak.status_code == 304

    # 4. Guru pengampu kelas s1 -> 200; untuk s2 (bukan kelasnya) -> 403
    filename2 = f'{uuid.uuid4()}.jpg'
    save_photo_bytes(filename2, FAKE_JPEG_V2)
    Student.objects.filter(pk=s2.pk).update(
        photo_path=filename2,
        photo_etag='"def67890"',
        photo_content_type='image/jpeg',
    )
    client.force_login(photo_env['teacher_user'])
    assert client.get(url).status_code == 200
    assert client.get(url2).status_code == 403

    # 5. Admin -> 200 untuk semua siswa
    client.force_login(photo_env['admin'])
    assert client.get(url).status_code == 200
    assert client.get(url2).status_code == 200

    # 6. Path traversal ditolak -> 404
    Student.objects.filter(pk=s2.pk).update(photo_path='../secret.jpg')
    assert client.get(url2).status_code == 404


@pytest.mark.django_db
def test_ui_pages_render_photo_and_initials_fallback(client, photo_env):
    s1, s2 = photo_env['s1'], photo_env['s2']
    filename = f'{uuid.uuid4()}.jpg'
    save_photo_bytes(filename, FAKE_JPEG)
    Student.objects.filter(pk=s1.pk).update(
        photo_path=filename,
        photo_etag='"uietag1"',
        photo_content_type='image/jpeg',
    )
    s1.refresh_from_db()

    StudentLogistic.objects.create(student=s1, room_name='Ruang 01', session_name='Sesi 1')
    StudentLogistic.objects.create(student=s2, room_name='Ruang 01', session_name='Sesi 1')

    exam = Exam.objects.create(title='PAS Produktif', exam_type='PAS', status='validated', level=11)
    sch = Schedule.objects.create(
        exam=exam,
        class_room=photo_env['cls_a'],
        start_time=timezone.now(),
        end_time=timezone.now() + timezone.timedelta(hours=2),
    )

    # 1. Dashboard siswa berfoto -> tampil img photo_url
    client.force_login(photo_env['u_s1'])
    dash1 = client.get('/student/dashboard/').content.decode()
    assert s1.photo_url in dash1

    # 2. Dashboard siswa tanpa foto -> tampil inisial fallback (BS), tanpa url foto
    client.force_login(photo_env['u_s2'])
    dash2 = client.get('/student/dashboard/').content.decode()
    assert f'/students/{s2.id}/photo/' not in dash2
    assert 'BS' in dash2

    # 3. Halaman Data Siswa, Kartu Peserta, dan Monitoring (sebagai admin)
    client.force_login(photo_env['admin'])
    students_html = client.get('/data-siswa/').content.decode()
    assert s1.photo_url in students_html
    assert 'BS' in students_html

    cards_html = client.get('/exam-cards/').content.decode()
    assert s1.photo_url in cards_html
    assert 'FOTO 3X4' in cards_html

    mon_url = f"{reverse('reports:session_monitoring_table')}?schedule_id={sch.id}"
    mon_html = client.get(mon_url).content.decode()
    assert s1.photo_url in mon_html
