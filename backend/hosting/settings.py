import os
import secrets
from pathlib import Path

from .origin import normalize
from .review_routes import parse_routes

try:
    REVIEW_ROUTES = parse_routes(os.environ.get("GIT_PLATFORM_REVIEW_ROUTES", ""))
except ValueError as error:
    raise RuntimeError("Invalid GIT_PLATFORM_REVIEW_ROUTES.") from error

BASE_DIR = Path(__file__).resolve().parents[1]
WEB_ROOT = BASE_DIR.parent / "frontend" / "dist"
DATA = Path(
    os.environ.get("GIT_PLATFORM_DATA", Path.home() / ".local/share/git-platform")
).resolve()
if DATA.is_relative_to(WEB_ROOT.resolve()):
    raise RuntimeError("Keep GIT_PLATFORM_DATA outside the web build.")
DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
if DATA.stat().st_mode & 0o077:
    raise RuntimeError("GIT_PLATFORM_DATA must be private to the operator (mode 0700).")

key = DATA / "secret_key"
if not key.exists():
    with key.open("x") as stream:
        stream.write(secrets.token_urlsafe(64))
SECRET_KEY = key.read_text()
if len(SECRET_KEY) < 64:
    raise RuntimeError("Check the server secret_key in GIT_PLATFORM_DATA.")

HTTPS_ORIGIN = None
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
if "GIT_PLATFORM_HTTPS_ORIGIN" in os.environ:
    try:
        HTTPS_ORIGIN = normalize(os.environ["GIT_PLATFORM_HTTPS_ORIGIN"])
    except ValueError as error:
        raise RuntimeError("Invalid GIT_PLATFORM_HTTPS_ORIGIN.") from error
    ALLOWED_HOSTS = [HTTPS_ORIGIN.removeprefix("https://").split(":")[0]]
    SESSION_COOKIE_SECURE = CSRF_COOKIE_SECURE = True
ROOT_URLCONF = "hosting.urls"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "hosting",
]
MIDDLEWARE = [
    "hosting.http.PrivateOrigin",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
]
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = CSRF_COOKIE_SAMESITE = "Strict"
CSRF_COOKIE_HTTPONLY = True
CSRF_FAILURE_VIEW = "hosting.http.csrf_failure"
SECURE_REFERRER_POLICY = "no-referrer"
DATA_UPLOAD_MAX_MEMORY_SIZE = 64 * 1024**2
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LEGACY_DATABASE = DATA / "platform.sqlite3"
HYBRID_DIRECTORY = DATA / "format-2"
HYBRID_DATABASE = HYBRID_DIRECTORY / "platform.sqlite3"
HYBRID_ENABLED = HYBRID_DIRECTORY.exists() or LEGACY_DATABASE.is_dir()
if HYBRID_ENABLED and (
    HYBRID_DIRECTORY.is_symlink()
    or not HYBRID_DATABASE.is_file()
    or HYBRID_DATABASE.is_symlink()
    or not LEGACY_DATABASE.is_dir()
    or LEGACY_DATABASE.is_symlink()
    or not (HYBRID_DIRECTORY / "ready").is_file()
):
    raise RuntimeError(
        "Incomplete Hybrid installation. Restore the offline backup before starting."
    )
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": HYBRID_DATABASE if HYBRID_ENABLED else LEGACY_DATABASE,
        "CONN_MAX_AGE": 60,
        "OPTIONS": {
            "transaction_mode": "IMMEDIATE",
            "init_command": (
                "PRAGMA journal_mode=WAL;PRAGMA cache_size=-32000;PRAGMA temp_store=MEMORY;"
            ),
        },
    }
}
TIME_ZONE = "UTC"
USE_TZ = True

# URLs can contain private repository names. Avoid logging failed requests
# verbatim, including the routine Basic challenge on every Git connection.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"private_path": {"()": "hosting.spaces.logging.RedactPrivatePath"}},
    "loggers": {"django.request": {"level": "ERROR", "filters": ["private_path"]}},
}
