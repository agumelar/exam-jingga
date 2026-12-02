"""Unit test fitur sortir client-side pada tabel halaman Hasil Ujian (/reports/results/<exam_id>/)."""
import io
import re

import pytest
from openpyxl import load_workbook
from django.urls import reverse
from django.utils import timezone

from apps.exam_engine.models import ExamSession, StudentAnswer
from .test_reports import test_setup  # noqa: F401 (fixture)


def _extract_table_block(html: str, table_id: str) -> str:
    match = re.search(rf'<table id="{re.escape(table_id)}"[^>]*>.*?</table>', html, re.S)
    assert match, f'Tabel #{table_id} tidak ditemukan di halaman Hasil Ujian'
    return match.group(0)


@pytest.mark.django_db
def test_exam_results_sortable_columns_and_unfinished_markers(client, test_setup):  # noqa: F811
    client.force_login(test_setup['admin_user'])
    exam = test_setup['exam']
    schedule = test_setup['schedule']
    s1 = test_setup['student1']

    # student1 selesai ujian, student2 belum mulai
    session1 = ExamSession.objects.create(
        student=s1,
        schedule=schedule,
        status='finished',
        score=100.0,
        finished_at=timezone.now(),
    )
    StudentAnswer.objects.create(
        session=session1,
        question=test_setup['q1'],
        chosen_answer='A',
        order_number=1,
    )
    StudentAnswer.objects.create(
        session=session1,
        question=test_setup['q2'],
        chosen_answer='B',
        order_number=2,
    )

    resp = client.get(reverse('reports:exam_results_detail', kwargs={'exam_id': exam.id}))
    assert resp.status_code == 200
    html = resp.content.decode('utf-8')

    # 1. Tab 1 (#rekap-results-table): tepat 9 kolom tersortir (indeks 1..9), kolom 0 (No) tidak disortir
    rekap_html = _extract_table_block(html, 'rekap-results-table')
    assert 'data-sortable-table' in rekap_html
    assert 'data-renumber="true"' in rekap_html
    rekap_cols = re.findall(r'data-sort-col="(\d+)"', rekap_html)
    assert rekap_cols == ['1', '2', '3', '4', '5', '6', '7', '8', '9']
    assert 'data-sort-col="0"' not in rekap_html

    # 2. Tab 2 (#analysis-results-table): tepat 6 kolom tersortir (0, 3, 4, 5, 6, 8)
    analysis_html = _extract_table_block(html, 'analysis-results-table')
    assert 'data-sortable-table' in analysis_html
    analysis_cols = re.findall(r'data-sort-col="(\d+)"', analysis_html)
    assert analysis_cols == ['0', '3', '4', '5', '6', '8']
    for non_sortable_col in ('1', '2', '7'):
        assert f'data-sort-col="{non_sortable_col}"' not in analysis_html

    # 3. Baris siswa selesai (Ahmad Siswa, student1) vs belum selesai (Budi Siswa, student2)
    rows = re.findall(r'<tr data-sort-row[^>]*>.*?</tr>', rekap_html, re.S)
    assert len(rows) >= 2

    ahmad_row = next(r for r in rows if 'Ahmad Siswa' in r)
    # 9 sel sortable memakai data-sort-value, sel No memakai data-row-number
    assert 'data-row-number' in ahmad_row
    assert len(re.findall(r'data-sort-value="', ahmad_row)) == 9
    assert 'data-sort-empty="1"' not in ahmad_row

    unfinished_row = next(r for r in rows if 'Budi Siswa' in r)
    # NIS, Nama, Kelas, Status tetap punya data-sort-value; Benar, Salah, Kosong, Nilai Akhir, Status KKM punya data-sort-empty="1"
    assert len(re.findall(r'data-sort-empty="1"', unfinished_row)) == 5


@pytest.mark.django_db
def test_exam_results_export_preserves_standard_class_name_order(client, test_setup):  # noqa: F811
    client.force_login(test_setup['admin_user'])
    exam = test_setup['exam']

    resp = client.get(reverse('reports:exam_results_export', kwargs={'exam_id': exam.id}))
    assert resp.status_code == 200

    wb = load_workbook(io.BytesIO(resp.content))
    ws = wb.active
    names = []
    header_found = False
    for row in ws.iter_rows(values_only=True):
        if row and row[0] == 'No' and 'Nama Siswa' in row:
            header_found = True
            name_idx = row.index('Nama Siswa')
            continue
        if header_found and row and row[0] is not None:
            names.append(row[name_idx])

    assert names == sorted(names)
