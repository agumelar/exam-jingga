"""
Jawaban per siswa per soal untuk tab Jawaban Siswa dan sheet Excel-nya.

Nomor soal mengikuti urutan paket (sama dengan Analisis Butir), bukan urutan di layar siswa yang diacak.
Jawaban tersimpan dalam huruf asli soal, jadi bisa dibandingkan langsung dengan kunci.
Ringkasan per CP hanya dibuat bila paket punya 2 sampai CP_MAX CP berbeda; lebih dari itu biasanya
kolom CP diisi indikator per soal sehingga pengelompokan tidak bermakna.
"""
from apps.exam_engine.models import StudentAnswer

CP_MAX = 12
TANPA_CP = 'Tanpa CP'


def _questions(exam, question_ids=None):
    wanted = None if question_ids is None else set(question_ids)
    out = []
    package_no = 0
    for eq in exam.exam_questions.select_related('question').order_by('order_number'):
        q = eq.question
        if not q:
            continue
        package_no += 1
        if wanted is not None and q.id not in wanted:
            continue
        out.append({
            'no': len(out) + 1,
            'package_no': package_no,
            'id': q.id,
            'key': (q.correct_answer or '').strip().upper(),
            'text': ' '.join((q.question_text or '').split()),
            'cp': q.cp_display.strip(),
        })
    return out


def build_answer_matrix(exam, students, session_map, kkm=75, question_ids=None):
    """
    students: siswa yang boleh dilihat (sudah difilter kelas/pencarian), berurutan.
    session_map: hasil get_student_best_session_map (sesi terbaik per siswa).
    question_ids: soal satu guru di paket kolaboratif (lihat question_scope); nomor diurutkan ulang 1..n,
    nomor paket tetap ada di 'package_no', dan nilai baris dihitung dari soal-soal itu.
    Siswa yang belum punya sesi tidak dibuatkan baris, hanya dihitung di not_started.
    """
    questions = _questions(exam, question_ids)
    cp_labels = list(dict.fromkeys(q['cp'] for q in questions if q['cp']))
    cp_enabled = 2 <= len(cp_labels) <= CP_MAX
    groups = (cp_labels + ([TANPA_CP] if any(not q['cp'] for q in questions) else [])) if cp_enabled else []

    picked = []
    not_started = 0
    for s in students:
        session = session_map.get(str(s.id))
        if session is None:
            not_started += 1
        else:
            picked.append((s, session))

    chosen = {}
    for a in StudentAnswer.objects.filter(session_id__in=[se.id for _, se in picked]).values(
            'session_id', 'question_id', 'chosen_answer'):
        chosen[(a['session_id'], a['question_id'])] = (a['chosen_answer'] or '').strip().upper() or None

    rows = []
    for student, session in picked:
        cells, wrong_items = [], []
        per_group = {g: [0, 0] for g in groups}
        for q in questions:
            pick = chosen.get((session.id, q['id']))
            state = 'k' if pick is None else ('b' if pick == q['key'] else 's')
            cells.append({'no': q['no'], 'package_no': q['package_no'], 'state': state, 'chosen': pick, 'key': q['key']})
            if state != 'b':
                wrong_items.append({'no': q['no'], 'package_no': q['package_no'], 'chosen': pick, 'key': q['key'],
                                    'text': q['text'], 'cp': q['cp']})
            if cp_enabled:
                g = per_group[q['cp'] or TANPA_CP]
                g[1] += 1
                g[0] += state == 'b'
        correct = sum(c['state'] == 'b' for c in cells)
        blank = sum(c['state'] == 'k' for c in cells)
        cp_summary = []
        for label, (ok, total) in per_group.items():
            pct = round(ok / total * 100) if total else 0
            cp_summary.append({'label': label, 'correct': ok, 'total': total, 'pct': pct, 'below_kkm': pct < kkm})
        rows.append({
            'student': student,
            'session': session,
            'is_finished': session.status == 'finished',
            'score': round(session.score or 0, 1) if question_ids is None
            else (round(correct / len(cells) * 100, 1) if cells else 0.0),
            'cells': cells,
            'wrong_items': wrong_items,
            'correct': correct,
            'wrong': len(cells) - correct - blank,
            'blank': blank,
            'cp_summary': cp_summary,
        })
    return {
        'questions': questions,
        'rows': rows,
        'not_started': not_started,
        'cp_enabled': cp_enabled,
        'cp_count': len(cp_labels),
        'cp_groups': groups,
        'kkm': kkm,
    }
