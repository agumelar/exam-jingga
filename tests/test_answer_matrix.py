"""Tab Jawaban Siswa: benar/salah per siswa per soal, ringkasan CP, dan sheet Excel-nya."""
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
from apps.reports.answer_matrix import build_answer_matrix
from apps.reports.utils import get_student_best_session_map
from apps.schedules.models import Exam, ExamQuestion, Schedule

User = get_user_model()


@pytest.fixture
def world(db):
    c1 = ClassRoom.objects.create(name='X AM 1', level=10)
    c2 = ClassRoom.objects.create(name='X AM 2', level=10)
    subject = Subject.objects.create(name='Mapel AM')
    tuser = User.objects.create_user(username='guru_am', role=Role.GURU)
    teacher = Teacher.objects.create(user=tuser, full_name='Guru AM', email='am@x.id')
    TeacherAssignment.objects.create(teacher=teacher, subject=subject, class_room=c1)
    exam = Exam.objects.create(teacher=teacher, subject=subject, title='PAS AM', exam_type='PAS', level=10,
                               status='validated', target_question_count=3)
    now = timezone.now()
    sch1 = Schedule.objects.create(exam=exam, class_room=c1, teacher=teacher, start_time=now - timedelta(hours=1),
                                   end_time=now + timedelta(hours=1), token='AMAM01')
    sch2 = Schedule.objects.create(exam=exam, class_room=c2, teacher=teacher, start_time=now - timedelta(hours=1),
                                   end_time=now + timedelta(hours=1), token='AMAM02')
    qs = []
    for i, (key, cp) in enumerate([('A', 'CP 1'), ('B', 'CP 1'), ('C', 'CP 2')]):
        q = Question.objects.create(subject=subject, level=10, created_by=teacher, question_text=f'Isi soal ke-{i + 1}',
                                    cp_code=cp, option_a='a', option_b='b', option_c='c', option_d='d', option_e='e',
                                    correct_answer=key)
        ExamQuestion.objects.create(exam=exam, question=q, order_number=i + 1)
        qs.append(q)

    def student(nis, cls):
        u = User.objects.create_user(username=nis, nis=nis, role=Role.SISWA)
        return Student.objects.create(user=u, nis=nis, full_name=f'Siswa {nis}', class_room=cls)

    budi, cici, luar = student('am1', c1), student('am2', c1), student('am3', c2)
    admin = User.objects.create_user(username='admin_am', role=Role.ADMIN)
    return locals()


def _finish(sch, student, answers, score):
    """answers: daftar (soal, pilihan) dalam urutan tampil di layar siswa (sudah diacak)."""
    sess = ExamSession.objects.create(student=student, schedule=sch, status='finished', score=score,
                                      finished_at=timezone.now())
    for n, (q, choice) in enumerate(answers, start=1):
        a = StudentAnswer.objects.create(session=sess, question=q, chosen_answer=choice, order_number=n)
        a.evaluate_correctness()
        a.save()
    return sess


def _matrix(world, students):
    exam = world['exam']
    return build_answer_matrix(exam, students, get_student_best_session_map(exam), kkm=75)


@pytest.mark.django_db
def test_cells_follow_package_numbering_not_screen_order(world):
    q1, q2, q3 = world['qs']
    # Di layar siswa urutannya q3, q1, q2; matriks tetap memakai nomor paket 1, 2, 3.
    _finish(world['sch1'], world['budi'], [(q3, 'A'), (q1, 'A'), (q2, None)], 33.3)

    m = _matrix(world, [world['budi']])

    row = m['rows'][0]
    assert [c['state'] for c in row['cells']] == ['b', 'k', 's']
    assert [c['chosen'] for c in row['cells']] == ['A', None, 'A']
    assert (row['correct'], row['wrong'], row['blank']) == (1, 1, 1)
    assert [q['key'] for q in m['questions']] == ['A', 'B', 'C']


@pytest.mark.django_db
def test_wrong_list_has_question_text_and_cp(world):
    q1, q2, q3 = world['qs']
    _finish(world['sch1'], world['budi'], [(q1, 'A'), (q2, None), (q3, 'A')], 33.3)

    wrong = _matrix(world, [world['budi']])['rows'][0]['wrong_items']

    assert [(w['no'], w['chosen'], w['key']) for w in wrong] == [(2, None, 'B'), (3, 'A', 'C')]
    assert wrong[1]['text'] == 'Isi soal ke-3'
    assert wrong[1]['cp'] == 'CP 2'


@pytest.mark.django_db
def test_cp_summary_groups_questions(world):
    q1, q2, q3 = world['qs']
    _finish(world['sch1'], world['budi'], [(q1, 'A'), (q2, 'C'), (q3, 'C')], 66.7)

    m = _matrix(world, [world['budi']])

    assert m['cp_enabled'] is True
    summary = {g['label']: (g['correct'], g['total'], g['below_kkm']) for g in m['rows'][0]['cp_summary']}
    assert summary == {'CP 1': (1, 2, True), 'CP 2': (1, 1, False)}


@pytest.mark.django_db
def test_cp_summary_hidden_when_every_question_has_its_own_cp(world):
    subject, teacher, exam = world['subject'], world['teacher'], world['exam']
    for i in range(10):
        q = Question.objects.create(subject=subject, level=10, created_by=teacher, question_text=f'Tambahan {i}',
                                    cp_name=f'Indikator {i}', option_a='a', option_b='b', correct_answer='A')
        ExamQuestion.objects.create(exam=exam, question=q, order_number=10 + i)

    m = _matrix(world, [])

    assert m['cp_count'] == 12 and m['cp_enabled'] is True
    q = Question.objects.create(subject=subject, level=10, created_by=teacher, question_text='Satu lagi',
                                cp_name='Indikator lain', option_a='a', option_b='b', correct_answer='A')
    ExamQuestion.objects.create(exam=exam, question=q, order_number=30)
    assert _matrix(world, [])['cp_enabled'] is False


@pytest.mark.django_db
def test_cp_summary_hidden_without_cp(world):
    Question.objects.filter(id__in=[q.id for q in world['qs']]).update(cp_code='', cp_name='')
    assert _matrix(world, [])['cp_enabled'] is False


@pytest.mark.django_db
def test_students_without_session_are_counted_not_listed(world):
    q1, q2, q3 = world['qs']
    _finish(world['sch1'], world['budi'], [(q1, 'A'), (q2, 'B'), (q3, 'C')], 100.0)

    m = _matrix(world, [world['budi'], world['cici']])

    assert [r['student'].nis for r in m['rows']] == ['am1']
    assert m['not_started'] == 1


@pytest.mark.django_db
def test_answers_tab_partial_for_admin(client, world):
    q1, q2, q3 = world['qs']
    _finish(world['sch1'], world['budi'], [(q1, 'A'), (q2, 'C'), (q3, 'C')], 66.7)
    client.force_login(world['admin'])

    res = client.get(reverse('reports:exam_results_answers', args=[world['exam'].id]))

    assert res.status_code == 200
    html = res.content.decode()
    assert 'Siswa am1' in html
    # Rincian (teks soal) baru diambil saat nama siswa diklik, agar daftar tetap ringan.
    assert 'Isi soal ke-2' not in html
    assert reverse('reports:exam_results_answer_detail', args=[world['exam'].id, world['budi'].id]) in html


@pytest.mark.django_db
def test_answer_detail_has_wrong_questions_and_cp(client, world):
    q1, q2, q3 = world['qs']
    _finish(world['sch1'], world['budi'], [(q1, 'A'), (q2, 'C'), (q3, 'C')], 66.7)
    client.force_login(world['admin'])

    html = client.get(reverse('reports:exam_results_answer_detail',
                              args=[world['exam'].id, world['budi'].id])).content.decode()

    assert 'Isi soal ke-2' in html
    assert 'Isi soal ke-1' not in html
    assert 'CP 1' in html and 'CP 2' in html


@pytest.mark.django_db
def test_answer_detail_teacher_cannot_open_other_class(client, world):
    q1, q2, q3 = world['qs']
    _finish(world['sch2'], world['luar'], [(q1, 'A'), (q2, 'B'), (q3, 'C')], 100.0)
    client.force_login(world['tuser'])
    res = client.get(reverse('reports:exam_results_answer_detail', args=[world['exam'].id, world['luar'].id]))
    assert res.status_code == 404


@pytest.mark.django_db
def test_answers_tab_teacher_sees_only_own_classes(client, world):
    q1, q2, q3 = world['qs']
    _finish(world['sch1'], world['budi'], [(q1, 'A'), (q2, 'B'), (q3, 'C')], 100.0)
    _finish(world['sch2'], world['luar'], [(q1, 'A'), (q2, 'B'), (q3, 'C')], 100.0)
    client.force_login(world['tuser'])

    html = client.get(reverse('reports:exam_results_answers', args=[world['exam'].id])).content.decode()

    assert 'Siswa am1' in html
    assert 'Siswa am3' not in html


@pytest.mark.django_db
def test_answers_tab_refuses_students(client, world):
    client.force_login(world['budi'].user)
    res = client.get(reverse('reports:exam_results_answers', args=[world['exam'].id]))
    assert res.status_code in (302, 403)


@pytest.mark.django_db
def test_results_page_has_answers_tab(client, world):
    client.force_login(world['admin'])
    html = client.get(reverse('reports:exam_results_detail', args=[world['exam'].id])).content.decode()
    assert reverse('reports:exam_results_answers', args=[world['exam'].id]) in html
    assert 'Jawaban Siswa' in html


@pytest.mark.django_db
def test_export_has_answer_sheet_and_cp_sheet(client, world):
    q1, q2, q3 = world['qs']
    _finish(world['sch1'], world['budi'], [(q3, 'C'), (q1, 'A'), (q2, 'D')], 66.7)
    client.force_login(world['admin'])

    wb = openpyxl.load_workbook(io.BytesIO(
        client.get(reverse('reports:exam_results_export', args=[world['exam'].id])).content))

    ws = wb['Jawaban per Siswa']
    rows = [[c.value for c in r] for r in ws.iter_rows()]
    key_row = next(r for r in rows if r and r[0] == 'Kunci')
    assert key_row[4:7] == ['A', 'B', 'C']
    budi = next(r for r in rows if r and r[1] == 'am1')
    assert budi[4:7] == ['A', 'D', 'C']
    assert 'Ketercapaian CP' in wb.sheetnames


@pytest.mark.django_db
def test_export_skips_cp_sheet_without_cp(client, world):
    Question.objects.filter(id__in=[q.id for q in world['qs']]).update(cp_code='', cp_name='')
    client.force_login(world['admin'])
    wb = openpyxl.load_workbook(io.BytesIO(
        client.get(reverse('reports:exam_results_export', args=[world['exam'].id])).content))
    assert 'Jawaban per Siswa' in wb.sheetnames
    assert 'Ketercapaian CP' not in wb.sheetnames
