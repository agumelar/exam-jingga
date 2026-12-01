"""Base settings for Exam Jingga DATH Stack project."""
import os
import sys
from pathlib import Path
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# Load .env file
load_dotenv(BASE_DIR / '.env')

# Add apps directory to sys.path
apps_dir = str(BASE_DIR / 'apps')
if apps_dir not in sys.path:
    sys.path.insert(0, apps_dir)

# Tanpa nilai bawaan: development.py mengisi kunci lokal, production.py menolak start bila kosong.
# .env VPS memakai nama SECRET_KEY, jadi keduanya dibaca.
SECRET_KEY = os.environ.get('DJANGO_SECRET_KEY') or os.environ.get('SECRET_KEY', '')

# Application definition
DJANGO_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
]

THIRD_PARTY_APPS = []

LOCAL_APPS = [
    'apps.core.apps.CoreConfig',
    'apps.accounts.apps.AccountsConfig',
    'apps.master_data.apps.MasterDataConfig',
    'apps.questions.apps.QuestionsConfig',
    'apps.schedules.apps.SchedulesConfig',
    'apps.exam_engine.apps.ExamEngineConfig',
    'apps.reports.apps.ReportsConfig',
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'apps.accounts.policy.nav_permissions',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

# Custom User Model
AUTH_USER_MODEL = 'accounts.CustomUser'

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# Internationalization
LANGUAGE_CODE = 'id'
TIME_ZONE = 'Asia/Jakarta'
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files (public question illustrations & school branding assets)
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

# Private storage (outside web root & MEDIA_ROOT; served only through authenticated Django views)
PRIVATE_STUDENT_PHOTOS_DIR = Path(
    os.environ.get('PRIVATE_STUDENT_PHOTOS_DIR', str(BASE_DIR / 'private_storage' / 'student_photos'))
)

# Backup sebelum hapus permanen paket ujian (scripts/backup_db.sh mode --arsip)
BACKUP_DIR = os.environ.get('BACKUP_DIR', '/opt/exam-jingga-backups')
PURGE_ARCHIVE_DIR = os.environ.get('PURGE_ARCHIVE_DIR', os.path.join(BACKUP_DIR, 'arsip-hapus'))
BACKUP_SCRIPT = str(BASE_DIR / 'scripts' / 'backup_db.sh')

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Authentication URLs
LOGIN_URL = 'accounts:login'
LOGIN_REDIRECT_URL = '/dashboard/'
LOGOUT_REDIRECT_URL = 'accounts:login'

# Komputer lab dipakai bergantian: sesi berakhir saat browser ditutup dan paling lama 10 jam.
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
SESSION_COOKIE_AGE = 10 * 60 * 60

# Keycloak SSO Configuration
KEYCLOAK_URL = os.environ.get('KEYCLOAK_URL', 'https://sso.smkn1rongga.sch.id').rstrip('/')
KEYCLOAK_REALM = os.environ.get('KEYCLOAK_REALM', 'sekolah')
KEYCLOAK_CLIENT_ID = os.environ.get('KEYCLOAK_CLIENT_ID', 'exam-jingga')
KEYCLOAK_CLIENT_SECRET = os.environ.get('KEYCLOAK_CLIENT_SECRET', '')
# Client login exam-jingga bertipe public (PKCE), jadi sinkron data pusat memakai client confidential terpisah
DATA_MASTER_CLIENT_ID = os.environ.get('DATA_MASTER_CLIENT_ID', 'exam-jingga-sync')
DATA_MASTER_CLIENT_SECRET = os.environ.get('DATA_MASTER_CLIENT_SECRET', '')

# Data Master Pusat OpenAPI URL & Webhook Secret
DATA_MASTER_BASE_URL = os.environ.get('DATA_MASTER_BASE_URL', 'https://data.smkn1rongga.sch.id').rstrip('/')
WEBHOOK_SECRET_KEY = os.environ.get('WEBHOOK_SECRET_KEY', '')


