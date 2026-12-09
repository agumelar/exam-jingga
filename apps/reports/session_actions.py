"""
Aksi admin/kurikulum terhadap sesi siswa. Setiap aksi wajib beralasan dan tercatat di SessionActionLog.

- Buka kunci: hanya sesi berstatus terkunci. Jumlah pelanggaran tidak dihapus (tetap jadi bukti pembinaan).
- Reset: hanya sesi aktif/terkunci; lembar jawaban disimpan di log lalu sesi dihapus agar siswa mulai ulang.
- Paksa selesai: hanya sesi aktif/terkunci; dinilai sekali.
- Reset nilai untuk susulan: sesi selesai (mis. dibiarkan terkunci hingga waktu habis); alasan wajib, lembar jawaban
  dan data sesi disimpan di log lalu sesi dihapus. Bisa dipulihkan selama siswa belum mulai mengerjakan ulang.
"""
from django.db import transaction
from django.utils import timezone

from apps.exam_engine.models import ExamSession, StudentAnswer
from apps.exam_engine.utils import grade_exam_session
from apps.reports.models import SessionActionLog


class SessionActionError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.message = message
        self.status = status


ALLOWED_FROM = {
    'unlock': {'locked'},
    'reset': {'active', 'locked'},
    'force_submit': {'active', 'locked'},
}
REFUSED_MESSAGES = {
    'unlock': "Hanya sesi yang terkunci yang bisa dibuka kuncinya.",
    'reset': "Sesi yang sudah selesai tidak bisa di-reset; nilainya sudah tercatat.",
    'force_submit': "Sesi ini sudah selesai.",
}


def _session_snapshot(session):
    return {
        'started_at': session.started_at.isoformat() if session.started_at else None,
        'finished_at': session.finished_at.isoformat() if session.finished_at else None,
        'remaining_seconds': session.remaining_seconds,
        'ended_locked': session.ended_locked,
    }


def _log(session, action, actor, reason, with_answers=False):
    answers = []
    if with_answers:
        answers = [
            {
                'question_id': str(a.question_id),
                'order_number': a.order_number,
                'option_order': a.option_order,
                'chosen_answer': a.chosen_answer,
                'is_doubt': a.is_doubt,
            }
            for a in session.student_answers.all()
        ]
    return SessionActionLog.objects.create(
        action=action,
        reason=reason,
        actor=actor,
        student_id=session.student_id,
        schedule_id=session.schedule_id,
        session_id_snapshot=session.id,
        previous_status=session.status,
        previous_violation_count=session.violation_count,
        previous_score=session.score,
        answers_snapshot=answers,
        session_snapshot=_session_snapshot(session) if with_answers else {},
    )


def perform_session_action(session_id, action, actor, reason):
    reason = (reason or '').strip()
    if action not in ALLOWED_FROM:
        raise SessionActionError("Aksi tidak dikenal.", status=404)

    with transaction.atomic():
        try:
            session = ExamSession.objects.select_for_update().select_related('student').get(pk=session_id)
        except ExamSession.DoesNotExist:
            raise SessionActionError("Sesi tidak ditemukan.", status=404)
        if session.status not in ALLOWED_FROM[action]:
            raise SessionActionError(REFUSED_MESSAGES[action])

        _log(session, action, actor, reason, with_answers=(action == 'reset'))
        if action == 'unlock':
            session.status = 'active'
            session.save(update_fields=['status'])
        elif action == 'reset':
            session.delete()
        else:
            grade_exam_session(session)
    return session


def reset_finished_sessions(exam, session_ids, actor, reason):
    """Reset nilai beberapa sesi selesai sekaligus untuk susulan. Satu sesi tidak sah membatalkan semuanya."""
    reason = (reason or '').strip()
    if not reason:
        raise SessionActionError("Alasan reset wajib diisi.", status=400)
    if exam.archived_at:
        raise SessionActionError("Paket ini sudah diarsipkan; nilainya tidak bisa di-reset.")
    ids = list(dict.fromkeys(str(i) for i in session_ids if i))
    if not ids:
        raise SessionActionError("Pilih minimal satu siswa.", status=400)
    with transaction.atomic():
        sessions = list(ExamSession.objects.select_for_update()
                        .filter(pk__in=ids, schedule__exam=exam, status='finished').select_related('student'))
        if len(sessions) != len(ids):
            raise SessionActionError("Sebagian sesi tidak ditemukan di paket ini atau belum selesai. Muat ulang halaman.")
        for session in sessions:
            _log(session, 'reset_result', actor, reason, with_answers=True)
            session.delete()
    return sessions


def restorable_reset_logs(exam):
    """Reset sesi selesai yang belum dipulihkan dan siswanya belum mulai lagi, per student_id (yang terbaru)."""
    from apps.schedules.models import Schedule
    schedule_ids = list(Schedule.objects.filter(exam=exam).values_list('id', flat=True))
    busy = set(ExamSession.objects.filter(schedule_id__in=schedule_ids).values_list('student_id', flat=True))
    out = {}
    for log in (SessionActionLog.objects.filter(schedule_id__in=schedule_ids, action__in=['reset', 'reset_result'],
                                                previous_status='finished', restored_at__isnull=True)
                .order_by('-created_at')):
        if log.student_id and log.student_id not in busy:
            out.setdefault(log.student_id, log)
    return out


def _parse(value):
    from django.utils.dateparse import parse_datetime
    return parse_datetime(value) if value else None


def restore_reset(exam, log_id, actor, reason=''):
    """Kembalikan sesi, lembar jawaban, dan nilai dari log reset sesi selesai."""
    with transaction.atomic():
        try:
            log = SessionActionLog.objects.select_for_update().get(
                pk=log_id, schedule__exam=exam, action__in=['reset', 'reset_result'], previous_status='finished')
        except SessionActionLog.DoesNotExist:
            raise SessionActionError("Riwayat reset tidak ditemukan.", status=404)
        if log.restored_at:
            raise SessionActionError("Nilai ini sudah dipulihkan.")
        if ExamSession.objects.filter(student_id=log.student_id, schedule__exam=exam).exists():
            raise SessionActionError("Siswa sudah mulai mengerjakan ulang; nilai lama tidak bisa dipulihkan.")

        snap = log.session_snapshot or {}
        finished_at = _parse(snap.get('finished_at')) or log.created_at
        session = ExamSession.objects.create(
            id=log.session_id_snapshot, student_id=log.student_id, schedule_id=log.schedule_id, status='finished',
            score=log.previous_score, violation_count=log.previous_violation_count, finished_at=finished_at,
            remaining_seconds=snap.get('remaining_seconds', 0) or 0, ended_locked=bool(snap.get('ended_locked')),
        )
        # started_at memakai auto_now_add, jadi dikembalikan lewat update
        ExamSession.objects.filter(pk=session.pk).update(started_at=_parse(snap.get('started_at')) or finished_at)
        rows = []
        for a in log.answers_snapshot:
            row = StudentAnswer(session=session, question_id=a['question_id'], order_number=a.get('order_number') or 0,
                                option_order=a.get('option_order') or 'ABCDE', chosen_answer=a.get('chosen_answer'),
                                is_doubt=bool(a.get('is_doubt')))
            row.evaluate_correctness()
            rows.append(row)
        StudentAnswer.objects.bulk_create(rows)

        log.restored_at = timezone.now()
        log.save(update_fields=['restored_at'])
        session.refresh_from_db()
        _log(session, 'restore', actor, (reason or '').strip() or f"Pulihkan reset {log.created_at:%Y-%m-%d %H:%M}")
    return session
