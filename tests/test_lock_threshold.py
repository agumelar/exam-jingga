"""Ujian resmi (PAS/PAT/SAJ) terkunci pada pindah layar ke-3, bukan ke-2 (keputusan sekolah 1 Des 2026).
Pindah layar yang tercatat setelah waktu sesi habis tidak dihitung: sesi langsung dinilai dan siswa ke dashboard."""
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.exam_engine.models import ExamSession

from .test_exam_engine_integrity import World

HX = {'HTTP_HX_REQUEST': 'true'}


def _violation(client, session):
    return client.post(reverse('exam_engine:violation_handler', args=[session.id]), **HX)


@pytest.mark.django_db
def test_official_exam_locks_on_the_third_violation(client):
    w = World('kunci3', exam_type='PAS')
    _, session = w.start(client, w.student('7301'))

    _violation(client, session)
    _violation(client, session)
    session.refresh_from_db()
    assert (session.status, session.violation_count) == ('active', 2)

    html = _violation(client, session).content.decode()
    session.refresh_from_db()
    assert (session.status, session.violation_count) == ('locked', 3)
    assert 'lock-screen-overlay' in html


@pytest.mark.django_db
def test_warnings_count_down_the_remaining_chances(client):
    w = World('hitung', exam_type='PAS')
    _, session = w.start(client, w.student('7302'))

    first = _violation(client, session).content.decode()
    second = _violation(client, session).content.decode()

    assert 'Dua kali lagi berpindah layar, ujianmu terkunci' in first
    assert 'Satu kali lagi berpindah layar, ujianmu terkunci' in second


@pytest.mark.django_db
def test_after_unlock_the_next_violation_locks_again(client):
    w = World('ulang', exam_type='PAS')
    _, session = w.start(client, w.student('7303'))
    for _ in range(3):
        _violation(client, session)
    ExamSession.objects.filter(pk=session.pk).update(status='active')

    _violation(client, session)
    session.refresh_from_db()
    assert (session.status, session.violation_count) == ('locked', 4)


@pytest.mark.django_db
def test_violation_after_time_is_up_is_not_counted(client):
    w = World('lewat', exam_type='PAS')
    _, session = w.start(client, w.student('7304'))
    _violation(client, session)
    _violation(client, session)
    ExamSession.objects.filter(pk=session.pk).update(started_at=timezone.now() - timedelta(minutes=w.exam.duration + 1))

    res = _violation(client, session)
    session.refresh_from_db()
    assert session.violation_count == 2
    assert session.status == 'finished'
    assert res.headers.get('HX-Redirect') == '/student/dashboard/'


@pytest.mark.django_db
def test_daily_quiz_still_never_locks(client):
    w = World('uhtetap', exam_type='UH')
    _, session = w.start(client, w.student('7305'))
    for _ in range(4):
        _violation(client, session)
    session.refresh_from_db()
    assert (session.status, session.violation_count) == ('active', 4)
