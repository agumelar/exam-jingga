import json
from io import StringIO
from pathlib import Path

import pytest
from PIL import Image
from django.contrib.auth import get_user_model
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.accounts.models import Role
from apps.master_data.models import Subject, Teacher
from apps.questions.models import Question
from apps.schedules.models import Exam, ExamQuestion

User = get_user_model()


@pytest.fixture
def isolated_media(tmp_path, settings, monkeypatch):
    """Arahkan storage gambar Question ke direktori tmp_path agar test terisolasi."""
    media_root = tmp_path / 'media'
    media_root.mkdir(parents=True, exist_ok=True)
    settings.MEDIA_ROOT = str(media_root)
    test_storage = FileSystemStorage(location=str(media_root), base_url='/media/')
    monkeypatch.setattr(Question._meta.get_field('question_image'), 'storage', test_storage)
    return media_root


def _create_sample_package(base_dir: Path, paket='hots-test-x', subject_name='Informatika', level=10, count=50):
    pkg_dir = base_dir / paket
    img_dir = pkg_dir / 'images'
    img_dir.mkdir(parents=True, exist_ok=True)

    # Buat 2 file gambar PNG; gambar ke-1 dipakai bersama oleh soal #1, #2, #3
    for fname in (f'{paket}-g01.png', f'{paket}-g02.png'):
        im = Image.new('RGB', (40, 40), color='white')
        im.save(img_dir / fname)

    answers = ['A', 'B', 'C', 'D', 'E']
    questions = []
    for i in range(1, count + 1):
        img = None
        if i in (1, 2, 3):
            img = f'{paket}-g01.png'
        elif i == 4:
            img = f'{paket}-g02.png'

        questions.append({
            'nomor': i,
            'subject_name': subject_name,
            'level': level,
            'question_text': f"Soal HOTS nomor {i}.\n\nParagraf kedua untuk uji newline.",
            'question_image': img,
            'option_a': f"Opsi A soal {i}",
            'option_b': f"Opsi B soal {i}",
            'option_c': f"Opsi C soal {i}",
            'option_d': f"Opsi D soal {i}",
            'option_e': f"Opsi E soal {i}",
            'correct_answer': answers[(i - 1) % 5],
            'info_guru': {'level_kognitif': 'C4', 'pembahasan': 'Contoh'},
        })

    json_path = pkg_dir / f'{paket}.json'
    with json_path.open('w', encoding='utf-8') as f:
        json.dump(
            {
                'meta': {'paket': paket, 'mapel': subject_name, 'level': level, 'jumlah_soal': count},
                'questions': questions,
            },
            f,
            ensure_ascii=False,
        )
    return json_path, img_dir


@pytest.fixture
def hots_master_data(db):
    user = User.objects.create_user(
        username='199208242020121012',
        full_name='Suhendar Aryadi, S.Pd., Gr.',
        role=Role.GURU,
    )
    teacher = Teacher.objects.create(
        user=user,
        nip='199208242020121012',
        full_name='Suhendar Aryadi, S.Pd., Gr.',
        email=None,
    )
    subj_inf = Subject.objects.create(name='Informatika')
    subj_rpl = Subject.objects.create(name='Konsentrasi Keahlian RPL')
    return teacher, subj_inf, subj_rpl


@pytest.mark.django_db
def test_dry_run_does_not_write_db_or_media(tmp_path, isolated_media, hots_master_data):
    teacher, subj_inf, _ = hots_master_data
    json_path, img_dir = _create_sample_package(tmp_path)
    manifest_dir = tmp_path / 'manifests'

    out = StringIO()
    call_command(
        'import_questions_json',
        str(json_path),
        '--images-dir', str(img_dir),
        '--teacher', teacher.nip,
        '--manifest-dir', str(manifest_dir),
        '--dry-run',
        stdout=out,
    )

    output = out.getvalue()
    assert Question.objects.count() == 0
    assert not manifest_dir.exists()
    assert not (isolated_media / 'questions').exists()
    assert subj_inf.name in output
    assert teacher.full_name in output
    assert 'A=10, B=10, C=10, D=10, E=10' in output
    assert 'baru=50, duplikat/dilewati=0' in output
    assert 'Gambar Unik    : 2 berkas' in output


@pytest.mark.django_db
def test_apply_creates_50_questions_reuses_shared_images_and_writes_manifest(tmp_path, isolated_media, hots_master_data):
    teacher, _, subj_rpl = hots_master_data
    json_path, img_dir = _create_sample_package(
        tmp_path,
        paket='hots-basis-data-xi',
        subject_name='Basis Data',
        level=11,
        count=50,
    )
    manifest_dir = tmp_path / 'manifests'

    out = StringIO()
    call_command(
        'import_questions_json',
        str(json_path),
        '--images-dir', str(img_dir),
        '--teacher', teacher.nip,
        '--subject', 'Konsentrasi Keahlian RPL',
        '--cp-name', 'Basis Data',
        '--manifest-dir', str(manifest_dir),
        '--apply',
        stdout=out,
    )

    assert Question.objects.filter(subject=subj_rpl, level=11, created_by=teacher).count() == 50

    ordered = list(Question.objects.filter(subject=subj_rpl, level=11))
    assert len(ordered) == 50
    assert ordered[0].question_text.startswith('Soal HOTS nomor 1.\n\nParagraf kedua')
    assert ordered[-1].question_text.startswith('Soal HOTS nomor 50.')
    assert ordered[0].cp_code == ''
    assert ordered[0].cp_name == 'Basis Data'
    assert ordered[0].correct_answer == 'A'

    # Gambar stimulus bersama dipakai ulang tanpa duplikasi fisik di disk
    q_dir = isolated_media / 'questions'
    saved_files = sorted(p.name for p in q_dir.iterdir())
    assert saved_files == ['hots-basis-data-xi-g01.png', 'hots-basis-data-xi-g02.png']
    assert ordered[0].question_image.name == 'questions/hots-basis-data-xi-g01.png'
    assert ordered[1].question_image.name == 'questions/hots-basis-data-xi-g01.png'
    assert ordered[2].question_image.name == 'questions/hots-basis-data-xi-g01.png'
    assert ordered[3].question_image.name == 'questions/hots-basis-data-xi-g02.png'
    assert not ordered[4].question_image

    manifests = list(manifest_dir.glob('import_manifest_hots-basis-data-xi_*.json'))
    assert len(manifests) == 1
    manifest_data = json.loads(manifests[0].read_text(encoding='utf-8'))
    assert manifest_data['created_count'] == 50
    assert len(manifest_data['question_ids']) == 50
    assert manifest_data['image_files'] == [
        'questions/hots-basis-data-xi-g01.png',
        'questions/hots-basis-data-xi-g02.png',
    ]


@pytest.mark.django_db
def test_apply_second_time_is_idempotent(tmp_path, isolated_media, hots_master_data):
    teacher, subj_inf, _ = hots_master_data
    json_path, img_dir = _create_sample_package(tmp_path)
    manifest_dir = tmp_path / 'manifests'

    call_command(
        'import_questions_json',
        str(json_path),
        '--images-dir', str(img_dir),
        '--teacher', teacher.nip,
        '--manifest-dir', str(manifest_dir),
        '--apply',
    )
    assert Question.objects.filter(subject=subj_inf, level=10).count() == 50

    out = StringIO()
    call_command(
        'import_questions_json',
        str(json_path),
        '--images-dir', str(img_dir),
        '--teacher', teacher.nip,
        '--manifest-dir', str(manifest_dir),
        '--apply',
        stdout=out,
    )

    assert Question.objects.filter(subject=subj_inf, level=10).count() == 50
    assert 'baru=0, duplikat/dilewati=50' in out.getvalue()


@pytest.mark.django_db
def test_rollback_deletes_questions_and_images(tmp_path, isolated_media, hots_master_data):
    teacher, _, _ = hots_master_data
    json_path, img_dir = _create_sample_package(tmp_path)
    manifest_dir = tmp_path / 'manifests'

    call_command(
        'import_questions_json',
        str(json_path),
        '--images-dir', str(img_dir),
        '--teacher', teacher.nip,
        '--manifest-dir', str(manifest_dir),
        '--apply',
    )
    manifest_file = next(manifest_dir.glob('import_manifest_*.json'))
    assert Question.objects.count() == 50
    assert (isolated_media / 'questions' / 'hots-test-x-g01.png').exists()

    call_command('import_questions_json', '--rollback', str(manifest_file))

    assert Question.objects.count() == 0
    assert not (isolated_media / 'questions' / 'hots-test-x-g01.png').exists()
    assert not (isolated_media / 'questions' / 'hots-test-x-g02.png').exists()


@pytest.mark.django_db
def test_rollback_refuses_when_question_used_in_exam(tmp_path, isolated_media, hots_master_data):
    teacher, subj_inf, _ = hots_master_data
    json_path, img_dir = _create_sample_package(tmp_path)
    manifest_dir = tmp_path / 'manifests'

    call_command(
        'import_questions_json',
        str(json_path),
        '--images-dir', str(img_dir),
        '--teacher', teacher.nip,
        '--manifest-dir', str(manifest_dir),
        '--apply',
    )
    manifest_file = next(manifest_dir.glob('import_manifest_*.json'))

    first_q = Question.objects.first()
    exam = Exam.objects.create(teacher=teacher, subject=subj_inf, title='UH Informatika X', level=10)
    ExamQuestion.objects.create(exam=exam, question=first_q, order_number=1)

    with pytest.raises(CommandError, match='Rollback DIBATALKAN'):
        call_command('import_questions_json', '--rollback', str(manifest_file))

    assert Question.objects.count() == 50
    assert (isolated_media / 'questions' / 'hots-test-x-g01.png').exists()


@pytest.mark.django_db
def test_missing_subject_or_teacher_errors_without_creating(tmp_path, isolated_media, hots_master_data):
    teacher, _, _ = hots_master_data
    json_path, img_dir = _create_sample_package(
        tmp_path,
        paket='hots-basis-data-xi',
        subject_name='Basis Data',
        level=11,
        count=5,
    )

    with pytest.raises(CommandError, match='Subject'):
        call_command(
            'import_questions_json',
            str(json_path),
            '--images-dir', str(img_dir),
            '--teacher', teacher.nip,
        )
    assert Subject.objects.count() == 2

    with pytest.raises(CommandError, match='Guru'):
        call_command(
            'import_questions_json',
            str(json_path),
            '--images-dir', str(img_dir),
            '--teacher', 'guru-tidak-ada',
            '--subject', 'Konsentrasi Keahlian RPL',
        )
    assert Teacher.objects.count() == 1
