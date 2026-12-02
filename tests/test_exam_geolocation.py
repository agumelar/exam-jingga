"""Unit test fitur pembatasan lokasi sekolah (geolokasi ON/OFF, radius Haversine, akurasi GPS, dan IP/CIDR sekolah)."""
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.core.models import SchoolSetting
from apps.exam_engine.models import ExamSession
from apps.master_data.models import ClassRoom, Major, Student, Subject, Teacher, TeacherAssignment
from apps.questions.models import Question
from apps.schedules.models import Exam, ExamQuestion, Schedule

User = get_user_model()

# Koordinat titik pusat SMKN 1 Rongga untuk uji coba
SCHOOL_LAT = -6.993812
SCHOOL_LNG = 107.224105


@pytest.fixture
def geo_env(db):
    major = Major.objects.create(code='RPL', name='Rekayasa Perangkat Lunak')
    classroom = ClassRoom.objects.create(name='XI RPL 1', level=11, major=major)
    subject = Subject.objects.create(name='Basis Data')

    admin_user = User.objects.create_user(username='admin_geo', password='x', role=Role.ADMIN)
    teacher_user = User.objects.create_user(username='guru_geo', password='x', role=Role.GURU)
    teacher = Teacher.objects.create(user=teacher_user, full_name='Guru Basis Data', role_level='guru')
    TeacherAssignment.objects.create(teacher=teacher, subject=subject, class_room=classroom)

    student_user = User.objects.create_user(
        username='252610001',
        password='x',
        role=Role.SISWA,
        nis='252610001',
        full_name='Siti Geolocation',
    )
    student = Student.objects.create(
        user=student_user,
        nis='252610001',
        full_name='Siti Geolocation',
        class_room=classroom,
        major=major,
        status='aktif',
    )

    q1 = Question.objects.create(
        subject=subject,
        created_by=teacher,
        level=11,
        question_text='Apa kepanjangan SQL?',
        option_a='Structured Query Language',
        option_b='Simple Query List',
        option_c='Standard Question Logic',
        option_d='Sequential Query Layer',
        option_e='System Query Language',
        correct_answer='A',
    )

    now = timezone.now()

    exam_pas = Exam.objects.create(
        teacher=teacher,
        subject=subject,
        title='PAS Basis Data',
        exam_type='PAS',
        duration=60,
        target_question_count=1,
        level=11,
        status='validated',
        token='PAS123',
    )
    ExamQuestion.objects.create(exam=exam_pas, question=q1, order_number=1)
    sch_pas = Schedule.objects.create(
        exam=exam_pas,
        class_room=classroom,
        teacher=teacher,
        start_time=now - timedelta(minutes=10),
        end_time=now + timedelta(hours=2),
        token='PAS123',
        session_no=1,
    )

    exam_uh = Exam.objects.create(
        teacher=teacher,
        subject=subject,
        title='UH Normalisasi',
        exam_type='UH',
        duration=45,
        target_question_count=1,
        level=11,
        status='validated',
        token='UH1234',
    )
    ExamQuestion.objects.create(exam=exam_uh, question=q1, order_number=1)
    sch_uh = Schedule.objects.create(
        exam=exam_uh,
        class_room=classroom,
        teacher=teacher,
        start_time=now - timedelta(minutes=10),
        end_time=now + timedelta(hours=2),
        token='UH1234',
        session_no=1,
    )

    settings = SchoolSetting.get_settings()
    settings.school_name = 'SMK NEGERI 1 RONGGA'
    settings.geo_mode = 'off'
    settings.school_latitude = SCHOOL_LAT
    settings.school_longitude = SCHOOL_LNG
    settings.school_radius_meters = 150
    settings.geo_max_accuracy_meters = 250
    settings.school_allowed_ips = ''
    settings.save()

    return {
        'admin_user': admin_user,
        'student': student,
        'student_user': student_user,
        'sch_pas': sch_pas,
        'sch_uh': sch_uh,
        'settings': settings,
    }


@pytest.mark.django_db
def test_geo_mode_off_allows_entry_without_coordinates(client, geo_env):
    client.force_login(geo_env['student_user'])
    resp = client.post(
        reverse('exam_engine:confirm_token'),
        {'schedule_id': str(geo_env['sch_pas'].id), 'token': 'PAS123'},
        HTTP_HX_REQUEST='true',
    )
    assert resp.status_code == 200
    assert 'HX-Redirect' in resp
    session = ExamSession.objects.get(student=geo_env['student'], schedule=geo_env['sch_pas'])
    assert session.start_location_method == ''
    assert session.start_distance_m is None


@pytest.mark.django_db
def test_geo_mode_official_only_guards_official_exams_not_uh(client, geo_env):
    s = geo_env['settings']
    s.geo_mode = 'official'
    s.save()

    client.force_login(geo_env['student_user'])

    # UH tetap boleh tanpa GPS ketika mode 'official'
    resp_uh = client.post(
        reverse('exam_engine:confirm_token'),
        {'schedule_id': str(geo_env['sch_uh'].id), 'token': 'UH1234'},
        HTTP_HX_REQUEST='true',
    )
    assert resp_uh.status_code == 200
    assert 'HX-Redirect' in resp_uh

    # PAS wajib GPS ketika mode 'official'
    resp_pas = client.post(
        reverse('exam_engine:confirm_token'),
        {'schedule_id': str(geo_env['sch_pas'].id), 'token': 'PAS123'},
        HTTP_HX_REQUEST='true',
    )
    assert resp_pas.status_code == 200
    assert 'HX-Redirect' not in resp_pas
    assert 'Lokasi GPS wajib diaktifkan' in resp_pas.content.decode('utf-8')
    assert not ExamSession.objects.filter(student=geo_env['student'], schedule=geo_env['sch_pas']).exists()


@pytest.mark.django_db
def test_geo_mode_all_requires_location_for_uh_and_logs_audit(client, geo_env):
    s = geo_env['settings']
    s.geo_mode = 'all'
    s.save()

    client.force_login(geo_env['student_user'])

    # Tanpa GPS ditolak untuk UH
    resp_block = client.post(
        reverse('exam_engine:confirm_token'),
        {'schedule_id': str(geo_env['sch_uh'].id), 'token': 'UH1234'},
        HTTP_HX_REQUEST='true',
    )
    assert 'HX-Redirect' not in resp_block
    assert not ExamSession.objects.filter(student=geo_env['student'], schedule=geo_env['sch_uh']).exists()

    # Dalam radius (~35 meter dari titik sekolah) -> lolos & catat audit
    resp_ok = client.post(
        reverse('exam_engine:confirm_token'),
        {
            'schedule_id': str(geo_env['sch_uh'].id),
            'token': 'UH1234',
            'geo_lat': str(SCHOOL_LAT + 0.0003),
            'geo_lng': str(SCHOOL_LNG),
            'geo_accuracy': '18',
        },
        HTTP_HX_REQUEST='true',
    )
    assert resp_ok.status_code == 200
    assert 'HX-Redirect' in resp_ok
    sess = ExamSession.objects.get(student=geo_env['student'], schedule=geo_env['sch_uh'])
    assert sess.start_location_method == 'gps'
    assert sess.start_distance_m is not None and sess.start_distance_m < 150
    assert sess.start_accuracy_m == 18.0
    assert sess.start_latitude == pytest.approx(SCHOOL_LAT + 0.0003, abs=1e-6)


@pytest.mark.django_db
def test_geo_rejects_outside_radius_and_poor_accuracy(client, geo_env):
    s = geo_env['settings']
    s.geo_mode = 'official'
    s.save()

    client.force_login(geo_env['student_user'])

    # Akurasi buruk (400 m > batas 250 m)
    resp_acc = client.post(
        reverse('exam_engine:confirm_token'),
        {
            'schedule_id': str(geo_env['sch_pas'].id),
            'token': 'PAS123',
            'geo_lat': str(SCHOOL_LAT),
            'geo_lng': str(SCHOOL_LNG),
            'geo_accuracy': '400',
        },
        HTTP_HX_REQUEST='true',
    )
    assert 'HX-Redirect' not in resp_acc
    assert 'Akurasi GPS terlalu rendah' in resp_acc.content.decode('utf-8')

    # Di luar radius (~550 meter dari sekolah > 150 m)
    resp_far = client.post(
        reverse('exam_engine:confirm_token'),
        {
            'schedule_id': str(geo_env['sch_pas'].id),
            'token': 'PAS123',
            'geo_lat': str(SCHOOL_LAT + 0.005),
            'geo_lng': str(SCHOOL_LNG),
            'geo_accuracy': '15',
        },
        HTTP_HX_REQUEST='true',
    )
    assert 'HX-Redirect' not in resp_far
    body_far = resp_far.content.decode('utf-8')
    assert 'Lokasi Anda sekitar' in body_far
    assert 'maksimal 150 m' in body_far
    assert not ExamSession.objects.filter(student=geo_env['student'], schedule=geo_env['sch_pas']).exists()


@pytest.mark.django_db
def test_geo_allows_school_ip_or_cidr_without_gps(client, geo_env):
    s = geo_env['settings']
    s.geo_mode = 'official'
    s.school_allowed_ips = '103.50.10.25\n192.168.50.0/24'
    s.save()

    client.force_login(geo_env['student_user'])

    # IP lab sekolah di subnet CIDR lolos tanpa geo_lat/geo_lng
    resp_ip = client.post(
        reverse('exam_engine:confirm_token'),
        {'schedule_id': str(geo_env['sch_pas'].id), 'token': 'PAS123'},
        HTTP_HX_REQUEST='true',
        HTTP_X_FORWARDED_FOR='192.168.50.42, 10.0.0.1',
    )
    assert resp_ip.status_code == 200
    assert 'HX-Redirect' in resp_ip
    sess = ExamSession.objects.get(student=geo_env['student'], schedule=geo_env['sch_pas'])
    assert sess.start_location_method == 'ip'
    assert sess.start_distance_m is None


@pytest.mark.django_db
def test_settings_view_requires_coordinates_before_enabling_geo_mode(client, geo_env):
    s = geo_env['settings']
    s.geo_mode = 'off'
    s.school_latitude = None
    s.school_longitude = None
    s.save()

    client.force_login(geo_env['admin_user'])

    # Coba aktifkan tanpa koordinat -> geo_mode tetap 'off'
    resp_bad = client.post(
        reverse('reports:settings'),
        {
            'school_name': 'SMK NEGERI 1 RONGGA',
            'kkm': '75',
            'geo_mode': 'official',
            'school_latitude': '',
            'school_longitude': '',
            'school_radius_meters': '150',
            'geo_max_accuracy_meters': '250',
            'school_allowed_ips': '',
        },
    )
    assert resp_bad.status_code == 302
    s.refresh_from_db()
    assert s.geo_mode == 'off'

    # Isi koordinat valid -> berhasil aktif & tersimpan
    resp_ok = client.post(
        reverse('reports:settings'),
        {
            'school_name': 'SMK NEGERI 1 RONGGA',
            'kkm': '75',
            'geo_mode': 'official',
            'school_latitude': str(SCHOOL_LAT),
            'school_longitude': str(SCHOOL_LNG),
            'school_radius_meters': '200',
            'geo_max_accuracy_meters': '300',
            'school_allowed_ips': '192.168.10.0/24',
        },
    )
    assert resp_ok.status_code == 302
    s.refresh_from_db()
    assert s.geo_mode == 'official'
    assert s.school_latitude == pytest.approx(SCHOOL_LAT, abs=1e-6)
    assert s.school_longitude == pytest.approx(SCHOOL_LNG, abs=1e-6)
    assert s.school_radius_meters == 200
    assert s.geo_max_accuracy_meters == 300
    assert s.school_allowed_ips == '192.168.10.0/24'
