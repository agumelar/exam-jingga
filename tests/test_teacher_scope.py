"""Paket kolaboratif (beberapa guru dalam satu paket): hasil dan analisis per guru berdasarkan soal buatannya."""
import io
from datetime import timedelta

import openpyxl
import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.exam_engine.models import ExamSession, StudentAnswer
from apps.master_data.models import ClassRoom, Student, Subject, Teacher, TeacherAssignment
from apps.questions.models import Question
from apps.reports.question_scope import resolve_question_scope
from apps.schedules.models import Exam, ExamQuestion, Schedule

User = get_user_model()


@pytest.fixture
def world(db):
    cls = ClassRoom.objects.create(name='X TS 1', level=10)
    subject = Subject.objects.create(name='DDPK TS')

    def guru(name):
        u = User.objects.create_user(username=f'guru_{name}', role=Role.GURU)
        t = Teacher.objects.create(user=u, full_name=f'Guru {name}', email=f'{name}@x.id')
        TeacherAssignment.objects.create(teacher=t, subject=subject, class_room=cls)
        return t

    agung, devia = guru('agung'), guru('devia')
    exam = Exam.objects.create(teacher=agung, subject=subject, title='PAS TS', exam_type='PAS', level=10,
                               status='validated', target_question_count=4)
    now = timezone.now()
    sch_a = Schedule.objects.create(exam=exam, class_room=cls, teacher=agung, teacher_quota=2, token='TSTS01',
                                    start_time=now - timedelta(hours=1), end_time=now + timedelta(hours=1))
    Schedule.objects.create(exam=exam, class_room=cls, teacher=devia, teacher_quota=2, token='TSTS02',
                            start_time=now - timedelta(hours=1), end_time=now + timedelta(hours=1))

    def soal(author, key, text):
        return Question.objects.create(subject=subject, level=10, created_by=author, question_text=text,
                                       option_a='a', option_b='b', option_c='c', option_d='d', option_e='e',
                                       correct_answer=key)

    # Urutan paket berselang-seling: a1, d1, a2, d2
    a1, d1, a2, d2 = soal(agung, 'A', 'Soal Agung 1'), soal(devia, 'B', 'Soal Devia 1'), \
        soal(agung, 'C', 'Soal Agung 2'), soal(devia, 'D', 'Soal Devia 2')
    for n, q in enumerate([a1, d1, a2, d2], start=1):
        ExamQuestion.objects.create(exam=exam, question=q, order_number=n)

    def siswa(nis):
        u = User.objects.create_user(username=nis, nis=nis, role=Role.SISWA)
        return Student.objects.create(user=u, nis=nis, full_name=f'Siswa {nis}', class_room=cls)

    s1, s2 = siswa('ts1'), siswa('ts2')
    # s1: Agung 2/2, Devia 1/2 (nilai paket 75); s2: Agung 0/2, Devia 2/2 (nilai paket 50)
    _finish(sch_a, s1, [(a1, 'A'), (d1, 'A'), (a2, 'C'), (d2, 'D')], 75.0)
    _finish(sch_a, s2, [(a1, 'B'), (d1, 'B'), (a2, 'B'), (d2, 'D')], 50.0)
    admin = User.objects.create_user(username='admin_ts', role=Role.ADMIN)
    return locals()


def _finish(sch, student, answers, score):
    sess = ExamSession.objects.create(student=student, schedule=sch, status='finished', score=score,
                                      finished_at=timezone.now())
    for n, (q, choice) in enumerate(answers, start=1):
        a = StudentAnswer.objects.create(session=sess, question=q, chosen_answer=choice, order_number=n)
        a.evaluate_correctness()
        a.save()
    return sess


def _results(client, world, user, **params):
    client.force_login(user)
    return client.get(reverse('reports:exam_results_detail', args=[world['exam'].id]), params)


def _row(res, nis):
    return next(p for p in res.context['participants'] if p['nis'] == nis)


@pytest.mark.django_db
def test_teacher_scope_is_own_questions_in_package_order(world):
    scope = resolve_question_scope(world['exam'], world['agung'].user)
    assert scope.teacher == world['agung']
    assert scope.question_ids == [world['a1'].id, world['a2'].id]


@pytest.mark.django_db
def test_admin_sees_all_unless_a_teacher_is_picked(world):
    assert resolve_question_scope(world['exam'], world['admin']).question_ids is None
    picked = resolve_question_scope(world['exam'], world['admin'], str(world['devia'].id))
    assert picked.question_ids == [world['d1'].id, world['d2'].id]
    assert [t.id for t in picked.teachers] == sorted([world['agung'].id, world['devia'].id],
                                                     key=lambda i: Teacher.objects.get(id=i).full_name)


@pytest.mark.django_db
def test_teacher_cannot_pick_another_teacher(world):
    scope = resolve_question_scope(world['exam'], world['agung'].user, str(world['devia'].id))
    assert scope.teacher == world['agung']


@pytest.mark.django_db
def test_single_teacher_package_is_not_scoped(world):
    Schedule.objects.filter(teacher=world['devia']).delete()
    assert resolve_question_scope(world['exam'], world['agung'].user).question_ids is None


@pytest.mark.django_db
def test_rekap_for_teacher_scores_own_questions(client, world):
    res = _results(client, world, world['agung'].user)

    s1, s2 = _row(res, 'ts1'), _row(res, 'ts2')
    assert (s1['correct_count'], s1['wrong_count'], s1['score']) == (2, 0, 100.0)
    assert (s2['correct_count'], s2['score']) == (0, 0.0)
    assert res.context['stats']['avg'] == 50.0


@pytest.mark.django_db
def test_rekap_for_admin_uses_package_score_or_picked_teacher(client, world):
    assert _row(_results(client, world, world['admin']), 'ts1')['score'] == 75.0
    assert _row(_results(client, world, world['admin'], guru=str(world['devia'].id)), 'ts1')['score'] == 50.0


@pytest.mark.django_db
def test_analysis_for_teacher_only_own_questions_ranked_by_own_score(client, world):
    res = _results(client, world, world['devia'].user)

    items = res.context['analysis']
    assert [(i['no'], i['package_no']) for i in items] == [(1, 2), (2, 4)]
    # Peringkat memakai nilai bagian Devia: s2 (2/2) atas, s1 (1/2) bawah. Soal d1: s2 benar, s1 salah.
    assert items[0]['discrimination'] == 1.0


@pytest.mark.django_db
def test_answers_tab_for_teacher_only_own_questions(client, world):
    client.force_login(world['agung'].user)
    res = client.get(reverse('reports:exam_results_answers', args=[world['exam'].id]))
    m = res.context['matrix']
    assert [q['package_no'] for q in m['questions']] == [1, 3]
    row = next(r for r in m['rows'] if r['student'].nis == 'ts1')
    assert (row['correct'], row['wrong']) == (2, 0)


@pytest.mark.django_db
def test_export_for_teacher_is_scoped(client, world):
    client.force_login(world['agung'].user)
    wb = openpyxl.load_workbook(io.BytesIO(
        client.get(reverse('reports:exam_results_export', args=[world['exam'].id])).content))

    rekap = [[c.value for c in r] for r in wb['Rekap Nilai'].iter_rows()]
    s1 = next(r for r in rekap if r and r[1] == 'ts1')
    assert s1[5:9] == [2, 0, 0, 100.0]
    analisis = [r for r in wb['Analisis Pengecoh'].iter_rows(min_row=5, values_only=True) if r[0]]
    assert len(analisis) == 2
    key_row = next(r for r in wb['Jawaban per Siswa'].iter_rows(values_only=True) if r and r[0] == 'Kunci')
    assert [v for v in key_row[4:] if v] == ['A', 'C']


@pytest.mark.django_db
def test_export_for_admin_has_score_per_teacher(client, world):
    client.force_login(world['admin'])
    wb = openpyxl.load_workbook(io.BytesIO(
        client.get(reverse('reports:exam_results_export', args=[world['exam'].id])).content))

    rows = [[c.value for c in r] for r in wb['Rekap Nilai'].iter_rows()]
    header = next(r for r in rows if r and r[0] == 'No')
    assert 'Nilai Guru agung (2 soal)' in header and 'Nilai Guru devia (2 soal)' in header
    s2 = next(r for r in rows if r and r[1] == 'ts2')
    assert s2[header.index('Nilai Akhir')] == 50.0
    assert s2[header.index('Nilai Guru agung (2 soal)')] == 0.0
    assert s2[header.index('Nilai Guru devia (2 soal)')] == 100.0


@pytest.mark.django_db
def test_results_page_explains_scope_to_teacher(client, world):
    html = _results(client, world, world['agung'].user).content.decode()
    assert '2 soal buatan Anda' in html and 'paket 3' in html
    assert 'name="guru"' not in html


@pytest.mark.django_db
def test_admin_pick_carries_to_export_and_answer_detail(client, world):
    guru = str(world['devia'].id)
    html = _results(client, world, world['admin'], guru=guru).content.decode()
    assert f'?guru={guru}' in html and 'Soal Guru devia' in html

    res = client.get(reverse('reports:exam_results_answers', args=[world['exam'].id]), {'guru': guru})
    assert f'?guru={guru}' in res.content.decode()
    detail = client.get(reverse('reports:exam_results_answer_detail', args=[world['exam'].id, world['s1'].id]),
                        {'guru': guru}).content.decode()
    assert 'Soal Devia 1' in detail and 'Soal Agung' not in detail and '(paket 2)' in detail
