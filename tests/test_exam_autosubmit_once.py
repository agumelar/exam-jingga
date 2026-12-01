"""Halaman ujian mengirim formulir selesai sekali saja saat waktu habis.

1 Des 2026: Alpine v3 sudah memanggil init() sendiri, dan x-init="init()" memanggilnya lagi, sehingga ada dua
pengatur waktu. Hanya satu yang dihentikan; yang lain mengirim ulang formulir selesai tiap detik. Saat server
lambat, setiap kiriman baru membatalkan kiriman sebelumnya dan ratusan HP membanjiri server.
"""
import re
from pathlib import Path

TEMPLATE = Path(__file__).resolve().parent.parent / 'templates' / 'exam_engine' / 'exam_interface.html'


def _source():
    return TEMPLATE.read_text(encoding='utf-8')


def test_init_is_not_called_twice():
    # Alpine v3 memanggil init() milik x-data secara otomatis
    assert 'x-init="init()"' not in _source()


def test_auto_submit_sends_the_finish_form_only_once():
    body = re.search(r'autoSubmitExam\(\)\s*\{(.*?)\n      \},', _source(), re.S).group(1)
    guard, submit = body.find('this.finishSent'), body.find('form.submit()')
    assert guard != -1 and submit != -1 and guard < submit
