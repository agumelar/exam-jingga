"""
Cakupan soal untuk laporan paket kolaboratif (satu paket disusun beberapa guru, masing-masing sesuai kuotanya).

Sekolah butuh nilai per guru: di paket seperti itu guru melihat hasil, analisis butir, dan jawaban siswa
hanya dari soal buatannya sendiri (Question.created_by), dan nilainya dihitung dari soal-soal itu.
Kurikulum dan admin melihat semua soal (nilai paket resmi) dan bisa memilih satu guru.
Nilai resmi sesi (ExamSession.score, dari semua soal) tidak berubah.
"""
from dataclasses import dataclass, field

from django.db.models import Count, Q

from apps.accounts.policy import is_school_admin, teacher_of
from apps.exam_engine.models import StudentAnswer
from apps.master_data.models import Teacher


@dataclass
class QuestionScope:
    teacher: Teacher = None          # guru yang soalnya disaring; None = semua soal paket
    question_ids: list = None        # id soal guru itu dalam urutan paket; None = semua
    teachers: list = field(default_factory=list)  # penyusun paket kolaboratif (kosong bila satu guru)
    can_pick: bool = False           # admin/kurikulum boleh memilih guru

    @property
    def is_scoped(self):
        return self.question_ids is not None


def collaborative_authors(exam):
    """Guru jadwal paket ini yang menyumbang soal; paket satu guru menghasilkan daftar kosong."""
    teacher_ids = set(exam.schedules.exclude(teacher=None).values_list('teacher_id', flat=True))
    if len(teacher_ids) < 2:
        return []
    author_ids = set(exam.exam_questions.filter(question__created_by_id__in=teacher_ids)
                     .values_list('question__created_by_id', flat=True))
    if len(author_ids) < 2:
        return []
    return list(Teacher.objects.filter(id__in=author_ids).order_by('full_name'))


def own_question_ids(exam, teacher):
    return list(exam.exam_questions.filter(question__created_by=teacher)
                .order_by('order_number').values_list('question_id', flat=True))


def resolve_question_scope(exam, user, requested_teacher_id=None):
    teachers = collaborative_authors(exam)
    if not teachers:
        return QuestionScope()
    if is_school_admin(user):
        picked = next((t for t in teachers if str(t.id) == str(requested_teacher_id or '')), None)
        if picked is None:
            return QuestionScope(teachers=teachers, can_pick=True)
        return QuestionScope(picked, own_question_ids(exam, picked), teachers, can_pick=True)
    me = teacher_of(user)
    if me is None or me.id not in {t.id for t in teachers}:
        # Guru kelas yang tidak menyumbang soal tetap melihat seluruh paket
        return QuestionScope(teachers=teachers)
    return QuestionScope(me, own_question_ids(exam, me), teachers)


def part_scores(session_ids, question_ids):
    """Benar, terjawab, jumlah soal, dan nilai 0-100 per sesi, dihitung hanya dari question_ids."""
    if not session_ids or not question_ids:
        return {}
    rows = (StudentAnswer.objects.filter(session_id__in=session_ids, question_id__in=question_ids)
            .values('session_id')
            .annotate(correct=Count('id', filter=Q(is_correct=True)),
                      answered=Count('id', filter=Q(chosen_answer__isnull=False) & ~Q(chosen_answer='')),
                      total=Count('id')))
    out = {}
    for r in rows:
        total = r['total']
        out[r['session_id']] = {
            'correct': r['correct'],
            'answered': r['answered'],
            'total': total,
            'score': round(r['correct'] / total * 100, 1) if total else 0.0,
        }
    return out
