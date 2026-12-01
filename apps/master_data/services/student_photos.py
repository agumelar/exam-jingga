"""
Sinkronisasi dan penyimpanan privat pas foto siswa dari Student Data Hub (data.smkn1rongga.sch.id/v1).

Foto siswa adalah data pribadi anak:
- Disimpan di direktori privat (settings.PRIVATE_STUDENT_PHOTOS_DIR), di luar MEDIA_ROOT & web root.
- Diunduh hanya bila ETag berubah; dihapus bila Master Data mengirim photo: null atau 404.
- Paralel dibatasi maksimal 4 request; mendukung retry backoff untuk 5xx/timeout dan refresh token 401.
- Token dan isi gambar tidak pernah dicatat ke log.
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
import logging
import os
from pathlib import Path
import threading
import time
import uuid

from django.conf import settings
from django.utils.dateparse import parse_datetime
import requests

from apps.master_data.models import Student

logger = logging.getLogger(__name__)

USER_AGENT = 'ExamJingga-DATH-Sync/2026.1'
ALLOWED_IMAGE_TYPES = {
    'image/jpeg': 'jpg',
    'image/jpg': 'jpg',
    'image/png': 'png',
    'image/webp': 'webp',
}
MAX_PARALLEL_DOWNLOADS = 4


def get_private_photos_dir() -> Path:
    """Mengembalikan direktori penyimpanan privat foto siswa (mode 0700)."""
    base = Path(getattr(settings, 'PRIVATE_STUDENT_PHOTOS_DIR', Path(settings.BASE_DIR) / 'private_storage' / 'student_photos'))
    if not base.exists():
        base.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
    return base


def _is_safe_filename(name: str) -> bool:
    if not name:
        return False
    return '/' not in name and '\\' not in name and '..' not in name and name == os.path.basename(name)


def resolve_photo_file(photo_path: str):
    """Mengembalikan Path absolut berkas foto privat bila aman dan eksis, atau None."""
    if not _is_safe_filename(photo_path or ''):
        return None
    photos_dir = get_private_photos_dir().resolve()
    candidate = (photos_dir / photo_path).resolve()
    if candidate.parent != photos_dir:
        return None
    return candidate if candidate.is_file() else None


def delete_photo_file(photo_path: str) -> bool:
    """Menghapus berkas foto lokal secara aman bila ada."""
    target = resolve_photo_file(photo_path)
    if target is None:
        return False
    try:
        target.unlink()
        return True
    except OSError:
        logger.warning("Gagal menghapus berkas foto privat lokal: %s", photo_path)
        return False


def save_photo_bytes(filename: str, content: bytes) -> str:
    """Menyimpan bytes gambar secara atomik (.tmp -> replace) ke direktori privat (mode 0600)."""
    if not _is_safe_filename(filename):
        raise ValueError("Nama berkas foto tidak valid.")
    photos_dir = get_private_photos_dir()
    target = photos_dir / filename
    tmp_name = f".{filename}.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp_path = photos_dir / tmp_name
    try:
        with tmp_path.open('wb') as f:
            f.write(content)
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return filename


def normalize_etag(value) -> str:
    if value is None:
        return ''
    return str(value).strip()


def _is_valid_uuid(value) -> bool:
    if not value:
        return False
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def _pick_content_type_and_ext(raw_header: str):
    mime = (raw_header or '').split(';')[0].strip().lower()
    if mime in ALLOWED_IMAGE_TYPES:
        canonical_mime = 'image/jpeg' if mime == 'image/jpg' else mime
        return canonical_mime, ALLOWED_IMAGE_TYPES[mime]
    return 'image/jpeg', 'jpg'


class _TokenBox:
    """Pemegang Bearer token thread-safe dengan single-flight refresh saat 401."""

    def __init__(self, token_provider, initial_token=None):
        self._provider = token_provider
        self._token = initial_token
        self._lock = threading.Lock()

    def get(self):
        with self._lock:
            if not self._token:
                self._token = self._provider()
            return self._token

    def refresh_if_same(self, failed_token):
        with self._lock:
            if self._token == failed_token or not self._token:
                self._token = self._provider()
            return self._token


def _download_single_photo(
    task,
    *,
    base_url: str,
    token_box: _TokenBox,
    max_retries: int,
    backoff_base: float,
    sleep_fn,
    timeout: int,
):
    remote_id = task['remote_student_id']
    nis = task['nis']
    if _is_valid_uuid(remote_id):
        url = f"{base_url}/v1/students/{remote_id}/photo"
        file_stem = str(remote_id)
    else:
        url = f"{base_url}/v1/students/by-nis/{nis}/photo"
        file_stem = str(task['student_pk'])

    existing_etag = task['existing_etag']
    existing_path = task['existing_path']
    send_if_none_match = bool(existing_etag and resolve_photo_file(existing_path) is not None)

    refreshed_401 = False
    for attempt in range(max_retries + 1):
        try:
            token = token_box.get()
        except Exception:
            return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': 'token_error'}

        headers = {
            'Authorization': f"Bearer {token}",
            'User-Agent': USER_AGENT,
            'Accept': 'image/jpeg, image/png, image/*',
        }
        if send_if_none_match:
            headers['If-None-Match'] = existing_etag

        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
        except requests.RequestException:
            if attempt < max_retries:
                sleep_fn(backoff_base * (2 ** attempt))
                continue
            return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': 'network_error'}

        status = resp.status_code

        if status == 401:
            if not refreshed_401:
                refreshed_401 = True
                try:
                    token_box.refresh_if_same(token)
                except Exception:
                    return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': 'token_refresh_failed'}
                # Langsung ulangi dengan token baru tanpa menghabiskan kuota retry 5xx
                retry_headers = {**headers, 'Authorization': f"Bearer {token_box.get()}"}
                try:
                    resp = requests.get(url, headers=retry_headers, timeout=timeout)
                    status = resp.status_code
                except requests.RequestException:
                    if attempt < max_retries:
                        sleep_fn(backoff_base * (2 ** attempt))
                        continue
                    return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': 'network_error'}
            if status == 401:
                return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': 'unauthorized'}

        if status == 200:
            body = resp.content or b''
            if not body:
                return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': 'empty_body'}
            content_type, ext = _pick_content_type_and_ext(resp.headers.get('Content-Type', ''))
            filename = f"{file_stem}.{ext}"
            try:
                save_photo_bytes(filename, body)
                if existing_path and existing_path != filename:
                    delete_photo_file(existing_path)
            except Exception:
                return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': 'disk_write_error'}

            final_etag = normalize_etag(resp.headers.get('ETag')) or task['remote_etag']
            return {
                'action': 'downloaded',
                'student_pk': task['student_pk'],
                'photo_path': filename,
                'photo_etag': final_etag,
                'photo_updated_at': task['remote_updated_at'],
                'photo_content_type': content_type,
            }

        if status == 304:
            final_etag = normalize_etag(resp.headers.get('ETag')) or task['remote_etag'] or existing_etag
            return {
                'action': 'not_modified',
                'student_pk': task['student_pk'],
                'photo_etag': final_etag,
                'photo_updated_at': task['remote_updated_at'],
            }

        if status == 404:
            had_local = bool(existing_path or existing_etag)
            if existing_path:
                delete_photo_file(existing_path)
            return {
                'action': 'deleted' if had_local else 'skipped',
                'student_pk': task['student_pk'],
                'clear_db': had_local,
            }

        if 500 <= status < 600:
            if attempt < max_retries:
                sleep_fn(backoff_base * (2 ** attempt))
                continue
            return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': f'http_{status}'}

        # 400 / 403 / 4xx lainnya tidak di-retry
        return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': f'http_{status}'}

    return {'action': 'failed', 'student_pk': task['student_pk'], 'reason': 'exhausted'}


def sync_student_photos(
    raw_students,
    *,
    base_url: str,
    token_provider,
    initial_token=None,
    max_workers: int = MAX_PARALLEL_DOWNLOADS,
    max_retries: int = 2,
    backoff_base: float = 0.5,
    sleep_fn=time.sleep,
    timeout: int = 15,
    on_progress=None,
):
    """
    Sinkronisasi pas foto siswa berdasarkan field `photo` dari payload GET /v1/students.

    - Item tanpa key `'photo'` dilewati (kompatibilitas fixture/API lama).
    - Item dengan `'photo': None` akan menghapus foto lokal bila sebelumnya ada.
    - Item dengan `photo.etag` sama dan berkas lokal ada akan dilewati tanpa request HTTP.
    - Item dengan `photo.etag` baru/berbeda diunduh paralel maksimal 4 worker.
    """
    stats = {'downloaded': 0, 'skipped': 0, 'deleted': 0, 'failed': 0}
    if not raw_students:
        return stats

    raw_by_nis = {}
    for item in raw_students:
        if not isinstance(item, dict) or 'photo' not in item:
            continue
        nis = str(item.get('nis') or item.get('nisn') or '').strip()
        if nis:
            raw_by_nis[nis] = item

    if not raw_by_nis:
        return stats

    students_by_nis = {
        s.nis: s
        for s in Student.objects.filter(nis__in=raw_by_nis.keys()).only(
            'id', 'nis', 'photo_etag', 'photo_updated_at', 'photo_path', 'photo_content_type'
        )
    }

    download_tasks = []
    clear_pks = []

    for nis, raw in raw_by_nis.items():
        student = students_by_nis.get(nis)
        if student is None:
            continue

        photo_meta = raw.get('photo')
        if photo_meta is None:
            had_local = bool(student.photo_path or student.photo_etag or student.photo_updated_at)
            if student.photo_path:
                delete_photo_file(student.photo_path)
            if had_local:
                clear_pks.append(student.pk)
                stats['deleted'] += 1
            else:
                stats['skipped'] += 1
            continue

        if not isinstance(photo_meta, dict):
            stats['skipped'] += 1
            continue

        remote_etag = normalize_etag(photo_meta.get('etag'))
        remote_updated_at = parse_datetime(str(photo_meta.get('updatedAt') or '')) if photo_meta.get('updatedAt') else None
        local_etag = normalize_etag(student.photo_etag)
        local_exists = resolve_photo_file(student.photo_path) is not None

        if remote_etag and remote_etag == local_etag and local_exists:
            stats['skipped'] += 1
            continue

        download_tasks.append({
            'student_pk': student.pk,
            'remote_student_id': str(raw.get('id') or '').strip(),
            'nis': nis,
            'remote_etag': remote_etag,
            'remote_updated_at': remote_updated_at,
            'existing_etag': local_etag,
            'existing_path': student.photo_path or '',
        })

    if clear_pks:
        Student.objects.filter(pk__in=clear_pks).update(
            photo_path='',
            photo_etag='',
            photo_updated_at=None,
            photo_content_type='',
        )

    if download_tasks:
        if on_progress:
            on_progress(f"Menyinkronkan {len(download_tasks)} foto siswa yang berubah...")
        get_private_photos_dir()
        workers = max(1, min(MAX_PARALLEL_DOWNLOADS, int(max_workers or MAX_PARALLEL_DOWNLOADS), len(download_tasks)))
        token_box = _TokenBox(token_provider=token_provider, initial_token=initial_token)
        clean_base_url = base_url.rstrip('/')
        if clean_base_url.endswith('/v1'):
            clean_base_url = clean_base_url[:-3]

        results = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(
                    _download_single_photo,
                    task,
                    base_url=clean_base_url,
                    token_box=token_box,
                    max_retries=max_retries,
                    backoff_base=backoff_base,
                    sleep_fn=sleep_fn,
                    timeout=timeout,
                )
                for task in download_tasks
            ]
            for fut in as_completed(futures):
                results.append(fut.result())

        # Terapkan semua pembaruan DB di main thread agar aman untuk SQLite maupun PostgreSQL
        clear_404_pks = []
        for res in results:
            action = res['action']
            if action == 'downloaded':
                Student.objects.filter(pk=res['student_pk']).update(
                    photo_path=res['photo_path'],
                    photo_etag=res['photo_etag'],
                    photo_updated_at=res['photo_updated_at'],
                    photo_content_type=res['photo_content_type'],
                )
                stats['downloaded'] += 1
            elif action == 'not_modified':
                Student.objects.filter(pk=res['student_pk']).update(
                    photo_etag=res['photo_etag'],
                    photo_updated_at=res['photo_updated_at'],
                )
                stats['skipped'] += 1
            elif action == 'deleted':
                if res.get('clear_db'):
                    clear_404_pks.append(res['student_pk'])
                stats['deleted'] += 1
            elif action == 'skipped':
                stats['skipped'] += 1
            else:
                stats['failed'] += 1

        if clear_404_pks:
            Student.objects.filter(pk__in=clear_404_pks).update(
                photo_path='',
                photo_etag='',
                photo_updated_at=None,
                photo_content_type='',
            )

    logger.info(
        "Sinkron foto siswa selesai: diunduh=%d, dilewati=%d, dihapus=%d, gagal=%d",
        stats['downloaded'],
        stats['skipped'],
        stats['deleted'],
        stats['failed'],
    )
    return stats
