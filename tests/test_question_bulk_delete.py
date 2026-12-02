"""Unit test hapus massal butir soal di Bank Soal (/bank-soal/)."""
import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse

from apps.accounts.models import Role
from apps.master_data.models import ClassRoom, Major, Subject, Teacher, TeacherAssignment
from apps.questions.models import Question
from apps.schedules.models import Exam, ExamQuestion

User = get_user_model()


def _make_question(subject, teacher, text, level=11):
    return Question.objects.create(
        subject=subject,
        created_by=teacher,
        level=level,
        question_text=text,
        option_a='A',
        option_b='B',
        option_c='C',
        option_d='D',
        option_e='E',
        correct_answer='A',
    )


@pytest.fixture
def bulk_env(db):
    major = Major.objects.create(code='RPL', name='RPL')
    cls = ClassRoom.objects.create(name='XI RPL 1', level=11, major=major)
    subj = Subject.objects.create(name='Pemrograman Web')

    admin_user = User.objects.create_user(username='admin_q', password='x', role=Role.ADMIN)
    u_t1 = User.objects.create_user(username='guru1_q', password='x', role=Role.GURU)
    t1 = Teacher.objects.create(user=u_t1, full_name='Guru Satu', role_level='guru')
    TeacherAssignment.objects.create(teacher=t1, subject=subj, class_room=cls)

    u_t2 = User.objects.create_user(username='guru2_q', password='x', role=Role.GURU)
    t2 = Teacher.objects.create(user=u_t2, full_name='Guru Dua', role_level='guru')
    TeacherAssignment.objects.create(teacher=t2, subject=subj, class_room=cls)

    q1 = _make_question(subj, t1, 'Soal bebas 1 milik Guru Satu')
    q2 = _make_question(subj, t1, 'Soal bebas 2 milik Guru Satu')
    q_used = _make_question(subj, t1, 'Soal terpakai di paket ujian')
    q_other = _make_question(subj, t2, 'Soal milik Guru Dua')

    exam = Exam.objects.create(
        teacher=t1,
        subject=subj,
        title='PAS Web',
        exam_type='PAS',
        level=11,
        status='pending_selection',
    )
    ExamQuestion.objects.create(exam=exam, question=q_used, order_number=1)

    return {
        'admin_user': admin_user,
        'u_t1': u_t1,
        'u_t2': u_t2,
        't1': t1,
        't2': t2,
        'q1': q1,
        'q2': q2,
        'q_used': q_used,
        'q_other': q_other,
    }


@pytest.mark.django_db
def test_bank_soal_shows_used_badge_and_select_all_checkbox(client, bulk_env):
    client.force_login(bulk_env['u_t1'])
    resp = client.get(reverse('questions:bank_soal'))
    assert resp.status_code == 200
    html = resp.content.decode('utf-8')

    assert 'Pilih semua di halaman ini' in html
    assert 'Dipakai di Ujian' in html
    assert f'value="{bulk_env["q1"].id}"' in html
    assert f'value="{bulk_env["q_used"].id}"' not in html


@pytest.mark.django_db
def test_admin_bulk_delete_selected_questions(client, bulk_env):
    client.force_login(bulk_env['admin_user'])
    resp = client.post(
        reverse('questions:bulk_delete'),
        {
            'is_htmx': '1',
            'question_ids': [str(bulk_env['q1'].id), str(bulk_env['q2'].id)],
        },
        HTTP_HX_REQUEST='true',
    )
    assert resp.status_code == 200
    assert '2 butir soal berhasil dihapus.' in resp.content.decode('utf-8')
    assert not Question.objects.filter(pk=bulk_env['q1'].id).exists()
    assert not Question.objects.filter(pk=bulk_env['q2'].id).exists()
    assert Question.objects.filter(pk=bulk_env['q_other'].id).exists()


@pytest.mark.django_db
def test_teacher_bulk_delete_skips_used_and_never_deletes_other_teachers(client, bulk_env):
    client.force_login(bulk_env['u_t1'])
    resp = client.post(
        reverse('questions:bulk_delete'),
        {
            'is_htmx': '1',
            'question_ids': [
                str(bulk_env['q1'].id),
                str(bulk_env['q_used'].id),
                str(bulk_env['q_other'].id),
            ],
        },
        HTTP_HX_REQUEST='true',
    )
    assert resp.status_code == 200
    body = resp.content.decode('utf-8')
    assert '1 butir soal berhasil dihapus' in body
    assert '1 dilewati karena sedang dipakai di paket ujian' in body

    assert not Question.objects.filter(pk=bulk_env['q1'].id).exists()
    assert Question.objects.filter(pk=bulk_env['q_used'].id).exists()
    assert Question.objects.filter(pk=bulk_env['q_other'].id).exists()


@pytest.mark.django_db
def test_bulk_delete_empty_selection_refused(client, bulk_env):
    client.force_login(bulk_env['admin_user'])
    resp = client.post(
        reverse('questions:bulk_delete'),
        {'is_htmx': '1'},
        HTTP_HX_REQUEST='true',
    )
    assert resp.status_code == 400
    assert Question.objects.count() == 4
