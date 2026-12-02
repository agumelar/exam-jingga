import json
import os
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.files import File
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone


def _find_project_root() -> Path:
    candidates = [Path.cwd()]
    for p in sys.path:
        if p:
            candidates.append(Path(p))
    file_parents = list(Path(__file__).resolve().parents)
    if len(file_parents) >= 5:
        candidates.append(file_parents[4])
    candidates.append(Path('/opt/exam-jingga'))
    for cand in candidates:
        if (cand / 'manage.py').is_file():
            return cand.resolve()
    return Path.cwd().resolve()


def _bootstrap_django():
    base_dir = _find_project_root()
    if str(base_dir) not in sys.path:
        sys.path.insert(0, str(base_dir))

    env_path = base_dir / '.env'
    if env_path.is_file():
        try:
            from dotenv import load_dotenv
            load_dotenv(env_path, override=False)
        except ImportError:
            pass

    os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings.production')

    import django
    django.setup()


if __name__ == '__main__':
    _bootstrap_django()

from apps.exam_engine.models import StudentAnswer  # noqa: E402
from apps.master_data.models import Subject, Teacher  # noqa: E402
from apps.questions.models import Question  # noqa: E402
from apps.schedules.models import ExamQuestion  # noqa: E402


VALID_ANSWERS = {'A', 'B', 'C', 'D', 'E'}
VALID_LEVELS = {10, 11, 12}
VALID_CP_CODES = {code for code, _ in Question.CP_CHOICES}


class Command(BaseCommand):
    help = "Impor butir soal pilihan ganda JSON ke Bank Soal secara atomik & idempoten, dengan manifest rollback."

    def add_arguments(self, parser):
        parser.add_argument(
            'path_json',
            nargs='?',
            default=None,
            help='Path ke berkas JSON paket soal.',
        )
        parser.add_argument(
            '--images-dir',
            default='',
            help='Direktori berkas gambar soal. Bawaan: <folder_json>/images.',
        )
        parser.add_argument(
            '--teacher',
            default='',
            help='Identifier guru pembuat soal (NIP, username, email, atau nama lengkap persis).',
        )
        parser.add_argument(
            '--subject',
            default='',
            help='Override nama Subject di database (bawaan: pakai subject_name di JSON).',
        )
        parser.add_argument(
            '--cp-code',
            default='',
            help='Capaian Pembelajaran opsional (misal: "CP 1"). Bawaan: kosong.',
        )
        parser.add_argument(
            '--cp-name',
            default='',
            help='Keterangan topik/materi CP opsional (misal: "Basis Data"). Bawaan: kosong.',
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            default=False,
            help='Simulasi tanpa menulis ke database/media (perilaku bawaan bila --apply tidak diberikan).',
        )
        parser.add_argument(
            '--apply',
            action='store_true',
            default=False,
            help='Eksekusi penulisan soal dan gambar ke database/media serta tulis manifest rollback.',
        )
        parser.add_argument(
            '--manifest-dir',
            default='',
            help='Direktori tujuan penulisan manifest JSON rollback. Bawaan: direktori kerja saat ini.',
        )
        parser.add_argument(
            '--rollback',
            default='',
            help='Path ke berkas manifest JSON untuk menghapus soal & gambar hasil impor.',
        )

    def handle(self, *args, **options):
        rollback_path = (options.get('rollback') or '').strip()
        if options.get('dry_run') and options.get('apply'):
            raise CommandError("Jangan gunakan --dry-run dan --apply secara bersamaan.")

        if rollback_path:
            if options.get('path_json'):
                raise CommandError("Jangan sertakan path_json saat menjalankan --rollback.")
            return self._handle_rollback(rollback_path)

        path_json = options.get('path_json')
        if not path_json:
            raise CommandError("Argumen path_json wajib diisi (kecuali memakai --rollback).")

        teacher_identifier = (options.get('teacher') or '').strip()
        if not teacher_identifier:
            raise CommandError("Argumen --teacher wajib diisi (NIP, username, email, atau nama lengkap guru).")

        cp_code = (options.get('cp_code') or '').strip()
        if cp_code and cp_code not in VALID_CP_CODES:
            raise CommandError(f"--cp-code tidak valid: {cp_code!r}. Pilihan: {sorted(VALID_CP_CODES)}")

        cp_name = (options.get('cp_name') or '').strip()
        if len(cp_name) > 255:
            raise CommandError("--cp-name maksimal 255 karakter.")

        json_file = Path(path_json).resolve()
        if not json_file.is_file():
            raise CommandError(f"Berkas JSON tidak ditemukan: {json_file}")

        images_dir_raw = (options.get('images_dir') or '').strip()
        images_dir = Path(images_dir_raw).resolve() if images_dir_raw else (json_file.parent / 'images')

        payload = self._load_json_payload(json_file)
        meta = payload.get('meta') or {}
        raw_questions = payload.get('questions')
        if not isinstance(raw_questions, list) or not raw_questions:
            raise CommandError(f"Field 'questions' pada {json_file} kosong atau bukan list.")

        teacher = self._resolve_teacher(teacher_identifier)
        subject_override = (options.get('subject') or '').strip()

        validated_items, resolved_subjects = self._validate_questions(
            raw_questions=raw_questions,
            images_dir=images_dir,
            subject_override=subject_override,
        )

        # Identifikasi soal duplikat (idempoten: subject + level + question_text)
        existing_texts_cache = {}
        to_create = []
        skipped_items = []
        seen_in_batch = set()

        for item in validated_items:
            subj = item['subject']
            lvl = item['level']
            cache_key = (subj.id, lvl)
            if cache_key not in existing_texts_cache:
                existing_texts_cache[cache_key] = set(
                    Question.objects.filter(subject=subj, level=lvl).values_list('question_text', flat=True)
                )
            q_text = item['question_text']
            batch_key = (subj.id, lvl, q_text)
            if q_text in existing_texts_cache[cache_key] or batch_key in seen_in_batch:
                skipped_items.append(item)
            else:
                seen_in_batch.add(batch_key)
                to_create.append(item)

        key_counts = Counter(item['correct_answer'] for item in validated_items)
        unique_images_all = sorted({item['image_name'] for item in validated_items if item['image_name']})
        unique_images_new = sorted({item['image_name'] for item in to_create if item['image_name']})
        levels_present = sorted({item['level'] for item in validated_items})
        paket_name = str(meta.get('paket') or json_file.stem).strip()

        self._print_summary(
            paket_name=paket_name,
            subjects=resolved_subjects,
            teacher=teacher,
            levels=levels_present,
            cp_code=cp_code,
            cp_name=cp_name,
            total_count=len(validated_items),
            new_count=len(to_create),
            skipped_count=len(skipped_items),
            unique_images=unique_images_all,
            key_counts=key_counts,
            apply_mode=bool(options.get('apply')),
        )

        if not options.get('apply'):
            self.stdout.write(self.style.WARNING("Mode DRY-RUN aktif: tidak ada perubahan ke database maupun berkas media."))
            return

        manifest_dir_raw = (options.get('manifest_dir') or '').strip()
        manifest_dir = Path(manifest_dir_raw).resolve() if manifest_dir_raw else Path.cwd()
        manifest_dir.mkdir(parents=True, exist_ok=True)

        manifest_path = self._apply_import(
            paket_name=paket_name,
            json_file=json_file,
            images_dir=images_dir,
            teacher=teacher,
            cp_code=cp_code,
            cp_name=cp_name,
            to_create=to_create,
            skipped_count=len(skipped_items),
            unique_images_new=unique_images_new,
            manifest_dir=manifest_dir,
        )
        self.stdout.write(self.style.SUCCESS(f"Impor selesai. Manifest rollback: {manifest_path}"))

    def _load_json_payload(self, json_file: Path) -> dict:
        try:
            with json_file.open('r', encoding='utf-8') as f:
                data = json.load(f)
        except Exception as exc:
            raise CommandError(f"Gagal membaca JSON {json_file}: {exc}") from exc
        if not isinstance(data, dict):
            raise CommandError(f"Format root JSON harus objek dict pada {json_file}.")
        return data

    def _resolve_teacher(self, identifier: str) -> Teacher:
        matches = list(
            Teacher.objects.select_related('user')
            .filter(
                Q(user__username__iexact=identifier)
                | Q(nip=identifier)
                | Q(email__iexact=identifier)
            )
            .distinct()
        )
        if not matches:
            matches = list(
                Teacher.objects.select_related('user').filter(full_name__iexact=identifier)
            )
        if not matches:
            raise CommandError(f"Guru dengan identifier {identifier!r} tidak ditemukan di database.")
        if len(matches) > 1:
            names = ', '.join(f"{t.full_name} (id={t.id})" for t in matches)
            raise CommandError(f"Ditemukan lebih dari satu guru untuk {identifier!r}: {names}")
        return matches[0]

    def _resolve_subject(self, name: str) -> Subject:
        matches = list(Subject.objects.filter(name__iexact=name))
        if not matches:
            raise CommandError(
                f"Subject {name!r} tidak ditemukan di database. "
                "Tidak membuat mapel baru secara otomatis; periksa nama mapel atau gunakan --subject."
            )
        if len(matches) > 1:
            names = ', '.join(f"{s.name} (id={s.id})" for s in matches)
            raise CommandError(f"Ditemukan lebih dari satu Subject untuk {name!r}: {names}")
        return matches[0]

    def _validate_questions(self, raw_questions, images_dir: Path, subject_override: str):
        subject_cache = {}
        if subject_override:
            override_subj = self._resolve_subject(subject_override)
            subject_cache[subject_override.lower()] = override_subj

        validated = []
        for idx, raw in enumerate(raw_questions, start=1):
            if not isinstance(raw, dict):
                raise CommandError(f"Soal indeks #{idx} bukan objek JSON.")

            nomor = raw.get('nomor', idx)
            subj_name = subject_override or str(raw.get('subject_name') or '').strip()
            if not subj_name:
                raise CommandError(f"Soal #{nomor}: field 'subject_name' kosong dan --subject tidak diberikan.")

            cache_key = subj_name.lower()
            if cache_key not in subject_cache:
                subject_cache[cache_key] = self._resolve_subject(subj_name)
            subject = subject_cache[cache_key]

            level = raw.get('level')
            if level not in VALID_LEVELS:
                raise CommandError(f"Soal #{nomor}: level {level!r} tidak valid (harus 10, 11, atau 12).")

            q_text = raw.get('question_text')
            if not isinstance(q_text, str) or not q_text.strip():
                raise CommandError(f"Soal #{nomor}: 'question_text' wajib diisi.")

            options_data = {}
            for opt_key in ('a', 'b', 'c', 'd', 'e'):
                field = f'option_{opt_key}'
                val = raw.get(field)
                if not isinstance(val, str) or not val.strip():
                    raise CommandError(f"Soal #{nomor}: '{field}' tidak boleh kosong (standar SMK 5 opsi).")
                options_data[field] = val

            ans = raw.get('correct_answer')
            if not isinstance(ans, str) or ans not in VALID_ANSWERS:
                raise CommandError(f"Soal #{nomor}: 'correct_answer' {ans!r} tidak valid (harus salah satu A-E).")

            raw_img = raw.get('question_image')
            image_name = None
            if raw_img is not None and str(raw_img).strip() != '':
                image_name = os.path.basename(str(raw_img).strip())
                if not images_dir.is_dir():
                    raise CommandError(f"Direktori gambar tidak ditemukan: {images_dir}")
                img_path = images_dir / image_name
                if not img_path.is_file():
                    raise CommandError(f"Soal #{nomor}: berkas gambar tidak ditemukan di {img_path}")

            validated.append({
                'nomor': nomor,
                'subject': subject,
                'level': level,
                'question_text': q_text,
                'image_name': image_name,
                **options_data,
                'correct_answer': ans,
            })

        return validated, list({s.id: s for s in subject_cache.values()}.values())

    def _print_summary(
        self,
        *,
        paket_name,
        subjects,
        teacher,
        levels,
        cp_code,
        cp_name,
        total_count,
        new_count,
        skipped_count,
        unique_images,
        key_counts,
        apply_mode,
    ):
        subj_str = ', '.join(f"{s.name} ({s.id})" for s in subjects)
        user_label = teacher.user.username if teacher.user else '-'
        dist_str = ', '.join(f"{k}={key_counts.get(k, 0)}" for k in ('A', 'B', 'C', 'D', 'E'))
        mode_str = 'APPLY' if apply_mode else 'DRY-RUN'
        self.stdout.write(f"=== [{mode_str}] Paket: {paket_name} ===")
        self.stdout.write(f"Mapel          : {subj_str}")
        self.stdout.write(f"Guru (Pembuat) : {teacher.full_name} (id={teacher.id}, nip={teacher.nip or '-'}, user={user_label})")
        self.stdout.write(f"Tingkat/Level  : {levels}")
        self.stdout.write(f"CP Code / Name : {cp_code or '-'} / {cp_name or '-'}")
        self.stdout.write(f"Total Soal JSON: {total_count} (baru={new_count}, duplikat/dilewati={skipped_count})")
        self.stdout.write(f"Gambar Unik    : {len(unique_images)} berkas")
        self.stdout.write(f"Sebaran Kunci  : {dist_str}")

    def _apply_import(
        self,
        *,
        paket_name,
        json_file: Path,
        images_dir: Path,
        teacher: Teacher,
        cp_code: str,
        cp_name: str,
        to_create,
        skipped_count: int,
        unique_images_new,
        manifest_dir: Path,
    ) -> Path:
        storage = Question._meta.get_field('question_image').storage
        newly_written_images = []
        image_rel_paths = []

        for fname in unique_images_new:
            rel_path = f"questions/{fname}"
            image_rel_paths.append(rel_path)
            if not storage.exists(rel_path):
                src_path = images_dir / fname
                with src_path.open('rb') as f:
                    saved_name = storage.save(rel_path, File(f, name=fname))
                newly_written_images.append(saved_name)

        saved_questions = []
        try:
            with transaction.atomic():
                for item in to_create:
                    q = Question(
                        subject=item['subject'],
                        created_by=teacher,
                        level=item['level'],
                        cp_code=cp_code,
                        cp_name=cp_name,
                        question_text=item['question_text'],
                        option_a=item['option_a'],
                        option_b=item['option_b'],
                        option_c=item['option_c'],
                        option_d=item['option_d'],
                        option_e=item['option_e'],
                        correct_answer=item['correct_answer'],
                        lock_option_order=False,
                    )
                    if item['image_name']:
                        q.question_image.name = f"questions/{item['image_name']}"
                    q.full_clean(exclude=['question_image'])
                    q.save()
                    saved_questions.append(q)

                if saved_questions:
                    # Soal pertama di JSON dibuat paling baru agar ordering -created_at di Bank Soal cocok.
                    newest = timezone.now()
                    for index, q in enumerate(saved_questions):
                        q.created_at = newest - timedelta(milliseconds=index)
                    Question.objects.bulk_update(saved_questions, ['created_at'])
        except ValidationError as exc:
            self._cleanup_written_images(storage, newly_written_images)
            raise CommandError(f"Validasi model gagal saat impor: {exc}") from exc
        except Exception:
            self._cleanup_written_images(storage, newly_written_images)
            raise

        now_local = timezone.localtime(timezone.now())
        safe_pkg = ''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in paket_name)
        manifest_name = f"import_manifest_{safe_pkg}_{now_local.strftime('%Y%m%d_%H%M%S')}.json"
        manifest_path = manifest_dir / manifest_name

        subjects_summary = sorted({s.name for s in (q.subject for q in saved_questions) if s})
        subject_ids_summary = sorted({str(s.id) for s in (q.subject for q in saved_questions) if s})
        levels_summary = sorted({q.level for q in saved_questions if q.level is not None})

        manifest_data = {
            'paket': paket_name,
            'timestamp': now_local.isoformat(),
            'source_json': str(json_file),
            'subject_ids': subject_ids_summary,
            'subject_names': subjects_summary,
            'levels': levels_summary,
            'teacher_id': str(teacher.id),
            'teacher_name': teacher.full_name,
            'cp_code': cp_code,
            'cp_name': cp_name,
            'created_count': len(saved_questions),
            'skipped_count': skipped_count,
            'question_ids': [str(q.id) for q in saved_questions],
            'image_files': image_rel_paths,
            'newly_written_images': newly_written_images,
        }
        with manifest_path.open('w', encoding='utf-8') as mf:
            json.dump(manifest_data, mf, indent=2, ensure_ascii=False)

        self.stdout.write(
            self.style.SUCCESS(
                f"Berhasil membuat {len(saved_questions)} soal baru (dilewati: {skipped_count}, gambar baru ditulis: {len(newly_written_images)})."
            )
        )
        return manifest_path

    def _cleanup_written_images(self, storage, written_paths):
        for rel_path in written_paths:
            try:
                if storage.exists(rel_path):
                    storage.delete(rel_path)
            except Exception:
                pass

    def _handle_rollback(self, rollback_path: str):
        manifest_file = Path(rollback_path).resolve()
        if not manifest_file.is_file():
            raise CommandError(f"Manifest rollback tidak ditemukan: {manifest_file}")

        try:
            with manifest_file.open('r', encoding='utf-8') as mf:
                manifest = json.load(mf)
        except Exception as exc:
            raise CommandError(f"Gagal membaca manifest {manifest_file}: {exc}") from exc

        question_ids = manifest.get('question_ids') or []
        image_files = manifest.get('image_files') or []

        if not question_ids:
            self.stdout.write(self.style.WARNING("Manifest tidak memiliki question_ids untuk di-rollback."))
            return

        questions = list(Question.objects.filter(id__in=question_ids))
        blocked = []
        used_in_exams = set(
            str(qid)
            for qid in ExamQuestion.objects.filter(question_id__in=question_ids).values_list('question_id', flat=True)
        )
        answered_ids = set(
            str(qid)
            for qid in StudentAnswer.objects.filter(question_id__in=question_ids).values_list('question_id', flat=True)
        )

        for q in questions:
            qid_str = str(q.id)
            reason = q.delete_block_reason()
            if not reason:
                if qid_str in answered_ids:
                    reason = "Soal sudah dijawab siswa."
                elif qid_str in used_in_exams:
                    reason = "Soal masih dipakai pada paket ujian."
            if reason:
                blocked.append((qid_str, reason))

        if blocked:
            details = '\n'.join(f"  - {qid}: {reason}" for qid, reason in blocked)
            raise CommandError(
                f"Rollback DIBATALKAN! {len(blocked)} soal sudah dipakai di paket ujian atau dijawab siswa:\n{details}"
            )

        with transaction.atomic():
            deleted_count, _ = Question.objects.filter(id__in=question_ids).delete()

        storage = Question._meta.get_field('question_image').storage
        deleted_images = 0
        kept_images = 0
        for rel_path in image_files:
            still_used = Question.objects.filter(question_image=rel_path).exists()
            if still_used:
                kept_images += 1
                continue
            if storage.exists(rel_path):
                storage.delete(rel_path)
                deleted_images += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Rollback selesai dari {manifest_file.name}: {deleted_count} baris DB dihapus, "
                f"{deleted_images} berkas gambar dihapus (dipertahankan karena masih dipakai: {kept_images})."
            )
        )


def _run_standalone():
    cmd = Command()
    parser = cmd.create_parser(sys.argv[0], 'import_questions_json')
    options = parser.parse_args(sys.argv[1:])
    cmd.handle(**vars(options))


if __name__ == '__main__':
    _run_standalone()
