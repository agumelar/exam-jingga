"""
Ringkasan Live Monitoring untuk Kurikulum: semua paket hari ini dan siswa yang perlu tindakan.

Dihitung sekali lalu disimpan di cache beberapa detik dan dipakai bersama semua perangkat yang membuka
halaman, jadi jumlah admin yang memantau tidak menambah beban database. Aksi sesi menghapus cache ini
supaya hasil Buka Kunci langsung terlihat.
"""
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Count, Q
from django.utils import timezone

from apps.exam_engine.eligibility import expected_students_for_exam
from apps.exam_engine.models import ExamSession
from apps.reports.models import StudentLogistic
from apps.schedules.models import Schedule

OVERVIEW_TTL_SECONDS = 10
OFFLINE_AFTER_SECONDS = 45


def _cache_key():
    return f'monitoring_overview:{timezone.localdate().isoformat()}'


def invalidate_overview():
    cache.delete(_cache_key())


def today_overview():
    data = cache.get(_cache_key())
    if data is None:
        data = _build_overview()
        cache.set(_cache_key(), data, OVERVIEW_TTL_SECONDS)
    return data


def _build_overview():
    now = timezone.now()
    first_schedule = {}
    for schedule in (Schedule.objects.filter(start_time__date=timezone.localdate(), exam__status='validated')
                     .select_related('exam', 'exam__subject', 'teacher')
                     .order_by('start_time', 'exam__subject__name', 'exam__level', 'teacher__full_name')):
        first_schedule.setdefault(schedule.exam_id, schedule)

    counts = {}
    for row in (ExamSession.objects.filter(schedule__exam_id__in=first_schedule.keys())
                .values('schedule__exam_id', 'status').annotate(n=Count('id'))):
        counts.setdefault(row['schedule__exam_id'], {})[row['status']] = row['n']

    packages = []
    for exam_id, schedule in first_schedule.items():
        by_status = counts.get(exam_id, {})
        started = sum(by_status.values())
        expected = expected_students_for_exam(schedule.exam).count()
        packages.append({
            'exam_id': exam_id,
            'schedule_id': schedule.id,
            'subject': schedule.exam.subject.name if schedule.exam.subject else schedule.exam.title,
            'level': schedule.exam.level,
            'teacher': schedule.teacher.full_name if schedule.teacher else '',
            'start': schedule.start_time,
            'end': schedule.end_time,
            'is_running': schedule.start_time <= now <= schedule.end_time,
            'expected': expected,
            'active': by_status.get('active', 0),
            'locked': by_status.get('locked', 0),
            'finished': by_status.get('finished', 0),
            'not_started': max(0, expected - started),
        })

    offline_before = now - timedelta(seconds=OFFLINE_AFTER_SECONDS)
    sessions = (ExamSession.objects.filter(schedule__exam_id__in=first_schedule.keys())
                .filter(Q(status='locked') | Q(status='active', schedule__end_time__gt=now)
                        & (Q(last_seen_at__lt=offline_before) | Q(last_seen_at__isnull=True)))
                .select_related('student', 'student__class_room', 'schedule__exam__subject'))
    sessions = list(sessions)
    rooms = dict(StudentLogistic.objects.filter(student_id__in=[s.student_id for s in sessions])
                 .values_list('student_id', 'room_name'))
    attention = [{
        'session_id': s.id,
        'reason': 'locked' if s.status == 'locked' else 'offline',
        'name': s.student.full_name,
        'nis': s.student.nis,
        'class_name': s.student.class_room.name if s.student.class_room else '-',
        'room': rooms.get(s.student_id, '-'),
        'subject': s.schedule.exam.subject.name if s.schedule.exam.subject else s.schedule.exam.title,
        'level': s.schedule.exam.level,
        'violations': s.violation_count,
        'last_seen': s.last_seen_at,
    } for s in sessions]
    attention.sort(key=lambda i: (i['reason'] != 'locked', i['subject'], i['class_name'], i['name']))
    return {'packages': packages, 'attention': attention, 'generated_at': now}
