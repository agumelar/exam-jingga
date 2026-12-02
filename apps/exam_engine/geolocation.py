"""
Validasi geolokasi sekolah untuk gerbang masuk ujian siswa.

Mendukung tiga mode global di SchoolSetting:
- 'off': bebas lokasi
- 'official': wajib berada di lokasi sekolah hanya untuk ujian resmi (PTS, PAS, PAT, SAJ)
- 'all': wajib untuk semua ujian termasuk Ulangan Harian (UH)

Siswa yang terhubung melalui IP/subnet LAN-WiFi sekolah yang terdaftar (school_allowed_ips)
otomatis lolos tanpa memerlukan sensor GPS (penting untuk PC Lab Komputer).
"""
import ipaddress
import math
import re

OFFICIAL_EXAM_TYPES = {'PTS', 'PAS', 'PAT', 'SAJ'}
EARTH_RADIUS_METERS = 6371000.0


def is_geolocation_required(exam, school_settings) -> bool:
    """Menentukan apakah paket ujian ini mewajibkan verifikasi lokasi sekolah."""
    if not exam or not school_settings:
        return False
    mode = (getattr(school_settings, 'geo_mode', 'off') or 'off').strip().lower()
    if mode == 'all':
        return True
    if mode == 'official':
        return (getattr(exam, 'exam_type', '') or '').upper() in OFFICIAL_EXAM_TYPES
    return False


def get_client_ip(request) -> str:
    """Mengambil IP klien dari X-Forwarded-For (urutan pertama) atau REMOTE_ADDR."""
    if request is None:
        return ''
    xff = (request.META.get('HTTP_X_FORWARDED_FOR') or '').strip()
    if xff:
        first = xff.split(',')[0].strip()
        if first:
            return first
    return (request.META.get('REMOTE_ADDR') or '').strip()


def is_ip_in_allowed_list(ip_str: str, allowed_ips_text: str) -> bool:
    """Mengecek apakah IP klien cocok dengan daftar IP/CIDR jaringan sekolah."""
    if not ip_str or not allowed_ips_text:
        return False
    try:
        client_ip = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False

    tokens = [t.strip() for t in re.split(r'[\s,;]+', allowed_ips_text.strip()) if t.strip()]
    for token in tokens:
        try:
            network = ipaddress.ip_network(token, strict=False)
        except ValueError:
            continue
        if client_ip.version == network.version and client_ip in network:
            return True
    return False


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Menghitung jarak permukaan bumi (meter) antara dua titik koordinat WGS84."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return EARTH_RADIUS_METERS * c


def _parse_finite_float(raw_value):
    if raw_value is None:
        return None
    text = str(raw_value).strip().replace(',', '.')
    if not text:
        return None
    try:
        val = float(text)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) else None


def verify_student_location(request, exam, school_settings) -> dict:
    """
    Memverifikasi lokasi siswa terhadap pengaturan geolokasi sekolah.

    Mengembalikan dict:
    {'allowed': bool, 'method': str, 'distance_m': float|None,
     'lat': float|None, 'lng': float|None, 'accuracy_m': float|None, 'error': str}
    """
    base_result = {
        'allowed': True,
        'method': '',
        'distance_m': None,
        'lat': None,
        'lng': None,
        'accuracy_m': None,
        'error': '',
    }
    if not is_geolocation_required(exam, school_settings):
        return base_result

    client_ip = get_client_ip(request)
    if is_ip_in_allowed_list(client_ip, getattr(school_settings, 'school_allowed_ips', '')):
        return {**base_result, 'allowed': True, 'method': 'ip'}

    school_lat = getattr(school_settings, 'school_latitude', None)
    school_lng = getattr(school_settings, 'school_longitude', None)
    if school_lat is None or school_lng is None:
        return {
            **base_result,
            'allowed': False,
            'error': 'Pembatasan lokasi aktif, tetapi koordinat sekolah belum diatur oleh admin/kurikulum.',
        }

    lat = _parse_finite_float(request.POST.get('geo_lat'))
    lng = _parse_finite_float(request.POST.get('geo_lng'))
    acc = _parse_finite_float(request.POST.get('geo_accuracy'))

    if lat is None or lng is None or not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
        return {
            **base_result,
            'allowed': False,
            'error': 'Lokasi GPS wajib diaktifkan untuk mengikuti ujian ini. Izinkan akses lokasi di browser Anda lalu coba lagi.',
        }

    max_acc = int(getattr(school_settings, 'geo_max_accuracy_meters', None) or 250)
    if acc is not None and (acc < 0 or acc > max_acc):
        return {
            **base_result,
            'allowed': False,
            'lat': lat,
            'lng': lng,
            'accuracy_m': round(acc, 1),
            'error': (
                f"Akurasi GPS terlalu rendah (±{round(acc)} m, maksimal {max_acc} m). "
                "Aktifkan Akurasi Tinggi GPS atau mendekat ke jendela/area terbuka lalu coba lagi."
            ),
        }

    radius = int(getattr(school_settings, 'school_radius_meters', None) or 150)
    distance = haversine_meters(lat, lng, school_lat, school_lng)
    if distance > radius:
        school_name = getattr(school_settings, 'school_name', '') or 'sekolah'
        return {
            **base_result,
            'allowed': False,
            'lat': lat,
            'lng': lng,
            'distance_m': round(distance, 1),
            'accuracy_m': round(acc, 1) if acc is not None else None,
            'error': (
                f"Lokasi Anda sekitar {round(distance)} m dari {school_name} (maksimal {radius} m). "
                "Pastikan Anda berada di lingkungan sekolah dan GPS aktif."
            ),
        }

    return {
        'allowed': True,
        'method': 'gps',
        'distance_m': round(distance, 1),
        'lat': lat,
        'lng': lng,
        'accuracy_m': round(acc, 1) if acc is not None else None,
        'error': '',
    }
