"""Paket PAS satu mapel-jenjang dipecah per kelompok guru. Guru yang mengajar di beberapa kelompok cukup memilih
soal sekali: pilihannya ikut dipakai di paket kelompok lain yang ia ikuti (keputusan sekolah 2 Des 2026: soal
guru yang sama selalu sama untuk semua kelasnya)."""
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.master_data.models import ClassRoom, Subject, Teacher, TeacherAssignment
from apps.questions.models import Question
from apps.schedules import lifecycle
from apps.schedules.lifecycle import Actor
from apps.schedules.models import Exam, ExamQuestion, Schedule

User = get_user_model()


def _guru(name):
    user = User.objects.create_user(username=name, email=f'{name}@x.id', role=Role.GURU, password='pw')
    return user, Teacher.objects.create(user=user, full_name=f'Guru {name}', email=user.email)


def _question(subject, author, i):
    return Question.objects.create(subject=subject, level=11, created_by=author, question_text=f'Soal {author.full_name} {i}',
                                   option_a='a', option_b='b', option_c='c', option_d='d', option_e='e', correct_answer='A')


@pytest.fixture
def rpl(db):
    """Dua kelompok kelas: A = RPL-1/2 (Suhendar, Diman), B = RPL-3/4 (Suhendar, Lucky)."""
    subject = Subject.objects.create(name='Konsentrasi Keahlian RPL')
    users = {n: _guru(n) for n in ('suhendar', 'diman', 'lucky')}
    t = {n: users[n][1] for n in users}
    classes = {n: ClassRoom.objects.create(name=f'11 RPL-{n}', level=11) for n in (1, 2, 3, 4)}
    for c in (1, 2):
        for g in ('suhendar', 'diman'):
            TeacherAssignment.objects.create(teacher=t[g], subject=subject, class_room=classes[c])
    for c in (3, 4):
        for g in ('suhendar', 'lucky'):
            TeacherAssignment.objects.create(teacher=t[g], subject=subject, class_room=classes[c])
    start = timezone.now() + timedelta(days=6)

    def package(members):
        exam = Exam.objects.create(subject=subject, title='Penilaian Akhir Semester', exam_type='PAS', level=11,
                                   target_question_count=4, status='pending_selection', token='5TSMWD', start_time=start)
        for g in members:
            Schedule.objects.create(exam=exam, teacher=t[g], start_time=start, end_time=start + timedelta(minutes=90),
                                    token='5TSMWD', teacher_quota=2)
        return exam

    return {'subject': subject, 'users': users, 't': t, 'A': package(['suhendar', 'diman']),
            'B': package(['suhendar', 'lucky'])}


def _actor(rpl, name):
    user, teacher = rpl['users'][name]
    return Actor(user=user, teacher=teacher)


def _ids(exam, teacher):
    return set(ExamQuestion.objects.filter(exam=exam, question__created_by=teacher).values_list('question_id', flat=True))


@pytest.mark.django_db
def test_teacher_in_both_groups_selects_once_for_both_packages(rpl):
    q = _question(rpl['subject'], rpl['t']['suhendar'], 1)
    assert lifecycle.toggle_question(rpl['A'].id, q, _actor(rpl, 'suhendar')) is True
    assert _ids(rpl['B'], rpl['t']['suhendar']) == {q.id}

    assert lifecycle.toggle_question(rpl['A'].id, q, _actor(rpl, 'suhendar')) is False
    assert _ids(rpl['B'], rpl['t']['suhendar']) == set()


@pytest.mark.django_db
def test_teacher_in_one_group_only_changes_that_package(rpl):
    q = _question(rpl['subject'], rpl['t']['diman'], 1)
    lifecycle.toggle_question(rpl['A'].id, q, _actor(rpl, 'diman'))
    assert _ids(rpl['A'], rpl['t']['diman']) == {q.id}
    assert not ExamQuestion.objects.filter(exam=rpl['B']).exists()


@pytest.mark.django_db
def test_submitted_package_is_left_alone(rpl):
    Exam.objects.filter(pk=rpl['B'].pk).update(status='waiting_validation')
    q = _question(rpl['subject'], rpl['t']['suhendar'], 1)
    lifecycle.toggle_question(rpl['A'].id, q, _actor(rpl, 'suhendar'))
    assert _ids(rpl['B'], rpl['t']['suhendar']) == set()


@pytest.mark.django_db
def test_full_quota_in_the_other_package_is_not_exceeded(rpl):
    suhendar = rpl['t']['suhendar']
    for i in (1, 2):
        ExamQuestion.objects.create(exam=rpl['B'], question=_question(rpl['subject'], suhendar, 10 + i), order_number=i)
    q = _question(rpl['subject'], suhendar, 1)
    assert lifecycle.toggle_question(rpl['A'].id, q, _actor(rpl, 'suhendar')) is True
    assert len(_ids(rpl['B'], suhendar)) == 2 and q.id not in _ids(rpl['B'], suhendar)


@pytest.mark.django_db
def test_admin_choosing_for_a_teacher_also_mirrors(rpl):
    admin = User.objects.create_user(username='kurikulum_sync', role=Role.ADMIN, password='pw')
    q = _question(rpl['subject'], rpl['t']['suhendar'], 1)
    lifecycle.toggle_question(rpl['B'].id, q, Actor(user=admin))
    assert _ids(rpl['A'], rpl['t']['suhendar']) == {q.id}


@pytest.mark.django_db
def test_daily_quiz_is_never_mirrored(rpl):
    Exam.objects.filter(pk__in=[rpl['A'].pk, rpl['B'].pk]).update(exam_type='UH')
    q = _question(rpl['subject'], rpl['t']['suhendar'], 1)
    lifecycle.toggle_question(rpl['A'].id, q, _actor(rpl, 'suhendar'))
    assert _ids(rpl['B'], rpl['t']['suhendar']) == set()


@pytest.mark.django_db
def test_cards_show_the_real_classes_and_package_number(client, rpl):
    user, _ = rpl['users']['suhendar']
    client.force_login(user)
    html = client.get(reverse('schedules:list'), {'date_filter': 'Semua'}).content.decode()
    assert '11 RPL-1, 11 RPL-2' in html and '11 RPL-3, 11 RPL-4' in html
    assert 'Paket 1 dari 2' in html and 'Paket 2 dari 2' in html
    assert 'Semua Kelas 11' not in html


@pytest.mark.django_db
def test_sibling_completed_by_the_mirror_is_submitted_for_verification(rpl):
    # Kasus 4 Des: guru terakhir memilih di paket 1; paket 2 jadi lengkap lewat salinan otomatis tanpa ada yang
    # menekan Simpan di paket 2, sehingga tombol Verifikasi tidak pernah muncul untuk Kurikulum.
    t = rpl['t']
    for i in (1, 2):
        ExamQuestion.objects.create(exam=rpl['B'], question=_question(rpl['subject'], t['lucky'], i), order_number=i)
    ExamQuestion.objects.create(exam=rpl['B'], question=_question(rpl['subject'], t['suhendar'], 9), order_number=7)
    last = _question(rpl['subject'], t['suhendar'], 10)
    lifecycle.toggle_question(rpl['A'].id, last, _actor(rpl, 'suhendar'))

    rpl['A'].refresh_from_db(); rpl['B'].refresh_from_db()
    assert rpl['B'].status == 'waiting_validation'
    assert list(rpl['B'].exam_questions.order_by('order_number').values_list('order_number', flat=True)) == [1, 2, 3, 4]
    assert rpl['A'].status == 'pending_selection', 'paket 1 belum lengkap (Diman belum memilih)'


@pytest.mark.django_db
def test_incomplete_sibling_stays_in_selection(rpl):
    q = _question(rpl['subject'], rpl['t']['suhendar'], 1)
    lifecycle.toggle_question(rpl['A'].id, q, _actor(rpl, 'suhendar'))
    rpl['B'].refresh_from_db()
    assert rpl['B'].status == 'pending_selection'
