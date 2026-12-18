import os
import secrets
from pathlib import Path

from .layout import hybrid_enabled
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
HYBRID_ENABLED = hybrid_enabled(LEGACY_DATABASE, HYBRID_DATABASE)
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

ARTIFACT_DAYS = int(os.environ.get("GIT_PLATFORM_ARTIFACT_DAYS", "30"))
ARTIFACT_BYTES = int(os.environ.get("GIT_PLATFORM_ARTIFACT_BYTES", 128 * 1024**2))
if not 1 <= ARTIFACT_DAYS <= 365 or not 1 <= ARTIFACT_BYTES <= 2**40:
    raise RuntimeError("Use 1–365 days and a positive artifact quota of at most 1 TiB.")

# Actions dependency caches: a budget per repository and a high-water mark across all of them.
ACTIONS_CACHE_BYTES = int(os.environ.get("GIT_PLATFORM_ACTIONS_CACHE_BYTES", 1024**3))
ACTIONS_CACHE_TOTAL_BYTES = int(os.environ.get("GIT_PLATFORM_ACTIONS_CACHE_TOTAL_BYTES", 8 * 1024**3))
if not 1 <= ACTIONS_CACHE_BYTES <= 2**40 or not 1 <= ACTIONS_CACHE_TOTAL_BYTES <= 2**42:
    raise RuntimeError("Use positive Actions cache budgets of at most 1 TiB per repository and 4 TiB in total.")

# Actions execution stays disabled independently of the native GIT_PLATFORM_RUNNER toggle.
ACTIONS_ENABLED = os.environ.get("GIT_PLATFORM_ACTIONS_ENABLED") == "1"
ACTIONS_LOG_DAYS = int(os.environ.get("GIT_PLATFORM_ACTIONS_LOG_DAYS", "30"))
if not 1 <= ACTIONS_LOG_DAYS <= 365:
    raise RuntimeError("Use 1–365 days for GIT_PLATFORM_ACTIONS_LOG_DAYS.")

# The Actions secret key file lives outside DATA, so backups of the data directory hold only
# ciphertext. It is read on each use, never at startup: a missing or bad file disables secret
# writes instead of the server.
ACTIONS_SECRET_KEYS = os.environ.get("GIT_PLATFORM_ACTIONS_SECRET_KEYS", "")
# The OIDC signing key file follows the same rules: outside DATA, read on each use, and a missing
# or bad file disables job identity tokens instead of the server.
ACTIONS_OIDC_KEYS = os.environ.get("GIT_PLATFORM_ACTIONS_OIDC_KEYS", "")
# Deployment proofs (M7f3) use their own key file under the same rules, never the OIDC keys, so a
# receiver can never take a job's identity token for a proof the platform signed.
ACTIONS_DEPLOYMENT_KEYS = os.environ.get("GIT_PLATFORM_ACTIONS_DEPLOYMENT_KEYS", "")
# Audiences a job may request besides its owner's default, as a comma-separated list such as
# "sts.amazonaws.com,https://deploy.example". Anything else is refused.
ACTIONS_OIDC_AUDIENCES = frozenset(
    a.strip() for a in os.environ.get("GIT_PLATFORM_ACTIONS_OIDC_AUDIENCES", "").split(",") if a.strip()
)
