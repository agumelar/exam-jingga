"""Logistik ruang: hanya siswa aktif yang dihitung, dicetak, dan diekspor. Pembagian ruang milik siswa
yang sudah keluar tidak boleh ikut ke kartu ujian, daftar hadir, atau Excel, dan dibersihkan saat kocok."""
import io

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from openpyxl import load_workbook

from apps.master_data.models import ClassRoom, Student
from apps.reports.models import StudentLogistic
from apps.reports.utils import auto_distribute_logistics

User = get_user_model()


@pytest.fixture
def admin_client(client, db):
    client.force_login(User.objects.create_superuser(username='admin_logistik', email='l@x.id', password='x-Strong-1'))
    return client


@pytest.fixture
def placed(db):
    kelas = ClassRoom.objects.create(name='11 RPL-1', level=11)
    aktif = Student.objects.create(nis='2001', full_name='Siswa Masih Aktif', class_room=kelas)
    keluar = Student.objects.create(nis='2002', full_name='Siswa Sudah Keluar', class_room=kelas, status='keluar')
    Student.objects.create(nis='2003', full_name='Siswa Belum Dapat Ruang', class_room=kelas)
    StudentLogistic.objects.create(student=aktif, room_name='RUANG 01', session_name='SESI 1')
    StudentLogistic.objects.create(student=keluar, room_name='RUANG 01', session_name='SESI 1')
    return kelas


@pytest.mark.django_db
def test_counts_use_active_students_only(admin_client, placed):
    context = admin_client.get('/logistics/').context
    assert context['total_active_students'] == 2
    assert context['allocated_count'] == 1
    assert context['unassigned_count'] == 1


@pytest.mark.django_db
@pytest.mark.parametrize('url', ['/logistics/', '/exam-cards/', '/attendance-list/', '/attendance-list/?type=door'])
def test_pages_list_only_active_students(admin_client, placed, url):
    html = admin_client.get(url).content.decode()
    assert 'Siswa Masih Aktif' in html
    assert 'Siswa Sudah Keluar' not in html


@pytest.mark.django_db
def test_attendance_count_excludes_students_who_left(admin_client, placed):
    assert admin_client.get('/attendance-list/').context['students_count'] == 1


@pytest.mark.django_db
def test_excel_export_lists_only_active_students(admin_client, placed):
    response = admin_client.get('/reports/logistics/export/')
    ws = load_workbook(io.BytesIO(response.content)).active
    names = {str(cell.value) for row in ws.iter_rows() for cell in row if cell.value}
    assert '2001' in names, 'NIS siswa aktif'
    assert '2002' not in names, 'NIS siswa yang sudah keluar'


@pytest.mark.django_db
def test_shuffle_removes_rooms_of_students_who_left(placed):
    auto_distribute_logistics(levels=[11], room_count=1, capacity=10, sessions_count=1)
    assert not StudentLogistic.objects.filter(student__status='keluar').exists()
    assert StudentLogistic.objects.count() == 2


# --- Menempatkan siswa yang belum dapat ruang tanpa mengubah pembagian yang sudah ada ---

from apps.reports.utils import place_unassigned_students


def _seat(student, room, session):
    return StudentLogistic.objects.create(student=student, room_name=room, session_name=session, exam_period='ASAS')


@pytest.fixture
def allocated(db):
    a = ClassRoom.objects.create(name='10 RPL-2', level=10)
    b = ClassRoom.objects.create(name='11 TSM-1', level=11)
    seats = {}
    for i, (kelas, room, session) in enumerate([
        (a, 'RUANG 01', 'SESI 1'), (a, 'RUANG 01', 'SESI 1'), (b, 'RUANG 01', 'SESI 1'),
        (b, 'RUANG 02', 'SESI 1'), (b, 'RUANG 02', 'SESI 1'),
        (a, 'RUANG 01', 'SESI 2'), (b, 'RUANG 01', 'SESI 2'),
        (b, 'RUANG 02', 'SESI 2'), (b, 'RUANG 02', 'SESI 2'),
    ]):
        st = Student.objects.create(nis=f'30{i:02d}', full_name=f'Siswa Lama {i}', class_room=kelas)
        seats[st.id] = (room, session)
        _seat(st, room, session)
    return {'a': a, 'b': b, 'seats': seats}


def _current():
    return {l.student_id: (l.room_name, l.session_name) for l in StudentLogistic.objects.all()}


@pytest.mark.django_db
def test_new_student_goes_to_least_filled_room_and_others_stay(allocated):
    baru = Student.objects.create(nis='3999', full_name='Siswa Baru', class_room=allocated['b'])
    placed = place_unassigned_students()
    after = _current()
    assert [(p.student_id, p.room_name, p.session_name) for p in placed] == [(baru.id, 'RUANG 01', 'SESI 2')]
    assert after.pop(baru.id) == ('RUANG 01', 'SESI 2')
    assert after == allocated['seats']
    assert StudentLogistic.objects.get(student=baru).exam_period == 'ASAS'


@pytest.mark.django_db
def test_tie_prefers_session_with_more_classmates(allocated):
    # RUANG 01 SESI 2, RUANG 02 SESI 1, RUANG 02 SESI 2 masing-masing berisi 2; 10 RPL-2 ada 2 di SESI 1, 1 di SESI 2
    baru = Student.objects.create(nis='3998', full_name='Siswa Baru A', class_room=allocated['a'])
    place_unassigned_students()
    assert StudentLogistic.objects.get(student=baru).session_name == 'SESI 1'


@pytest.mark.django_db
def test_several_new_students_are_spread_one_by_one(allocated):
    for i in range(3):
        Student.objects.create(nis=f'397{i}', full_name=f'Baru {i}', class_room=allocated['b'])
    place_unassigned_students()
    counts = {}
    for l in StudentLogistic.objects.all():
        counts[(l.room_name, l.session_name)] = counts.get((l.room_name, l.session_name), 0) + 1
    assert sorted(counts.values()) == [3, 3, 3, 3]


@pytest.mark.django_db
def test_students_who_left_are_not_placed_and_do_not_count(allocated):
    Student.objects.create(nis='3997', full_name='Sudah Keluar', class_room=allocated['a'], status='keluar')
    assert place_unassigned_students() == []
    assert StudentLogistic.objects.count() == 9


@pytest.mark.django_db
def test_no_existing_allocation_places_nobody(db):
    kelas = ClassRoom.objects.create(name='10 RPL-1', level=10)
    Student.objects.create(nis='3996', full_name='Tanpa Ruang', class_room=kelas)
    assert place_unassigned_students() == []
    assert not StudentLogistic.objects.exists()


@pytest.mark.django_db
def test_place_button_shows_only_when_someone_is_unassigned(admin_client, allocated):
    assert 'Tempatkan siswa yang belum dapat ruang' not in admin_client.get('/logistics/').content.decode()
    Student.objects.create(nis='3995', full_name='Siswa Susulan', class_room=allocated['a'])
    assert 'Tempatkan siswa yang belum dapat ruang' in admin_client.get('/logistics/').content.decode()


@pytest.mark.django_db
def test_place_action_reports_where_each_student_went(admin_client, allocated):
    Student.objects.create(nis='3994', full_name='Siswa Susulan', class_room=allocated['b'])
    response = admin_client.post(reverse('reports:logistics_place'), follow=True)
    html = response.content.decode()
    assert 'siswa ditempatkan, siswa lain tidak berubah' in html
    assert 'Siswa Susulan (3994): RUANG 01 SESI 2' in html
    assert StudentLogistic.objects.count() == 10


@pytest.mark.django_db
def test_place_action_is_admin_only(client, allocated):
    guru = User.objects.create_user(username='guru_logistik', password='x-Strong-1', role='guru')
    client.force_login(guru)
    Student.objects.create(nis='3993', full_name='Siswa Susulan', class_room=allocated['b'])
    assert client.post(reverse('reports:logistics_place')).status_code == 403
    assert StudentLogistic.objects.count() == 9


@pytest.mark.django_db
def test_full_shuffle_warns_that_printed_cards_become_invalid(admin_client, allocated):
    assert 'kartu yang sudah dicetak tidak berlaku lagi' in admin_client.get('/logistics/').content.decode()


@pytest.mark.django_db
def test_shuffle_capacity_error_is_shown_on_logistics_page(admin_client, allocated):
    response = admin_client.post(reverse('reports:logistics_generate'),
                                 {'levels': ['10', '11'], 'room_count': 1, 'capacity': 1, 'sessions_count': 1}, follow=True)
    assert 'kurang dari' in response.content.decode()
    assert StudentLogistic.objects.count() == 9
