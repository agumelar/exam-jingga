"""Unit test indeks Hasil Ujian (/reports/results/), penghapusan batas 20 dropdown, dan filter status peserta."""
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.exam_engine.models import ExamSession
from apps.master_data.models import ClassRoom, Major, Student, Subject, Teacher, TeacherAssignment
from apps.schedules.models import Exam, Schedule

User = get_user_model()


@pytest.fixture
def results_env(db):
    major = Major.objects.create(code='RPL', name='Rekayasa Perangkat Lunak')
    cls11 = ClassRoom.objects.create(name='XI RPL 1', level=11, major=major)
    cls12 = ClassRoom.objects.create(name='XII RPL 1', level=12, major=major)
    subj = Subject.objects.create(name='Pemrograman Web')

    admin_user = User.objects.create_user(username='admin_res', password='x', role=Role.ADMIN)
    u_t1 = User.objects.create_user(username='guru_res1', password='x', role=Role.GURU)
    t1 = Teacher.objects.create(user=u_t1, full_name='Guru Pertama', role_level='guru')
    TeacherAssignment.objects.create(teacher=t1, subject=subj, class_room=cls12)

    u_t2 = User.objects.create_user(username='guru_res2', password='x', role=Role.GURU)
    t2 = Teacher.objects.create(user=u_t2, full_name='Guru Kedua', role_level='guru')
    TeacherAssignment.objects.create(teacher=t2, subject=subj, class_room=cls11)

    u_s1 = User.objects.create_user(username='242510101', password='x', role=Role.SISWA, nis='242510101')
    s1 = Student.objects.create(user=u_s1, nis='242510101', full_name='Adi Selesai', class_room=cls12, status='aktif')

    u_s2 = User.objects.create_user(username='242510102', password='x', role=Role.SISWA, nis='242510102')
    s2 = Student.objects.create(user=u_s2, nis='242510102', full_name='Budi Belum', class_room=cls12, status='aktif')

    now = timezone.now()

    # Buat paket tertua yang SUDAH memiliki nilai selesai
    oldest_exam = Exam.objects.create(
        teacher=t1,
        subject=subj,
        title='PAS Web Lama Selesai',
        exam_type='PAS',
        level=12,
        status='validated',
    )
    sch_old = Schedule.objects.create(
        exam=oldest_exam,
        class_room=cls12,
        teacher=t1,
        start_time=now - timedelta(hours=2),
        end_time=now + timedelta(hours=2),
    )
    ExamSession.objects.create(
        student=s1,
        schedule=sch_old,
        status='finished',
        score=88.0,
        finished_at=now,
    )

    # Buat 24 paket lebih baru yang masih kosong (total 25 paket -> dulu yang tertua terpotong oleh [:20])
    empty_exams = []
    for i in range(24):
        ex = Exam.objects.create(
            teacher=t2 if i % 2 else t1,
            subject=subj,
            title=f'PAS Kosong #{i + 1:02d}',
            exam_type='PAS',
            level=11 if i % 2 else 12,
            status='validated',
        )
        Schedule.objects.create(
            exam=ex,
            class_room=cls11 if i % 2 else cls12,
            teacher=ex.teacher,
            start_time=now + timedelta(hours=1),
            end_time=now + timedelta(hours=3),
        )
        empty_exams.append(ex)

    return {
        'admin_user': admin_user,
        'u_t1': u_t1,
        'u_s1': u_s1,
        'oldest_exam': oldest_exam,
        'newest_empty_exam': empty_exams[-1],
    }


@pytest.mark.django_db
def test_results_detail_dropdown_shows_all_exams_without_20_cap(client, results_env):
    client.force_login(results_env['admin_user'])
    resp = client.get(
        reverse('reports:exam_results_detail', kwargs={'exam_id': results_env['newest_empty_exam'].id})
    )
    assert resp.status_code == 200
    all_exams = resp.context['all_exams']
    assert len(all_exams) == 25
    # Paket yang sudah punya nilai tampil di paling atas
    assert all_exams[0].id == results_env['oldest_exam'].id
    assert all_exams[0].finished_count == 1
    assert '1 selesai' in resp.content.decode('utf-8')


@pytest.mark.django_db
def test_results_index_renders_directory_filters_and_rejects_bad_exam_id(client, results_env):
    client.force_login(results_env['admin_user'])

    # Malformed exam_id query param tetap 404
    assert client.get(reverse('reports:exam_results_list'), {'exam_id': 'bukan-uuid'}).status_code == 404

    # Default menampilkan paket yang sudah ada nilai
    resp_default = client.get(reverse('reports:exam_results_list'))
    assert resp_default.status_code == 200
    assert resp_default.context['selected_scope'] == 'with_results'
    assert [e.id for e in resp_default.context['exams']] == [results_env['oldest_exam'].id]
    assert 'PAS Web Lama Selesai' in resp_default.content.decode('utf-8')

    # scope=all menampilkan semua 25 paket; level=11 hanya paket kelas 11
    resp_all = client.get(reverse('reports:exam_results_list'), {'scope': 'all', 'level': '11'})
    assert resp_all.status_code == 200
    assert len(resp_all.context['exams']) == 12
    assert all(e.level == 11 for e in resp_all.context['exams'])

    # Pencarian q menyaring judul/mapel/kelas/guru
    resp_q = client.get(reverse('reports:exam_results_list'), {'scope': 'all', 'q': 'Kosong #05'})
    assert resp_q.status_code == 200
    assert len(resp_q.context['exams']) == 1
    assert resp_q.context['exams'][0].title == 'PAS Kosong #05'


@pytest.mark.django_db
def test_results_detail_status_filter_and_teacher_scoping(client, results_env):
    exam = results_env['oldest_exam']
    client.force_login(results_env['admin_user'])

    r_fin = client.get(reverse('reports:exam_results_detail', kwargs={'exam_id': exam.id}), {'status': 'finished'})
    assert r_fin.status_code == 200
    assert [p['full_name'] for p in r_fin.context['participants']] == ['Adi Selesai']
    # Kartu statistik tetap utuh untuk seluruh kelas (2 siswa, 1 selesai)
    assert r_fin.context['stats']['total'] == 2
    assert r_fin.context['stats']['completed'] == 1

    r_ns = client.get(reverse('reports:exam_results_detail', kwargs={'exam_id': exam.id}), {'status': 'not_started'})
    assert [p['full_name'] for p in r_ns.context['participants']] == ['Budi Belum']

    # Siswa diarahkan/ditolak, guru hanya melihat paket miliknya
    client.force_login(results_env['u_s1'])
    assert client.get(reverse('reports:exam_results_list')).status_code == 302

    client.force_login(results_env['u_t1'])
    r_teacher = client.get(reverse('reports:exam_results_list'), {'scope': 'all'})
    assert r_teacher.status_code == 200
    assert all(e.teacher.user_id == results_env['u_t1'].id for e in r_teacher.context['exams'])


@pytest.fixture
def joint_pas(db):
    """Seperti produksi: PAS satu jenjang dibuat Kurikulum, dipecah per kelompok guru, jadwal tanpa kelas."""
    subj = Subject.objects.create(name='Bahasa Inggris')
    kurikulum_user = User.objects.create_user(username='kurikulum_res', password='x', role=Role.ADMIN)
    creator = Teacher.objects.create(user=kurikulum_user, full_name='Kurikulum Jingga', role_level='guru')
    teachers, packages = {}, []
    for name in ('Dzul', 'Iman'):
        user = User.objects.create_user(username=f'guru_{name.lower()}', password='x', role=Role.GURU)
        teachers[name] = Teacher.objects.create(user=user, full_name=f'Guru {name}', role_level='guru')
    now = timezone.now()
    for name, classes in (('Dzul', ['12 RPL-1', '12 RPL-2']), ('Iman', ['12 TSM-1'])):
        for c in classes:
            cls = ClassRoom.objects.create(name=c, level=12)
            TeacherAssignment.objects.create(teacher=teachers[name], subject=subj, class_room=cls)
        exam = Exam.objects.create(teacher=creator, subject=subj, title='Penilaian Akhir Semester', exam_type='PAS',
                                   level=12, status='validated')
        Schedule.objects.create(exam=exam, class_room=None, teacher=teachers[name], start_time=now,
                                end_time=now + timedelta(hours=1))
        packages.append(exam)
    return {'admin': kurikulum_user, 'packages': packages}


@pytest.mark.django_db
def test_joint_packages_are_labelled_by_their_teachers_and_classes_not_the_creator(client, joint_pas):
    client.force_login(joint_pas['admin'])
    resp = client.get(reverse('reports:exam_results_list'), {'scope': 'all'})
    html = resp.content.decode('utf-8')
    labels = {e.id: (e.teacher_names, e.class_summary) for e in resp.context['exams']}
    dzul, iman = joint_pas['packages']
    assert labels[dzul.id] == ('Guru Dzul', '12 RPL-1, 12 RPL-2')
    assert labels[iman.id] == ('Guru Iman', '12 TSM-1')
    assert 'Guru Dzul' in html and 'Guru Iman' in html and 'Kurikulum Jingga' not in html

    assert [e.id for e in client.get(reverse('reports:exam_results_list'),
                                    {'scope': 'all', 'q': 'iman'}).context['exams']] == [iman.id]

    detail = client.get(reverse('reports:exam_results_detail', kwargs={'exam_id': dzul.id})).content.decode('utf-8')
    assert '(12 RPL-1, 12 RPL-2) · Guru Dzul' in detail
