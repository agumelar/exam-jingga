"""
Reset untuk susulan setelah nilai keluar (aturan Kurikulum: ujian yang dibiarkan terkunci hingga waktu habis
wajib susulan), tanda 'terkunci sampai habis', dan pemulihan nilai bila reset keliru.
"""
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role
from apps.exam_engine.models import ExamSession, StudentAnswer
from apps.exam_engine.utils import grade_exam_session
from apps.reports.models import SessionActionLog

from .test_exam_engine_integrity import World

User = get_user_model()


def _kurikulum():
    return User.objects.create_user(username='kurikulum_susulan', role=Role.KURIKULUM, is_staff=True)


def _finished(client, w, nis, correct=2):
    """Sesi selesai dengan `correct` jawaban benar dari 5 soal (kunci C)."""
    _, session = w.start(client, w.student(nis))
    answers = list(session.student_answers.order_by('order_number'))
    for i, a in enumerate(answers):
        a.chosen_answer = 'C' if i < correct else 'A'
        a.save(update_fields=['chosen_answer'])
    grade_exam_session(session)
    session.refresh_from_db()
    return session


def _expire(w):
    past = timezone.now() - timedelta(minutes=1)
    w.schedule.end_time = past
    w.schedule.save(update_fields=['end_time'])


def _reset(client, exam, session_ids, reason='Dibiarkan terkunci hingga selesai'):
    return client.post(reverse('reports:exam_results_reset', args=[exam.id]),
                       {'session_ids': [str(i) for i in session_ids], 'reason': reason})


@pytest.mark.django_db
def test_session_still_locked_at_time_up_is_marked(client):
    w = World('tandakunci', exam_type='PAS')
    _, locked = w.start(client, w.student('7101'))
    _, active = w.start(client, w.student('7102'))
    ExamSession.objects.filter(pk=locked.pk).update(status='locked', violation_count=3)
    _expire(w)

    call_command('grade_expired_sessions')

    locked.refresh_from_db()
    active.refresh_from_db()
    assert (locked.status, locked.ended_locked) == ('finished', True)
    assert (active.status, active.ended_locked) == ('finished', False)


@pytest.mark.django_db
def test_kurikulum_resets_finished_sessions_with_snapshot(client):
    w = World('resetnilai', exam_type='PAS')
    s1, s2 = _finished(client, w, '7201', correct=2), _finished(client, w, '7202', correct=4)
    client.force_login(_kurikulum())

    res = _reset(client, w.exam, [s1.id, s2.id])

    assert res.status_code == 302
    assert not ExamSession.objects.filter(pk__in=[s1.pk, s2.pk]).exists()
    log = SessionActionLog.objects.get(session_id_snapshot=s1.id)
    assert (log.action, log.previous_status, log.previous_score) == ('reset_result', 'finished', 40.0)
    assert len(log.answers_snapshot) == 5 and log.session_snapshot['finished_at']


@pytest.mark.django_db
def test_reset_needs_a_reason(client):
    w = World('alasan', exam_type='PAS')
    s = _finished(client, w, '7301')
    client.force_login(_kurikulum())

    res = _reset(client, w.exam, [s.id], reason='  ')

    assert res.status_code == 400
    assert ExamSession.objects.filter(pk=s.pk).exists()


@pytest.mark.django_db
def test_teacher_cannot_reset(client):
    w = World('gurureset', exam_type='PAS')
    s = _finished(client, w, '7401')
    client.force_login(w.teacher.user)

    assert _reset(client, w.exam, [s.id]).status_code == 403
    assert ExamSession.objects.filter(pk=s.pk).exists()


@pytest.mark.django_db
def test_batch_with_an_unfinished_session_changes_nothing(client):
    w = World('campur', exam_type='PAS')
    done = _finished(client, w, '7501')
    _, running = w.start(client, w.student('7502'))
    client.force_login(_kurikulum())

    assert _reset(client, w.exam, [done.id, running.id]).status_code == 409
    assert ExamSession.objects.filter(pk__in=[done.pk, running.pk]).count() == 2


@pytest.mark.django_db
def test_session_of_another_package_is_refused(client):
    w, other = World('paketa', exam_type='PAS'), World('paketb', exam_type='PAS')
    s = _finished(client, other, '7601')
    client.force_login(_kurikulum())

    assert _reset(client, w.exam, [s.id]).status_code == 409
    assert ExamSession.objects.filter(pk=s.pk).exists()


@pytest.mark.django_db
def test_archived_package_cannot_be_reset(client):
    w = World('arsip', exam_type='PAS')
    s = _finished(client, w, '7701')
    w.exam.archived_at = timezone.now()
    w.exam.save(update_fields=['archived_at'])
    client.force_login(_kurikulum())

    assert _reset(client, w.exam, [s.id]).status_code == 409
    assert ExamSession.objects.filter(pk=s.pk).exists()


@pytest.mark.django_db
def test_restore_brings_back_session_score_and_answers(client):
    w = World('pulih', exam_type='PAS')
    s = _finished(client, w, '7801', correct=3)
    ExamSession.objects.filter(pk=s.pk).update(ended_locked=True, violation_count=3)
    finished_at = ExamSession.objects.get(pk=s.pk).finished_at
    client.force_login(_kurikulum())
    _reset(client, w.exam, [s.id])
    log = SessionActionLog.objects.get(session_id_snapshot=s.id, action='reset_result')

    res = client.post(reverse('reports:exam_results_restore', args=[w.exam.id, log.id]))

    assert res.status_code == 302
    back = ExamSession.objects.get(pk=s.id)
    assert (back.status, back.score, back.violation_count, back.ended_locked) == ('finished', 60.0, 3, True)
    assert back.finished_at == finished_at
    assert StudentAnswer.objects.filter(session=back, is_correct=True).count() == 3
    log.refresh_from_db()
    assert log.restored_at is not None
    assert SessionActionLog.objects.filter(session_id_snapshot=s.id, action='restore').exists()


@pytest.mark.django_db
def test_restore_refused_after_student_started_again(client):
    w = World('sudahulang', exam_type='PAS')
    s = _finished(client, w, '7901')
    client.force_login(_kurikulum())
    _reset(client, w.exam, [s.id])
    log = SessionActionLog.objects.get(session_id_snapshot=s.id)
    w.start(client, s.student)
    client.force_login(User.objects.get(username='kurikulum_susulan'))

    res = client.post(reverse('reports:exam_results_restore', args=[w.exam.id, log.id]))

    assert res.status_code == 409
    assert not ExamSession.objects.filter(pk=s.id).exists()


@pytest.mark.django_db
def test_restore_works_for_a_reset_done_by_script_before_this_feature(client):
    w = World('lama', exam_type='PAS')
    s = _finished(client, w, '7951', correct=1)
    client.force_login(_kurikulum())
    _reset(client, w.exam, [s.id])
    log = SessionActionLog.objects.get(session_id_snapshot=s.id)
    SessionActionLog.objects.filter(pk=log.pk).update(action='reset', session_snapshot={})

    client.post(reverse('reports:exam_results_restore', args=[w.exam.id, log.id]))

    assert ExamSession.objects.get(pk=s.id).score == 20.0


@pytest.mark.django_db
def test_rekap_shows_checkboxes_filter_and_restore_for_kurikulum(client):
    w = World('rekapsus', exam_type='PAS')
    flagged = _finished(client, w, '8001')
    ExamSession.objects.filter(pk=flagged.pk).update(ended_locked=True)
    _finished(client, w, '8002')
    gone = _finished(client, w, '8003')
    client.force_login(_kurikulum())
    _reset(client, w.exam, [gone.id])
    url = reverse('reports:exam_results_detail', args=[w.exam.id])

    html = client.get(url).content.decode()
    assert html.count('name="session_ids"') == 2
    assert 'terkunci sampai habis' in html
    assert reverse('reports:exam_results_restore',
                   args=[w.exam.id, SessionActionLog.objects.get(session_id_snapshot=gone.id).id]) in html

    only = client.get(url, {'status': 'ended_locked'}).context['participants']
    assert [p['nis'] for p in only] == ['8001']


@pytest.mark.django_db
def test_teacher_sees_label_but_no_reset_controls(client):
    w = World('gurulihat', exam_type='PAS')
    s = _finished(client, w, '8101')
    ExamSession.objects.filter(pk=s.pk).update(ended_locked=True)
    client.force_login(w.teacher.user)

    html = client.get(reverse('reports:exam_results_detail', args=[w.exam.id])).content.decode()

    assert 'terkunci sampai habis' in html
    assert 'name="session_ids"' not in html


@pytest.mark.django_db
def test_export_marks_ended_locked(client):
    import io
    import openpyxl
    w = World('eksporkunci', exam_type='PAS')
    s = _finished(client, w, '8201')
    ExamSession.objects.filter(pk=s.pk).update(ended_locked=True)
    client.force_login(_kurikulum())

    wb = openpyxl.load_workbook(io.BytesIO(client.get(reverse('reports:exam_results_export', args=[w.exam.id])).content))

    row = next(r for r in wb['Rekap Nilai'].iter_rows(values_only=True) if r and r[1] == '8201')
    assert row[4] == 'Selesai (terkunci sampai habis)' and row[9] == 'BELUM TUNTAS'
