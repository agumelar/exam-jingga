import hashlib
from datetime import date
import json
import uuid
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.files.storage import default_storage
from django.core.files.base import ContentFile
from django.db.models import Q, Avg, Max, Min, Count, Case, When, IntegerField
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse, HttpResponseNotModified, JsonResponse, HttpResponseForbidden
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.urls import reverse
from django.views import View
from django.views.decorators.http import require_POST

from apps.accounts.models import Role
from apps.core.models import SchoolSetting
from apps.master_data.models import Student, ClassRoom, Major, Subject, Teacher, TeacherAssignment
from apps.schedules.models import Exam, Schedule, ExamQuestion
from apps.exam_engine.models import ExamSession, StudentAnswer
from apps.exam_engine.utils import grade_exam_session
from apps.reports.models import StudentLogistic
from apps.reports.utils import (
    get_exam_related_schedules,
    get_student_best_session_map,
    calculate_distractor_analysis,
    auto_distribute_logistics,
    generate_exam_results_excel,
    generate_logistics_excel
)


from apps.accounts.policy import (
    can_manage_sessions,
    exams_visible_to,
    is_school_admin,
    is_staff_area_user,
    is_teacher,
    schedules_visible_to,
    teacher_of,
)
from apps.reports.session_actions import (SessionActionError, perform_session_action, reset_finished_sessions,
                                          restorable_reset_logs, restore_reset)
from apps.reports.answer_matrix import CP_MAX, build_answer_matrix
from apps.reports.question_scope import (QuestionScope, collaborative_authors, own_question_ids, part_scores,
                                         resolve_question_scope)
from apps.exam_engine.eligibility import expected_class_ids_for_exam, expected_students_for_exam
from apps.reports.utils import LogisticsCapacityError, place_unassigned_students
from apps.reports.monitoring_overview import invalidate_overview, today_overview
from apps.core.uploads import validated_image_extension


def get_user_role(user):
    """Helper to resolve user role safely."""
    if not user.is_authenticated:
        return ''
    if hasattr(user, 'role') and user.role:
        return str(user.role).lower()
    if user.is_superuser:
        return 'admin'
    return ''


def is_staff_or_admin(user):
    """Admin/kurikulum atau guru (area staf). Objek tetap dibatasi lewat exams_visible_to/schedules_visible_to."""
    return is_staff_area_user(user)


def _allowed_class_ids(user, exam):
    """None = semua kelas (admin); untuk guru hanya kelas yang ia ajar pada mapel paket ini."""
    if is_school_admin(user):
        return None
    teacher = teacher_of(user)
    if teacher is None:
        return []
    return list(TeacherAssignment.objects.filter(teacher=teacher, subject=exam.subject).values_list('class_room_id', flat=True))


# ==============================================================================
# 1. LIVE MONITORING & SESSION MANAGEMENT
# ==============================================================================

MONITORING_PAGE_SIZE = 50


def _parse_day(value):
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _schedules_of_day(visible, day):
    """Jadwal pada satu tanggal, satu per paket, urut jam mulai."""
    seen, result = set(), []
    for s in visible.filter(start_time__date=day).order_by('start_time', 'exam__subject__name', 'exam__level',
                                                            'teacher__full_name'):
        if s.exam_id not in seen:
            seen.add(s.exam_id)
            result.append(s)
    return result


def _default_schedule(schedules):
    """Yang sedang berlangsung, lalu yang akan datang terdekat, lalu yang terakhir selesai."""
    now = timezone.now()
    running = [s for s in schedules if s.start_time <= now <= s.end_time]
    upcoming = [s for s in schedules if s.start_time > now]
    return (running or upcoming or schedules[::-1])[0]


def _group_schedules(schedules):
    now = timezone.now()
    groups = [('Sedang berlangsung', []), ('Akan datang', []), ('Sudah selesai', [])]
    for s in schedules:
        idx = 0 if s.start_time <= now <= s.end_time else (1 if s.start_time > now else 2)
        groups[idx][1].append(s)
    return [(label, items) for label, items in groups if items]


def _requested_page(request):
    # Mengubah filter selalu kembali ke halaman 1
    if request.headers.get('HX-Trigger') == 'filter-form':
        return 1
    try:
        return max(1, int(request.GET.get('page', 1)))
    except ValueError:
        return 1


def _paginate(items, page):
    num_pages = max(1, -(-len(items) // MONITORING_PAGE_SIZE))
    page = min(max(1, page), num_pages)
    start = (page - 1) * MONITORING_PAGE_SIZE
    return {
        'participants': items[start:start + MONITORING_PAGE_SIZE],
        'page': page,
        'num_pages': num_pages,
        'filtered_count': len(items),
        'row_offset': start,
        'row_end': min(start + MONITORING_PAGE_SIZE, len(items)),
        'prev_page': page - 1 if page > 1 else None,
        'next_page': page + 1 if page < num_pages else None,
    }


class SessionMonitoringView(View):
    """
    Pusat Kendali Monitoring Ujian Real-Time.
    Memantau kehadiran dan status siswa yang sedang mengerjakan ujian.
    """
    def get(self, request, *args, **kwargs):
        if not is_staff_or_admin(request.user):
            return redirect('accounts:login')

        user_role = get_user_role(request.user)
        visible = schedules_visible_to(request.user).select_related(
            'exam', 'class_room', 'teacher', 'exam__subject'
        )

        selected_schedule_id = kwargs.get('schedule_id') or request.GET.get('schedule_id', '') or request.GET.get('schedule', '')
        selected_schedule = None
        if selected_schedule_id:
            selected_schedule_id = str(selected_schedule_id).strip()
            try:
                selected_schedule = visible.filter(id=selected_schedule_id).first()
            except Exception:
                selected_schedule = None

        # Pilihan jadwal hanya untuk satu hari (default hari ini), satu baris per paket
        day = _parse_day(request.GET.get('date'))
        if day is None:
            day = timezone.localtime(selected_schedule.start_time).date() if selected_schedule else timezone.localdate()
        schedules = _schedules_of_day(visible, day)
        if selected_schedule and selected_schedule.exam_id not in {s.exam_id for s in schedules}:
            selected_schedule = None
        if not selected_schedule and schedules:
            selected_schedule = _default_schedule(schedules)
        if selected_schedule:
            selected_schedule_id = str(selected_schedule.id)

        # Filters
        class_id = request.GET.get('class_id', '')
        room_name = request.GET.get('room_name', '')
        status_filter = request.GET.get('status', 'all')
        search_query = request.GET.get('q', '').strip()

        # Ambil data siswa & sesi
        data = self._get_monitoring_data(
            selected_schedule=selected_schedule,
            class_id=class_id,
            room_name=room_name,
            status_filter=status_filter,
            search_query=search_query,
            user=request.user,
            page=_requested_page(request),
        )

        all_classes = ClassRoom.objects.all().order_by('name')
        all_rooms = list(active_logistics().values_list('room_name', flat=True).distinct().order_by('room_name'))
        if not all_rooms:
            all_rooms = list(Schedule.objects.exclude(room_name__isnull=True).exclude(room_name='').values_list('room_name', flat=True).distinct().order_by('room_name'))

        context = {
            'active_menu': 'sesi',
            'page_title': 'Session Monitoring',
            'page_subtitle': 'Real-time CBT Exam Control Center',
            'schedules': schedules,
            'schedule_groups': _group_schedules(schedules),
            'selected_day': day,
            'selected_schedule': selected_schedule,
            'selected_schedule_id': selected_schedule_id,
            'classes': all_classes,
            'rooms': all_rooms,
            'filter_class_id': class_id,
            'filter_room_name': room_name,
            'filter_status': status_filter,
            'search_query': search_query,
            'user_role': user_role,
            'can_manage_sessions': can_manage_sessions(request.user),
            **data
        }

        # If HTMX request, render only table partial
        if request.headers.get('HX-Request') and not request.headers.get('HX-Boosted'):
            return render(request, 'reports/partials/monitoring_table.html', context)

        return render(request, 'reports/session_management.html', context)

    def _get_monitoring_data(self, selected_schedule, class_id, room_name, status_filter, search_query, user, page=1):
        if not selected_schedule:
            return {
                'total_count': 0,
                'active_count': 0,
                'locked_count': 0,
                'finished_count': 0,
                'not_started_count': 0,
                'class_options': [],
                **_paginate([], 1),
            }

        exam = selected_schedule.exam
        related_sch_ids = list(exam.schedules.values_list('id', flat=True)) if exam else [selected_schedule.id]

        students_qs = expected_students_for_exam(exam, _allowed_class_ids(user, exam))
        class_options = sorted({(s.class_room_id, s.class_room.name) for s in students_qs if s.class_room_id},
                               key=lambda c: c[1])

        if class_id:
            students_qs = students_qs.filter(class_room_id=class_id)

        if search_query:
            students_qs = students_qs.filter(
                Q(full_name__icontains=search_query) | Q(nis__icontains=search_query)
            )

        students = list(students_qs.order_by('full_name'))
        student_ids = [s.id for s in students]

        # Ambil logistik ruangan
        logistics_map = {
            str(l.student_id): l for l in StudentLogistic.objects.filter(student_id__in=student_ids)
        }

        # Filter by room
        if room_name and room_name != 'all':
            students = [s for s in students if logistics_map.get(str(s.id)) and logistics_map[str(s.id)].room_name == room_name]

        # Tarik sesi ujian terkait
        sessions_qs = ExamSession.objects.filter(
            schedule_id__in=related_sch_ids,
            student_id__in=student_ids
        ).select_related('student', 'schedule').order_by('-started_at')

        session_map = {}
        for s in sessions_qs:
            sid = str(s.student_id)
            if sid not in session_map:
                session_map[sid] = s
            else:
                curr = session_map[sid]
                if s.status == 'finished' and curr.status != 'finished':
                    session_map[sid] = s
                elif s.status == 'locked' and curr.status == 'active':
                    session_map[sid] = s

        # Build participant list with live stats
        participants = []
        active_cnt = 0
        locked_cnt = 0
        finished_cnt = 0
        not_started_cnt = 0

        for s in students:
            sid = str(s.id)
            session = session_map.get(sid)
            logistic = logistics_map.get(sid)

            if not session:
                status = 'not_started'
                status_label = 'Belum Mulai'
                status_badge = 'bg-stone-100 text-stone-600 dark:bg-stone-800 dark:text-stone-400'
                not_started_cnt += 1
            elif session.status == 'active':
                status = 'active'
                status_label = 'Mengerjakan'
                status_badge = 'bg-blue-100 text-blue-700 dark:bg-blue-950/40 dark:text-blue-400 font-bold'
                active_cnt += 1
            elif session.status == 'locked':
                status = 'locked'
                status_label = 'Terkunci'
                status_badge = 'bg-red-100 text-red-700 dark:bg-red-950/40 dark:text-red-400 font-bold'
                locked_cnt += 1
            elif session.status == 'finished':
                status = 'finished'
                status_label = 'Selesai'
                status_badge = 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-400 font-bold'
                finished_cnt += 1
            else:
                status = session.status
                status_label = session.status
                status_badge = 'bg-stone-100 text-stone-600'

            last_seen = session.last_seen_at if session else None
            item = {
                'student': s,
                'session': session,
                'is_offline': bool(session and session.status == 'active' and (
                    not last_seen or (timezone.now() - last_seen).total_seconds() > 45
                )),
                'logistic': logistic,
                'status': status,
                'status_label': status_label,
                'status_badge': status_badge,
                'room_name': logistic.room_name if logistic else (selected_schedule.room_name or '-'),
                'session_name': logistic.session_name if logistic else f"Sesi {selected_schedule.session_no}",
            }

            if status_filter == 'all' or status_filter == status:
                participants.append(item)

        # Yang perlu tindakan paling atas: terkunci, koneksi terputus, mengerjakan, belum mulai, selesai
        order = {'locked': 0, 'active': 2, 'not_started': 3, 'finished': 4}
        participants.sort(key=lambda p: (1 if p['is_offline'] else order.get(p['status'], 5), p['student'].full_name))

        return {
            'class_options': class_options,
            **_paginate(participants, page),
            'total_count': len(students),
            'active_count': active_cnt,
            'locked_count': locked_cnt,
            'finished_count': finished_cnt,
            'not_started_count': not_started_cnt,
        }


class SessionMonitoringTableView(SessionMonitoringView):
    """HTMX Polling endpoint for the live table."""
    def get(self, request, *args, **kwargs):
        if not is_staff_or_admin(request.user):
            return HttpResponseForbidden("Unauthorized")

        user_role = get_user_role(request.user)
        selected_schedule_id = kwargs.get('schedule_id') or request.GET.get('schedule_id', '') or request.GET.get('schedule', '')
        selected_schedule = None
        if selected_schedule_id:
            try:
                selected_schedule = schedules_visible_to(request.user).select_related('exam', 'class_room').get(
                    id=uuid.UUID(str(selected_schedule_id))
                )
            except (Schedule.DoesNotExist, ValueError):
                raise Http404

        class_id = request.GET.get('class_id', '')
        room_name = request.GET.get('room_name', '')
        status_filter = request.GET.get('status', 'all')
        search_query = request.GET.get('q', '').strip()

        data = self._get_monitoring_data(
            selected_schedule=selected_schedule,
            class_id=class_id,
            room_name=room_name,
            status_filter=status_filter,
            search_query=search_query,
            user=request.user,
            page=_requested_page(request),
        )

        context = {
            'selected_schedule': selected_schedule,
            'selected_schedule_id': selected_schedule_id,
            'filter_class_id': class_id,
            'filter_room_name': room_name,
            'filter_status': status_filter,
            'search_query': search_query,
            'user_role': user_role,
            'can_manage_sessions': can_manage_sessions(request.user),
            **data
        }
        # Sidik isi tabel: bila sama dengan yang sudah dimiliki browser, jawab 304 tanpa merender ratusan kartu
        etag = '"%s"' % _monitoring_fingerprint(request, selected_schedule_id, data)
        # Nginx gzip mengubah ETag menjadi W/"..."; browser mengirim balik bentuk itu
        sent = [t.strip().removeprefix('W/') for t in request.headers.get('If-None-Match', '').split(',')]
        if etag in sent:
            response = HttpResponseNotModified()
        else:
            response = render(request, 'reports/partials/monitoring_table.html', context)
        response['ETag'] = etag
        response['Cache-Control'] = 'private, no-cache'
        return response


def _monitoring_fingerprint(request, schedule_id, data):
    rows = [(str(p['student'].id), p['status'], p['is_offline'], p['room_name'], getattr(p['student'], 'photo_etag', ''),
             p['session'].violation_count if p['session'] else None,
             p['session'].score if p['session'] else None) for p in data['participants']]
    raw = json.dumps([str(request.user.pk), str(schedule_id), request.GET.urlencode(), data['total_count'],
                      data['page'], data['num_pages'], data['locked_count'], data['active_count'],
                      data['finished_count'], data['not_started_count'], rows])
    return hashlib.sha1(raw.encode()).hexdigest()


class SessionMonitoringOverviewView(View):
    """Ringkasan semua paket hari ini dan daftar siswa yang perlu tindakan (dicache bersama, lihat monitoring_overview)."""
    def get(self, request, *args, **kwargs):
        if not is_school_admin(request.user):
            return HttpResponseForbidden("Hanya admin dan kurikulum.")
        context = {**today_overview(), 'can_manage_sessions': can_manage_sessions(request.user)}
        return render(request, 'reports/partials/monitoring_overview.html', context)


ACTION_DONE_MESSAGES = {
    'unlock': "Kunci sesi {name} dibuka.",
    'reset': "Sesi {name} di-reset; siswa bisa memasukkan token lagi.",
    'force_submit': "Sesi {name} diselesaikan dan dinilai.",
}


def _session_action(request, session_id, action):
    if not can_manage_sessions(request.user):
        return HttpResponseForbidden("Hanya admin dan kurikulum yang bisa mengubah sesi siswa.")
    reason = request.POST.get('reason') or request.headers.get('HX-Prompt', '')
    try:
        session = perform_session_action(session_id, action, request.user, reason)
    except SessionActionError as exc:
        response = HttpResponse(exc.message, status=exc.status)
        response['HX-Reswap'] = 'none'
        response['HX-Trigger'] = json.dumps({'showToast': {'message': exc.message, 'level': 'error'}})
        return response

    invalidate_overview()
    message = ACTION_DONE_MESSAGES[action].format(name=session.student.full_name)
    if request.headers.get('HX-Request'):
        response = HttpResponse('')
        response['HX-Trigger'] = json.dumps({'showToast': {'message': message, 'level': 'success'}, 'refreshMonitoring': True})
        return response
    messages.success(request, message)
    return redirect('reports:session_monitoring')


@require_POST
def session_unlock_action(request, session_id):
    return _session_action(request, session_id, 'unlock')


@require_POST
def session_reset_action(request, session_id):
    return _session_action(request, session_id, 'reset')


@require_POST
def session_force_submit_action(request, session_id):
    return _session_action(request, session_id, 'force_submit')


# ==============================================================================
# 2. EXAM RESULTS & RECAPITULATION
# ==============================================================================

def _annotated_results_exams(user):
    """Daftar seluruh paket ujian yang boleh dilihat beserta jumlah siswa selesai & rata-rata nilai."""
    qs = (
        exams_visible_to(user)
        .select_related('subject', 'teacher')
        .prefetch_related('schedules__teacher')
        .annotate(
            finished_count=Count(
                'schedules__exam_sessions',
                filter=Q(schedules__exam_sessions__status='finished'),
                distinct=True,
            ),
            avg_score=Avg(
                'schedules__exam_sessions__score',
                filter=Q(schedules__exam_sessions__status='finished'),
            ),
            has_results=Case(
                When(finished_count__gt=0, then=1),
                default=0,
                output_field=IntegerField(),
            ),
        )
        .order_by('-has_results', '-created_at')
    )
    exams = list(qs)
    # Paket PAS dibuat Kurikulum (exam.teacher) dan jadwalnya per jenjang tanpa kelas, jadi label diambil dari
    # guru di jadwal dan kelas sasaran paket, agar paket satu mapel-jenjang bisa dibedakan.
    class_names = dict(ClassRoom.objects.values_list('id', 'name'))
    for ex in exams:
        names = sorted(class_names[c] for c in expected_class_ids_for_exam(ex) if c in class_names)
        if len(names) > 3:
            ex.class_summary = f"{', '.join(names[:3])} +{len(names) - 3}"
        elif names:
            ex.class_summary = ', '.join(names)
        else:
            ex.class_summary = f"Kelas {ex.level}" if ex.level else 'Semua Kelas'
        teachers = sorted({sch.teacher.full_name for sch in ex.schedules.all() if sch.teacher_id})
        ex.teacher_names = ', '.join(teachers) or (ex.teacher.full_name if ex.teacher else '')
    return exams


class ExamResultsListView(View):
    """Halaman indeks hasil ujian agar admin/guru mudah memilih paket (terutama yang sudah ada nilai)."""
    def get(self, request):
        if not is_staff_or_admin(request.user):
            return redirect('accounts:login')

        selected_exam_id = request.GET.get('exam_id')
        if selected_exam_id:
            try:
                return redirect('reports:exam_results_detail', exam_id=uuid.UUID(selected_exam_id))
            except ValueError:
                raise Http404

        all_exams = _annotated_results_exams(request.user)
        total_exams_count = len(all_exams)
        with_results_count = sum(1 for e in all_exams if e.finished_count > 0)

        search_query = request.GET.get('q', '').strip()
        level_filter = request.GET.get('level', '').strip()
        scope = request.GET.get('scope', '').strip().lower()
        if scope not in ('with_results', 'all'):
            scope = 'with_results' if with_results_count > 0 else 'all'

        filtered = all_exams
        if scope == 'with_results':
            filtered = [e for e in filtered if e.finished_count > 0]
        if level_filter.isdigit():
            lvl_int = int(level_filter)
            filtered = [e for e in filtered if e.level == lvl_int]
        if search_query:
            needle = search_query.lower()
            filtered = [
                e for e in filtered
                if (
                    needle in (e.title or '').lower()
                    or needle in (e.subject.name if e.subject else '').lower()
                    or needle in (e.teacher_names or '').lower()
                    or needle in (e.class_summary or '').lower()
                )
            ]

        context = {
            'active_menu': 'hasil_ujian',
            'page_title': 'Rekapitulasi Hasil Ujian',
            'page_subtitle': 'Daftar Paket Ujian & Capaian Nilai Siswa',
            'exams': filtered,
            'total_exams_count': total_exams_count,
            'with_results_count': with_results_count,
            'selected_scope': scope,
            'selected_level': level_filter,
            'search_query': search_query,
            'levels': [10, 11, 12],
        }
        return render(request, 'reports/exam_results_list.html', context)


def _counts(session, parts):
    """Benar, terjawab, jumlah soal, nilai sesi; parts (part_scores) dipakai bila laporan disaring per guru."""
    if session is None:
        return 0, 0, 0, 0.0
    if parts is None:
        return session.correct_n, session.answered_n, session.total_n, round(session.score or 0, 1)
    p = parts.get(session.id) or {'correct': 0, 'answered': 0, 'total': 0, 'score': 0.0}
    return p['correct'], p['answered'], p['total'], p['score']


class ExamResultsView(View):
    """
    Tampilan Detail Hasil Ujian & Rekapitulasi Nilai per Siswa & Kelas.
    """
    def get(self, request, exam_id):
        if not is_staff_or_admin(request.user):
            return redirect('accounts:login')

        exam = get_object_or_404(exams_visible_to(request.user).select_related('subject', 'teacher'), id=exam_id)
        allowed_class_ids = _allowed_class_ids(request.user, exam)

        # Tarik semua jadwal terkait
        related_schedules = exam.schedules.all()
        related_sch_ids = list(related_schedules.values_list('id', flat=True))

        students_qs = expected_students_for_exam(exam, allowed_class_ids)
        kkm = SchoolSetting.get_settings().kkm

        # Filters
        class_filter = request.GET.get('class_name', 'Semua Kelas')
        search_query = request.GET.get('q', '').strip()
        status_filter = request.GET.get('status', 'all').strip().lower()
        if status_filter not in ('all', 'finished', 'ended_locked', 'active', 'locked', 'not_started'):
            status_filter = 'all'

        if class_filter and class_filter != 'Semua Kelas':
            students_qs = students_qs.filter(class_room__name=class_filter)

        if search_query:
            students_qs = students_qs.filter(
                Q(full_name__icontains=search_query) | Q(nis__icontains=search_query)
            )

        students = list(students_qs.order_by('class_room__name', 'full_name'))
        available_classes = sorted({s.class_room.name for s in expected_students_for_exam(exam, allowed_class_ids) if s.class_room})

        # Map sesi terbaik per siswa
        session_map = get_student_best_session_map(exam, related_sch_ids)
        can_reset = can_manage_sessions(request.user) and not exam.archived_at
        restorable = restorable_reset_logs(exam) if can_reset else {}
        scope = resolve_question_scope(exam, request.user, request.GET.get('guru'))
        parts = part_scores([se.id for se in session_map.values()], scope.question_ids) if scope.is_scoped else None

        # Hitung statistik
        participants_data = []
        scores_list = []
        completed_count = 0

        for s in students:
            sid = str(s.id)
            session = session_map.get(sid)
            is_finished = session and session.status == 'finished'
            correct_cnt, answered_cnt, total_cnt, part_score = _counts(session, parts)
            score = part_score if is_finished else 0.0

            if is_finished:
                completed_count += 1
                scores_list.append(score)

            wrong_cnt = max(0, answered_cnt - correct_cnt)
            blank_cnt = max(0, total_cnt - answered_cnt)

            status_key = session.status if session else 'not_started'
            status_label = 'Belum Mulai'
            status_badge = 'bg-stone-100 text-stone-600 dark:bg-stone-800 dark:text-stone-400'
            if session:
                if session.status == 'finished':
                    status_label = 'Selesai'
                    status_badge = 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-400'
                elif session.status == 'locked':
                    status_label = 'Terkunci'
                    status_badge = 'bg-red-100 text-red-700 dark:bg-red-950/40 dark:text-red-400'
                elif session.status == 'active':
                    status_label = 'Mengerjakan'
                    status_badge = 'bg-blue-100 text-blue-700 dark:bg-blue-950/40 dark:text-blue-400'

            participants_data.append({
                'student': s,
                'nis': s.nis,
                'full_name': s.full_name,
                'class_name': s.class_room.name if s.class_room else '-',
                'session': session,
                'is_finished': is_finished,
                'score': score,
                'package_score': round(session.score or 0, 1) if is_finished and parts is not None else None,
                'correct_count': correct_cnt,
                'wrong_count': wrong_cnt,
                'blank_count': blank_cnt,
                'status_key': status_key,
                'status_label': status_label,
                'status_badge': status_badge,
                'is_passed': score >= kkm and is_finished,
                'ended_locked': bool(is_finished and session.ended_locked),
                'restore_log': restorable.get(s.id) if not session else None,
            })

        total_students = len(students)
        avg_score = round(sum(scores_list) / len(scores_list), 1) if scores_list else 0.0
        highest_score = max(scores_list) if scores_list else 0.0
        lowest_score = min(scores_list) if scores_list else 0.0
        passed_count = sum(1 for p in participants_data if p['is_passed'])
        pass_rate = round((passed_count / completed_count) * 100, 1) if completed_count > 0 else 0.0

        if status_filter == 'ended_locked':
            participants_data = [p for p in participants_data if p['ended_locked']]
        elif status_filter != 'all':
            participants_data = [p for p in participants_data if p['status_key'] == status_filter]

        stats = {
            'avg': avg_score,
            'highest': highest_score,
            'lowest': lowest_score,
            'completed': completed_count,
            'total': total_students,
            'pass_rate': pass_rate,
            'passed_count': passed_count,
            'kkm': kkm,
        }

        analysis = calculate_distractor_analysis(
            exam, related_sch_ids, student_ids=None if allowed_class_ids is None else [s.id for s in students],
            question_ids=scope.question_ids,
        )

        now = timezone.now()
        context = {
            'can_reset': can_reset,
            'schedule_open': exam.schedules.filter(end_time__gt=now).exists(),
            'scope': scope,
            'scope_guru': str(scope.teacher.id) if scope.teacher and scope.can_pick else '',
            'scope_question_count': len(scope.question_ids) if scope.is_scoped else None,
            'package_question_count': exam.exam_questions.count(),
            'active_menu': 'hasil_ujian',
            'page_title': f"Hasil Ujian: {exam.title}",
            'page_subtitle': f"{exam.subject.name if exam.subject else 'Umum'} | {exam.exam_type}",
            'exam': exam,
            'participants': participants_data,
            'stats': stats,
            'analysis': analysis['analysis_data'],
            'total_finished': analysis['total_finished'],
            'available_classes': available_classes,
            'selected_class': class_filter,
            'selected_status': status_filter,
            'search_query': search_query,
            'active_tab': request.GET.get('tab', 'rekap'),
            'all_exams': _annotated_results_exams(request.user),
        }
        return render(request, 'reports/exam_results.html', context)


def _results_redirect(exam, request):
    tab = request.POST.get('next_query', '')
    url = reverse('reports:exam_results_detail', args=[exam.id])
    return redirect(f"{url}?{tab}" if tab else url)


@require_POST
def exam_results_reset(request, exam_id):
    """Reset nilai siswa terpilih di Rekap Nilai agar bisa ikut susulan (admin/kurikulum)."""
    if not can_manage_sessions(request.user):
        return HttpResponseForbidden("Hanya admin dan kurikulum yang bisa me-reset nilai.")
    exam = get_object_or_404(exams_visible_to(request.user), id=exam_id)
    try:
        done = reset_finished_sessions(exam, request.POST.getlist('session_ids'), request.user, request.POST.get('reason'))
    except SessionActionError as exc:
        return HttpResponse(exc.message, status=exc.status)
    invalidate_overview()
    messages.success(request, f"{len(done)} nilai di-reset. Siswa bisa mengerjakan ulang saat jadwal susulan dibuka.")
    return _results_redirect(exam, request)


@require_POST
def exam_results_restore(request, exam_id, log_id):
    """Batalkan reset nilai: sesi, lembar jawaban, dan nilai lama dikembalikan."""
    if not can_manage_sessions(request.user):
        return HttpResponseForbidden("Hanya admin dan kurikulum yang bisa memulihkan nilai.")
    exam = get_object_or_404(exams_visible_to(request.user), id=exam_id)
    try:
        session = restore_reset(exam, log_id, request.user, request.POST.get('reason'))
    except SessionActionError as exc:
        return HttpResponse(exc.message, status=exc.status)
    invalidate_overview()
    messages.success(request, f"Nilai {session.student.full_name} dipulihkan ({session.score:g}).")
    return _results_redirect(exam, request)


class ExamResultsAnswersView(View):
    """Isi tab Jawaban Siswa (dimuat HTMX saat tab dibuka): benar/salah per soal, ringkasan CP, soal yang salah."""
    def get(self, request, exam_id):
        if not is_staff_or_admin(request.user):
            return HttpResponseForbidden("Unauthorized")

        exam = get_object_or_404(exams_visible_to(request.user).select_related('subject'), id=exam_id)
        allowed_class_ids = _allowed_class_ids(request.user, exam)
        all_students = expected_students_for_exam(exam, allowed_class_ids)

        class_filter = request.GET.get('class_name', 'Semua Kelas')
        search_query = request.GET.get('q', '').strip()
        students_qs = all_students
        if class_filter and class_filter != 'Semua Kelas':
            students_qs = students_qs.filter(class_room__name=class_filter)
        if search_query:
            students_qs = students_qs.filter(Q(full_name__icontains=search_query) | Q(nis__icontains=search_query))
        students = list(students_qs.select_related('class_room').order_by('class_room__name', 'full_name'))

        session_map = get_student_best_session_map(exam, list(exam.schedules.values_list('id', flat=True)))
        scope = resolve_question_scope(exam, request.user, request.GET.get('guru'))
        matrix = build_answer_matrix(exam, students, session_map, kkm=SchoolSetting.get_settings().kkm,
                                     question_ids=scope.question_ids)
        page = _paginate(matrix['rows'], _requested_page(request))

        return render(request, 'reports/partials/answers_tab.html', {
            'exam': exam,
            'matrix': matrix,
            'rows': page['participants'],
            'page': page,
            'cp_max': CP_MAX,
            'scope_guru': str(scope.teacher.id) if scope.teacher and scope.can_pick else '',
            'scoped': scope.is_scoped,
        })


class ExamResultsAnswerDetailView(View):
    """Rincian satu siswa di tab Jawaban Siswa (ringkasan CP dan soal yang salah), diambil saat namanya diklik."""
    def get(self, request, exam_id, student_id):
        if not is_staff_or_admin(request.user):
            return HttpResponseForbidden("Unauthorized")

        exam = get_object_or_404(exams_visible_to(request.user).select_related('subject'), id=exam_id)
        student = get_object_or_404(
            expected_students_for_exam(exam, _allowed_class_ids(request.user, exam)).select_related('class_room'),
            id=student_id,
        )
        session_map = get_student_best_session_map(exam, list(exam.schedules.values_list('id', flat=True)))
        scope = resolve_question_scope(exam, request.user, request.GET.get('guru'))
        matrix = build_answer_matrix(exam, [student], session_map, kkm=SchoolSetting.get_settings().kkm,
                                     question_ids=scope.question_ids)
        return render(request, 'reports/partials/answers_detail.html', {
            'matrix': matrix,
            'r': matrix['rows'][0] if matrix['rows'] else None,
        })


class ExamResultsExportView(View):
    """Download Rekap Hasil Ujian (.xlsx) via openpyxl."""
    def get(self, request, exam_id):
        if not is_staff_or_admin(request.user):
            return HttpResponseForbidden("Unauthorized")

        exam = get_object_or_404(exams_visible_to(request.user).select_related('subject', 'teacher'), id=exam_id)
        return build_exam_results_export(exam, _allowed_class_ids(request.user, exam),
                                         scope=resolve_question_scope(exam, request.user, request.GET.get('guru')))


def build_exam_results_export(exam, allowed_class_ids=None, scope=None):
    """
    Rekap nilai dan analisis butir sebagai file Excel (dipakai unduhan dan backup sebelum hapus permanen).
    scope (question_scope): di paket kolaboratif, file guru hanya berisi soal buatannya dengan nilai dari soal itu
    plus nilai paket sebagai pembanding; file lengkap (Kurikulum, admin, arsip) mendapat kolom nilai per guru.
    """
    if scope is None:
        scope = QuestionScope(teachers=collaborative_authors(exam), can_pick=True)
    related_sch_ids = list(exam.schedules.values_list('id', flat=True))
    students_qs = expected_students_for_exam(exam, allowed_class_ids)

    students = list(students_qs.order_by('class_room__name', 'full_name'))
    session_map = get_student_best_session_map(exam, related_sch_ids)
    session_ids = [se.id for se in session_map.values()]
    parts = part_scores(session_ids, scope.question_ids) if scope.is_scoped else None

    extra_columns, extra_sources, scope_note = [], [], None
    if scope.is_scoped:
        total = exam.exam_questions.count()
        scope_note = (f"Bagian {scope.teacher.full_name}: {len(scope.question_ids)} dari {total} soal paket. "
                      f"Nilai Akhir dihitung dari soal-soal ini; Nilai Paket dari semua soal.")
        extra_columns.append(f"Nilai Paket ({total} soal)")
        extra_sources.append(None)
    else:
        for t in scope.teachers:
            qids = own_question_ids(exam, t)
            extra_columns.append(f"Nilai {t.full_name} ({len(qids)} soal)")
            extra_sources.append(part_scores(session_ids, qids))

    participants_data = []
    for s in students:
        session = session_map.get(str(s.id))
        is_fin = bool(session and session.status == 'finished')
        correct, answered, total_n, score = _counts(session, parts)
        extra = []
        for source in extra_sources:
            if not is_fin:
                extra.append(None)
            elif source is None:
                extra.append(round(session.score or 0, 1))
            else:
                extra.append((source.get(session.id) or {}).get('score', 0.0))
        participants_data.append({
            'nis': s.nis,
            'full_name': s.full_name,
            'class_name': s.class_room.name if s.class_room else '-',
            'status_label': (('Selesai (terkunci sampai habis)' if session.ended_locked else 'Selesai') if is_fin
                             else (session.get_status_display() if session else 'Belum Mulai')),
            'correct_count': correct,
            'wrong_count': max(0, answered - correct),
            'blank_count': max(0, total_n - answered),
            'score': score if is_fin else 0.0,
            'is_finished': is_fin,
            'extra': extra,
        })

    analysis_dict = calculate_distractor_analysis(
        exam, related_sch_ids, student_ids=None if allowed_class_ids is None else [s.id for s in students],
        question_ids=scope.question_ids,
    )
    kkm = SchoolSetting.get_settings().kkm
    matrix = build_answer_matrix(exam, students, session_map, kkm=kkm, question_ids=scope.question_ids)
    return generate_exam_results_excel(exam, participants_data, analysis_dict['analysis_data'],
                                       kkm=kkm, answer_matrix=matrix,
                                       extra_columns=extra_columns, scope_note=scope_note)


class DistractorAnalysisView(View):
    """Standalone page / view for Analisis Butir Soal & Sebaran Pengecoh."""
    def get(self, request, exam_id):
        if not is_staff_or_admin(request.user):
            return redirect('accounts:login')

        exam = get_object_or_404(exams_visible_to(request.user).select_related('subject', 'teacher'), id=exam_id)
        allowed_class_ids = _allowed_class_ids(request.user, exam)
        analysis = calculate_distractor_analysis(
            exam, student_ids=None if allowed_class_ids is None else list(
                expected_students_for_exam(exam, allowed_class_ids).values_list('id', flat=True))
        )

        context = {
            'active_menu': 'hasil_ujian',
            'page_title': f"Analisis Butir Soal: {exam.title}",
            'page_subtitle': f"Sebaran Pengecoh & Daya Pembeda Soal CBT",
            'exam': exam,
            'analysis': analysis['analysis_data'],
            'total_finished': analysis['total_finished'],
            'questions_count': analysis['questions_count'],
        }
        return render(request, 'reports/distractor_analysis.html', context)


# ==============================================================================
# 3. PRINTABLE EXAM CARDS & ATTENDANCE LISTS
# ==============================================================================

def active_logistics():
    """Pembagian ruang siswa aktif saja; siswa yang keluar tidak ikut dihitung, dicetak, atau diekspor."""
    return StudentLogistic.objects.filter(student__status='aktif')


class ExamCardsView(View):
    """
    Cetak Kartu Peserta Ujian Siswa (Exam Cards).
    Mendukung filter Ruang, Sesi, dan Kelas dengan tata letak cetak A4.
    """
    def get(self, request):
        if not is_school_admin(request.user):
            return redirect('accounts:login')

        settings = SchoolSetting.get_settings()
        filter_room = request.GET.get('room', 'all')
        filter_session = request.GET.get('session', 'all')
        filter_class = request.GET.get('class_id', 'all')

        logistics_qs = active_logistics().select_related('student', 'student__class_room', 'student__major').order_by('room_name', 'session_name', 'student__full_name')

        if filter_room != 'all' and filter_room:
            logistics_qs = logistics_qs.filter(room_name=filter_room)
        if filter_session != 'all' and filter_session:
            logistics_qs = logistics_qs.filter(session_name=filter_session)
        if filter_class != 'all' and filter_class:
            logistics_qs = logistics_qs.filter(student__class_room_id=filter_class)

        logistics = list(logistics_qs)

        all_rooms = list(active_logistics().values_list('room_name', flat=True).distinct().order_by('room_name'))
        all_sessions = list(active_logistics().values_list('session_name', flat=True).distinct().order_by('session_name'))
        all_classes = ClassRoom.objects.all().order_by('name')

        context = {
            'active_menu': 'kartu_peserta',
            'page_title': 'Kartu Peserta Ujian',
            'page_subtitle': f'Tahun Pelajaran {settings.academic_year}',
            'settings': settings,
            'students': logistics,
            'rooms': all_rooms,
            'sessions': all_sessions,
            'classes': all_classes,
            'filter_room': filter_room,
            'filter_session': filter_session,
            'filter_class': filter_class,
            'is_print_mode': request.GET.get('print', 'false') == 'true',
        }
        return render(request, 'reports/exam_cards.html', context)


class AttendanceListView(View):
    """
    Cetak Daftar Hadir Ujian & Berita Acara Pelaksanaan (Attendance List).
    Format 1: Daftar Hadir Pengawas (Tanda Tangan Zig-zag).
    Format 2: Daftar Peserta Ruangan (Tempelan Pintu).
    """
    def get(self, request):
        if not is_school_admin(request.user):
            return redirect('accounts:login')

        settings = SchoolSetting.get_settings()
        filter_room = request.GET.get('room', 'all')
        filter_session = request.GET.get('session', 'all')
        print_type = request.GET.get('type', 'attendance')  # 'attendance' or 'door'

        logistics_qs = active_logistics().select_related('student', 'student__class_room', 'student__major').order_by('room_name', 'session_name', 'student__full_name')

        if filter_room != 'all' and filter_room:
            logistics_qs = logistics_qs.filter(room_name=filter_room)
        if filter_session != 'all' and filter_session:
            logistics_qs = logistics_qs.filter(session_name=filter_session)

        logistics = list(logistics_qs)

        # Grouping by (room_name, session_name)
        groups = {}
        for item in logistics:
            key = f"{item.room_name}_{item.session_name}"
            if key not in groups:
                groups[key] = {
                    'room_name': item.room_name,
                    'session_name': item.session_name,
                    'students': []
                }
            groups[key]['students'].append(item)

        all_rooms = list(active_logistics().values_list('room_name', flat=True).distinct().order_by('room_name'))
        all_sessions = list(active_logistics().values_list('session_name', flat=True).distinct().order_by('session_name'))

        context = {
            'active_menu': 'daftar_hadir',
            'page_title': 'Daftar Hadir Ujian',
            'page_subtitle': 'Cetak Berita Acara & Daftar Hadir Pengawas Ruang',
            'settings': settings,
            'groups': list(groups.values()),
            'students_count': len(logistics),
            'rooms': all_rooms,
            'sessions': all_sessions,
            'filter_room': filter_room,
            'filter_session': filter_session,
            'print_type': 'door' if print_type == 'door' else 'attendance',
            'is_print_mode': request.GET.get('print', 'false') == 'true',
        }
        return render(request, 'reports/attendance_list.html', context)


# ==============================================================================
# 4. LOGISTICS ALLOCATION & MANAGEMENT
# ==============================================================================

class LogisticsView(View):
    """
    Manajemen Penempatan & Alokasi Ruang serta Sesi Siswa.
    Mendukung pengocokan otomatis (auto-shuffle) dan export Excel.
    """
    def get(self, request):
        if not is_school_admin(request.user):
            return redirect('accounts:login')

        total_active_students = Student.objects.filter(status='aktif').count()
        logistics_count = active_logistics().values('student').distinct().count()
        unassigned_count = Student.objects.filter(status='aktif', logistics__isnull=True).count()

        filter_room = request.GET.get('room', 'all')
        filter_session = request.GET.get('session', 'all')
        search_query = request.GET.get('q', '').strip()

        logistics_qs = active_logistics().select_related('student', 'student__class_room', 'student__major').order_by('room_name', 'session_name', 'student__full_name')

        if filter_room != 'all' and filter_room:
            logistics_qs = logistics_qs.filter(room_name=filter_room)
        if filter_session != 'all' and filter_session:
            logistics_qs = logistics_qs.filter(session_name=filter_session)
        if search_query:
            logistics_qs = logistics_qs.filter(
                Q(student__full_name__icontains=search_query) | Q(student__nis__icontains=search_query)
            )

        all_rooms = list(active_logistics().values_list('room_name', flat=True).distinct().order_by('room_name'))
        all_sessions = list(active_logistics().values_list('session_name', flat=True).distinct().order_by('session_name'))
        classes = ClassRoom.objects.all().order_by('name')

        context = {
            'active_menu': 'sesi',
            'page_title': 'Logistik & Sesi Ruangan',
            'page_subtitle': 'Otomatisasi Penempatan Ruang & Sesi Ujian Siswa',
            'total_active_students': total_active_students,
            'allocated_count': logistics_count,
            'unassigned_count': unassigned_count,
            'logistics': logistics_qs,
            'rooms': all_rooms,
            'sessions': all_sessions,
            'classes': classes,
            'filter_room': filter_room,
            'filter_session': filter_session,
            'search_query': search_query,
        }
        return render(request, 'reports/logistics.html', context)


@require_POST
def logistics_generate_action(request):
    """Endpoint untuk generate dan kocok alokasi ruang & sesi siswa."""
    if not is_school_admin(request.user):
        return JsonResponse({'success': False, 'message': 'Akses ditolak'}, status=403)

    try:
        levels_raw = request.POST.getlist('levels')
        if not levels_raw:
            # Check comma separated or single field
            levels_str = request.POST.get('levels', '')
            levels = [int(x.strip()) for x in levels_str.split(',') if x.strip().isdigit()]
        else:
            levels = [int(x) for x in levels_raw if str(x).isdigit()]

        if not levels:
            levels = [10, 11, 12]

        room_count = int(request.POST.get('room_count', 1))
        capacity = int(request.POST.get('capacity', 36))
        sessions_count = int(request.POST.get('sessions_count', 2))

        settings = SchoolSetting.get_settings()
        exam_period = f"{settings.exam_name} {settings.academic_year}"

        try:
            allocated = auto_distribute_logistics(
                levels=levels,
                room_count=room_count,
                capacity=capacity,
                sessions_count=sessions_count,
                exam_period=exam_period
            )
        except LogisticsCapacityError as exc:
            messages.error(request, str(exc))
            if request.headers.get('HX-Request'):
                response = HttpResponse("")
                response['HX-Redirect'] = '/logistics/'
                return response
            return redirect('reports:logistics')

        messages.success(request, f"Berhasil mengalokasikan {allocated} siswa ke dalam {room_count} ruangan dan {sessions_count} sesi.")
        if request.headers.get('HX-Request'):
            response = HttpResponse("OK")
            response['HX-Redirect'] = '/logistics/'
            return response

        return redirect('reports:logistics')
    except Exception as e:
        messages.error(request, f"Gagal mengocok logistik: {str(e)}")
        return redirect('reports:logistics')


@require_POST
def logistics_place_action(request):
    """Tempatkan siswa yang belum dapat ruang tanpa mengocok ulang siswa lain."""
    if not is_school_admin(request.user):
        return HttpResponseForbidden("Hanya admin dan kurikulum yang bisa mengatur ruang.")

    placed = place_unassigned_students()
    if placed:
        detail = '; '.join(f"{p.student.full_name} ({p.student.nis}): {p.room_name} {p.session_name}" for p in placed)
        messages.success(request, f"{len(placed)} siswa ditempatkan, siswa lain tidak berubah. {detail}. Cetak kartu untuk siswa ini.")
    elif not active_logistics().exists():
        messages.error(request, "Belum ada pembagian ruang. Gunakan Generate & Kocok dulu.")
    else:
        messages.info(request, "Semua siswa aktif sudah punya ruang.")
    return redirect('reports:logistics')


class LogisticsExportView(View):
    """Export Excel data alokasi logistik ruangan siswa."""
    def get(self, request):
        if not is_school_admin(request.user):
            return HttpResponseForbidden("Unauthorized")

        filter_room = request.GET.get('room', 'all')
        filter_session = request.GET.get('session', 'all')

        logistics_qs = active_logistics().select_related('student', 'student__class_room').order_by('room_name', 'session_name', 'student__full_name')

        if filter_room != 'all' and filter_room:
            logistics_qs = logistics_qs.filter(room_name=filter_room)
        if filter_session != 'all' and filter_session:
            logistics_qs = logistics_qs.filter(session_name=filter_session)

        return generate_logistics_excel(logistics_qs)


# ==============================================================================
# 5. INSTITUTIONAL SETTINGS MANAGEMENT
# ==============================================================================

class SettingsView(View):
    """
    Pengaturan Lembaga, Identitas Sekolah, Pejabat TTD, dan Kop Surat.
    Sesuai 100% dengan Settings.jsx.
    """
    def get(self, request):
        if not is_school_admin(request.user):
            return redirect('accounts:login')

        settings = SchoolSetting.get_settings()
        context = {
            'active_menu': 'pengaturan',
            'page_title': 'Pengaturan Sistem',
            'page_subtitle': 'Konfigurasi Identitas Sekolah & Kop Surat Titimangsa',
            'settings': settings,
        }
        return render(request, 'reports/settings.html', context)

    def post(self, request):
        if not is_school_admin(request.user):
            return HttpResponseForbidden("Hanya admin dan kurikulum yang bisa mengubah pengaturan sekolah.")

        settings = SchoolSetting.get_settings()

        # Kop Surat
        settings.header_1 = request.POST.get('header_1', settings.header_1).strip()
        settings.header_2 = request.POST.get('header_2', settings.header_2).strip()
        settings.header_3 = request.POST.get('header_3', settings.header_3).strip()

        # Identitas Dasar
        settings.school_name = request.POST.get('school_name', settings.school_name).strip()
        settings.school_majors_list = request.POST.get('school_majors_list', settings.school_majors_list).strip()
        settings.school_address = request.POST.get('school_address', settings.school_address).strip()
        settings.school_phone = request.POST.get('school_phone', settings.school_phone).strip()
        settings.school_postal_code = request.POST.get('school_postal_code', settings.school_postal_code).strip()
        settings.school_website = request.POST.get('school_website', settings.school_website).strip()
        settings.school_email = request.POST.get('school_email', settings.school_email).strip()

        # Pejabat TTD
        settings.headmaster_name = request.POST.get('headmaster_name', settings.headmaster_name).strip()
        settings.headmaster_nip = request.POST.get('headmaster_nip', settings.headmaster_nip).strip()
        settings.curriculum_vicedir_name = request.POST.get('curriculum_vicedir_name', settings.curriculum_vicedir_name).strip()
        settings.curriculum_vicedir_nip = request.POST.get('curriculum_vicedir_nip', settings.curriculum_vicedir_nip).strip()
        settings.committee_chairman = request.POST.get('committee_chairman', settings.committee_chairman).strip()

        # Titimangsa & Pelaksanaan
        settings.exam_city = request.POST.get('exam_city', settings.exam_city).strip()
        settings.exam_date = request.POST.get('exam_date', settings.exam_date).strip()
        settings.academic_year = request.POST.get('academic_year', settings.academic_year).strip()
        settings.semester = request.POST.get('semester', settings.semester).strip()
        settings.exam_name = request.POST.get('exam_name', settings.exam_name).strip()
        try:
            kkm = float(request.POST.get('kkm', settings.kkm))
            if 0 <= kkm <= 100:
                settings.kkm = kkm
        except (TypeError, ValueError):
            messages.error(request, "KKM harus angka 0 sampai 100.")

        # Direct URL Fields
        for url_field in ['logo_left_url', 'logo_right_url', 'watermark_url', 'school_seal_url', 'headmaster_signature_url', 'curriculum_signature_url']:
            val = request.POST.get(url_field)
            if val is not None:
                setattr(settings, url_field, val.strip())

        # Handle File Uploads (Assets)
        for file_field in ['file_logo_left', 'file_logo_right', 'file_watermark', 'file_seal', 'file_sig_headmaster', 'file_sig_curriculum']:
            if file_field in request.FILES:
                uploaded_file = request.FILES[file_field]
                try:
                    extension = validated_image_extension(uploaded_file)
                except ValidationError as exc:
                    messages.error(request, f"{file_field}: {exc.messages[0]}")
                    continue
                # Nama file dibuat ulang dari isi gambar; nama asli dari pengguna tidak dipakai
                filename = f"settings/{file_field}_{uuid.uuid4().hex}.{extension}"
                saved_path = default_storage.save(filename, ContentFile(uploaded_file.read()))
                media_url = default_storage.url(saved_path)

                target_field_map = {
                    'file_logo_left': 'logo_left_url',
                    'file_logo_right': 'logo_right_url',
                    'file_watermark': 'watermark_url',
                    'file_seal': 'school_seal_url',
                    'file_sig_headmaster': 'headmaster_signature_url',
                    'file_sig_curriculum': 'curriculum_signature_url'
                }
                setattr(settings, target_field_map[file_field], media_url)

        settings.save()
        messages.success(request, "Semua pengaturan identitas sekolah & titimangsa berhasil disimpan!")

        if request.headers.get('HX-Request'):
            response = HttpResponse("OK")
            response['HX-Trigger'] = json.dumps({
                'showToast': {'type': 'success', 'message': 'Semua pengaturan berhasil disimpan!'}
            })
            return response

        return redirect('reports:settings')
