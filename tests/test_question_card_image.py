"""Gambar soal di halaman ujian siswa: tampil besar, bisa diperbesar lewat tombol yang jelas dan bisa dipakai
keyboard, dan alamat gambar di-escape di dalam JavaScript (perubahan Suhendar di server, 29 Nov 2026)."""
import uuid
from types import SimpleNamespace

from django.template.loader import render_to_string


def _card(image_url):
    question = SimpleNamespace(id=uuid.uuid4(), question_text='Perhatikan gambar berikut.', image_url=image_url)
    item = SimpleNamespace(question=question, is_doubt=False, options=[])
    session = SimpleNamespace(id=uuid.uuid4())
    return render_to_string('exam_engine/partials/question_card.html', {
        'session': session, 'schedule': None, 'exam': None, 'current_item': item,
        'current_order': 1, 'total_count': 1, 'has_prev': False, 'prev_order': None,
        'has_next': False, 'next_order': None, 'is_last': True,
    })


def test_question_image_opens_through_a_labelled_button():
    html = _card('/media/soal/gambar.png')
    assert 'aria-label="Perbesar gambar ilustrasi soal"' in html
    assert 'Ketuk gambar untuk perbesar' in html
    assert 'max-h-80 sm:max-h-96' in html


def test_question_image_url_is_escaped_inside_javascript():
    html = _card("/media/soal/a'b.png")
    assert r"lightboxImg = '/media/soal/a\u0027b.png'" in html
