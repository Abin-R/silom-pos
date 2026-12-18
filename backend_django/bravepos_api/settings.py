"""Django settings for bravepos_api.

When this lands on the shared Azure Postgres later, only the DATABASES dict
changes; everything else stays the same.  All Brave POS tables are namespaced
under the `bravepos` app label, so they will not collide with the other Django
apps that share the database.
"""
from pathlib import Path
import os
import sys

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env')


SECRET_KEY = os.environ.get(
    'DJANGO_SECRET_KEY',
    'django-insecure-dev-only-CHANGE-IN-PRODUCTION',
)
DEBUG = os.environ.get('DJANGO_DEBUG', '1') == '1'
ALLOWED_HOSTS = os.environ.get('DJANGO_ALLOWED_HOSTS', '*').split(',')


# ── Sentry (error + performance monitoring) ─────────────────────────────────
# Needs a SENTRY_DSN *and* DEBUG off.  The DEBUG gate is the important half:
# a dev machine that happens to have the DSN in its .env (to test reporting,
# or just left over) would otherwise ship every local traceback and drown the
# real issues.  The server runs DJANGO_DEBUG=0, so production still reports.
# To check reporting from your machine, run once with DJANGO_DEBUG=0 and set
# SENTRY_ENV to something other than `production` so it stays filterable.
SENTRY_DSN = os.environ.get('SENTRY_DSN')
# The customer self-order site reports to a separate project (server errors
# under /order/ plus the page's browser errors).  See sentry_filters.
SENTRY_SELFORDER_DSN = os.environ.get('SENTRY_SELFORDER_DSN')
# Google Analytics 4 measurement ID (G-XXXXXXX) for the customer self-order
# pages: the scan → cart → checkout → pay funnel.  Unset or DEBUG on means no
# tag, same gate as the browser Sentry.  See context_processors.selforder_ga.
GA_SELFORDER_ID = os.environ.get('GA_SELFORDER_ID')

# An interactive `manage.py shell` is a person at a prompt, and their typos are
# not the product's bugs.  PYTHON-DJANGO-6 was four copies of `SyntaxError:
# invalid syntax (<string>, line 29)` raised by one-liners being pasted into
# `shell -c` — whoever ran it was already reading the traceback on their own
# terminal, so the report only cost quota and cluttered triage.  Every *other*
# management command still reports (the reconcile_selforders and
# consolidate_daily crons especially), because nobody is watching those run.
_INTERACTIVE_SHELL = len(sys.argv) > 1 and sys.argv[1] == 'shell'

# A test run raises errors on purpose.  settings_test already blanks the DSN,
# but a plain `manage.py test` on a machine whose .env carries the real DSN
# with DEBUG off (shrihari-PC, 2026-11-10) filed eleven fixture faults —
# "seatalk down", "blocked by guard", SQLite UNIQUE errors — as production
# issues.  Gate on the command itself so that can't happen again.
_TEST_RUN = len(sys.argv) > 1 and sys.argv[1] == 'test'

if SENTRY_DSN and not DEBUG and not _INTERACTIVE_SHELL and not _TEST_RUN:
    import sentry_sdk
    from django.core.exceptions import DisallowedHost

    from .sentry_filters import make_router as _sentry_router

    # Customer self-order site (/order/...) → its own Sentry project.  Unset,
    # those events stay in the backend project as before.  Integrations are
    # off on this client: the main client already hooks Django, and this one
    # only ever receives finished events handed over by the router.
    _selforder_client = None
    if SENTRY_SELFORDER_DSN:
        _selforder_client = sentry_sdk.Client(
            dsn=SENTRY_SELFORDER_DSN,
            environment=os.environ.get('SENTRY_ENV', 'production'),
            release=os.environ.get('SENTRY_RELEASE') or None,
            send_default_pii=False,
            default_integrations=False,
            auto_enabling_integrations=False,
            integrations=[],
        )
    _sentry_before_send, _sentry_before_send_txn = _sentry_router(_selforder_client)

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        environment=os.environ.get('SENTRY_ENV', 'production'),
        # Performance: fraction of requests traced. 1.0 = every request while
        # we're getting started; dial down (e.g. 0.2) once traffic grows.
        traces_sample_rate=float(os.environ.get('SENTRY_TRACES_RATE', '1.0')),
        # POS payloads can carry customer/order data — keep PII out of Sentry.
        send_default_pii=False,
        # Internet background noise: bots hit the server's raw IP, Django
        # rejects the Host header, Sentry pages us about it.  Nothing we can
        # fix in code — the request never belonged to us.
        ignore_errors=[DisallowedHost],
        # One broken deploy used to mean 1,041 copies of the same traceback,
        # because the tablets poll and every poll re-raised it.  This collapses
        # a storm onto a log scale (~11 events for that same outage) without
        # muting a fault that only fires once.  See sentry_filters.
        before_send=_sentry_before_send,
        before_send_transaction=_sentry_before_send_txn,
        # Tie every event to the commit actually running, so "is this fixed
        # yet?" is answerable from the issue page.  The deploy script exports
        # it; falling back to unset is fine (Sentry just omits the field).
        release=os.environ.get('SENTRY_RELEASE') or None,
    )


INSTALLED_APPS = [
    'django.contrib.contenttypes',
    'django.contrib.auth',
    # Sessions + messages are required for the backoffice login flow
    # (django.contrib.auth.views.LoginView reads session and flashes
    # messages on success/failure).
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.humanize',
    'django.contrib.staticfiles',
    # Third-party
    'rest_framework',
    'corsheaders',
    # Brave POS app — table prefix `bravepos_*`
    'bravepos.apps.BraveposConfig',
    # Server-rendered backoffice (Bootstrap + Chart.js). Read-only views
    # against the bravepos models. No tables of its own.
    'backoffice.apps.BackofficeConfig',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    # Makes `/backoffice/branches` and `/backoffice/branches/` both work, in
    # both directions and without dropping a POST body — the job APPEND_SLASH
    # below only half does. See bravepos_api/middleware.py.
    'bravepos_api.middleware.SlashTolerantMiddleware',
    # A tablet signed in to the CS team branch (Branch.is_cs) may read and
    # print but not change anything. See bravepos_api/middleware.py.
    'bravepos_api.middleware.CsTillReadOnlyMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    # Custom Staff-aware auth middleware. Django's default
    # AuthenticationMiddleware hydrates request.user by int-coercing the
    # session's PK, which blows up on our UUID-keyed Staff. See
    # backoffice/middleware.py for the reasoning.
    'backoffice.middleware.StaffAuthMiddleware',
    # Must sit after StaffAuthMiddleware — it reads request.user to attribute
    # audit rows to the signed-in staff member.
    'backoffice.middleware.AuditContextMiddleware',
    # Keeps "viewer" accounts to the report pages. After StaffAuthMiddleware
    # for the same reason as the audit one above.
    'backoffice.middleware.ViewerAccessMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'bravepos_api.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                # Required by login_required / template `user`/`messages`
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                # Shop name + the counts the backoffice rail carries.
                'backoffice.context_processors.nav',
                # Browser Sentry config for the self-order pages.
                'bravepos_api.context_processors.selforder_sentry',
                # Google Analytics funnel for the self-order pages.
                'bravepos_api.context_processors.selforder_ga',
            ],
        },
    },
]

WSGI_APPLICATION = 'bravepos_api.wsgi.application'


# ── Database ────────────────────────────────────────────────────────────────
# Shared Azure Postgres `instamator3`, also used by `home` and `instamator_app`.
# All Brave POS tables are prefixed `bravepos_*` via the app label, so
# migrations only ever touch our own tables — never the other servers'.
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'instamator3',
        'USER': os.environ['DATABASE_USER'],
        'PASSWORD': os.environ['DATABASE_PASSWORD'],
        'HOST': os.environ['DATABASE_HOST'],
        'PORT': '5432',
        'CONN_MAX_AGE': 60,
        # Persistent connections get killed out from under us — Postgres
        # restarts, and the network path between here and the DB drops idle
        # sockets.  Without this, the next request to reuse a dead connection
        # raises `SSL SYSCALL error: EOF detected` instead of reconnecting.
        # Django 4.1+ pings the connection first and transparently reopens it.
        'CONN_HEALTH_CHECKS': True,
        'OPTIONS': {
            'sslmode': 'require',
            # Default is no timeout: if the DB host stops answering, gunicorn
            # workers block until the 120s request timeout and the whole POS
            # stalls.  Fail in 10s so the tablet gets an error it can retry.
            'connect_timeout': 10,
        },
    }
}


# ── DRF ─────────────────────────────────────────────────────────────────────
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [],   # PIN-based auth lives in the views
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.AllowAny',
    ],
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
    ],
    'DEFAULT_PARSER_CLASSES': [
        'rest_framework.parsers.JSONParser',
    ],
    # Return Decimal fields as JSON numbers instead of strings.  The frontend
    # uses .toFixed(2) and arithmetic on price/stock/totals — getting strings
    # back crashes the React Native app (Drawer screen most visibly).  Numbers
    # are also what the legacy FastAPI backend returned.
    'COERCE_DECIMAL_TO_STRING': False,
}


# ── CORS ────────────────────────────────────────────────────────────────────
# Matches the old FastAPI behaviour (`allow_origins=["*"]`).  In production
# we'll restrict to the actual web origin once that's stable.
CORS_ALLOW_ALL_ORIGINS = True
CORS_ALLOW_CREDENTIALS = False
# Custom response headers are invisible to browser JS unless listed here, and
# the web build is cross-origin (8081 -> 8000). Without this the Orders pager
# cannot read the total and would show no page count.
CORS_EXPOSE_HEADERS = ['X-Total-Count']


# ── Misc ────────────────────────────────────────────────────────────────────
LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'Asia/Bangkok'

# Whether the till's own Add product must send a Shopster product ID.  Off
# until the app update that adds the field has reached every till: installed
# builds without it would otherwise be unable to add a product at all.  The
# backoffice and the Shopster API require it regardless.
TILL_REQUIRES_PRODUCT_BARCODE = os.environ.get(
    'TILL_REQUIRES_PRODUCT_BARCODE', '').lower() in ('1', 'true', 'yes')
USE_I18N = True
USE_TZ = True
STATIC_URL = 'static/'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Frontend calls /api/categories (no trailing slash); the router below is
# configured to match.  Disabling APPEND_SLASH avoids 301-redirecting POSTs,
# which silently drops the request body.
#
# Stays off: SlashTolerantMiddleware does the same job in both directions and
# redirects unsafe methods with a 308, which clients must replay with the
# original method and body.  Turning this back on would reintroduce the 301.
APPEND_SLASH = False

# Product images are stored as base64 data URLs in a normal form field (the
# backoffice product form has no file-upload pipeline). The form now downscales
# images client-side to ~tens of KB, but editing a product saved before that
# change re-posts its original (possibly multi-MB) data URL. Lift the request
# body cap from Django's 2.5 MB default so those edits don't 400.
DATA_UPLOAD_MAX_MEMORY_SIZE = 15 * 1024 * 1024  # 15 MB

# ── Auth (backoffice only) ──────────────────────────────────────────────────
# The DRF-based POS API at /api/* uses its own PIN/token auth; these settings
# only affect server-rendered /backoffice/* pages, which require a login.
#
# Auth backend: `bravepos.Staff` via `backoffice.auth_backend.StaffBackend`,
# NOT the shared `auth_user` table. The Postgres box is shared with `home`
# and `instamator_app`; their seed scripts kept rewriting our admin row in
# `auth_user`, breaking login. `bravepos_staff` is app-owned and stable.
AUTHENTICATION_BACKENDS = [
    'backoffice.auth_backend.StaffBackend',
]
LOGIN_URL = '/backoffice/login/'
LOGIN_REDIRECT_URL = '/backoffice/'
LOGOUT_REDIRECT_URL = '/backoffice/login/'

# Brave POS app config
BRAVEPOS = {
    # External payment gateway
    'BEAM_PLAYGROUND_URL': 'https://playground.api.beamcheckout.com',
    'BEAM_PRODUCTION_URL': 'https://api.beamcheckout.com',

    # Public origin this server is reachable at, used to build the absolute
    # URLs we hand to third parties: the self-order QR a customer scans, and
    # the redirectUrl Beam bounces their browser back to after a card payment.
    # Must be overridable — in local dev the customer's phone has to reach this
    # box, not the production host.
    'PUBLIC_BASE_URL': os.environ.get(
        'PUBLIC_BASE_URL', 'https://pos.rollingpinn.com',
    ).rstrip('/'),
}

# shopify_django_app, which issues the PEAK receipt behind the link in Grab /
# SilomPOS calendar events (backoffice/calendar_peak_views.py).  The key is
# shared with shopify_django_app's PEAK_RECEIPT_API_KEY; unset means the page
# says it is not configured instead of calling out.
SHOPIFY_APP_BASE_URL = os.environ.get(
    'SHOPIFY_APP_BASE_URL', 'https://shopify-app.rollingpinn.com').rstrip('/')
SHOPIFY_PEAK_RECEIPT_KEY = os.environ.get('SHOPIFY_PEAK_RECEIPT_KEY', '')


# ── Logging ─────────────────────────────────────────────────────────────────
# With DEBUG off, Django sends an unhandled request error only to mail_admins
# (unconfigured here) and Sentry, so the gunicorn journal showed a bare "500"
# with no traceback. Write django.request errors to stderr as well, which
# gunicorn forwards to `journalctl -u bravepos`.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {'class': 'logging.StreamHandler'},
    },
    'loggers': {
        'django.request': {
            'handlers': ['console'],
            'level': 'ERROR',
            'propagate': True,
        },
    },
}

# ── Customer-service orders (bravepos/cs_orders.py) ──────────────────────────
# Lalamove quotes for CS deliveries: secrets in env, the dispatch point (BIO
# HOUSE) here.  Quotes are refused with a clear message when the keys are unset.
LALAMOVE_API_KEY = os.environ.get('LALAMOVE_API_KEY', '')
LALAMOVE_API_SECRET = os.environ.get('LALAMOVE_API_SECRET', '')
LALAMOVE_BASE_URL = os.environ.get('LALAMOVE_BASE_URL', 'https://rest.lalamove.com')
CS_DISPATCH_LAT = '13.7372332'
CS_DISPATCH_LNG = '100.5713647'
CS_DISPATCH_ADDRESS = 'Biohouse, 55 ซ. สุขุมวิท 39 แขวงคลองตันเหนือ เขตวัฒนา กรุงเทพมหานคร 10110'
# Where a CS transfer is paid: the company PromptPay (QR in the summary) and
# K-Bank account.  Not secrets — they are sent to every transfer customer.
CS_PROMPTPAY_ID = '0105563083534'
CS_BANK_NAME = 'K-Bank'
CS_BANK_ACCOUNT_NAME = 'Brave Brand Co. Ltd.'
CS_BANK_ACCOUNT_NUMBER = '070-8-50990-6'
# The browser key for the take-order page's address search and map pin.
GOOGLE_MAPS_BROWSER_KEY = os.environ.get('GOOGLE_MAPS_BROWSER_KEY', '')

# The logistics sheet (bravepos.logistics_sheet): a new tab of "Schedule
# Delivery Man" from the Customer orders page, written as GOOGLE_SHEETS_USER
# through the service account whose JSON key is GOOGLE_SERVICE_ACCOUNT_FILE.
GOOGLE_SERVICE_ACCOUNT_FILE = os.environ.get('GOOGLE_SERVICE_ACCOUNT_FILE', '')
GOOGLE_SHEETS_USER = os.environ.get('GOOGLE_SHEETS_USER', 'tech@therollingpinn.com')
LOGISTICS_SHEET_ID = os.environ.get('LOGISTICS_SHEET_ID', '1g2WRKc8v1uGkLSfFisZzfHJpTejon_GIc7rCef_-xGE')

# The Grab stock sync (bravepos.grab_sync): Grab orders deducted from BravePOS
# stock, and Grab's quantities set from it, by shopify_django_app's
# grab_stock_sync poller.  OFF until the owner decides to start it: linking a
# branch to its Grab outlet (Branch.grab_merchant_id) is then only for creating
# products on Grab (below), and the stock endpoints answer 503 to every call
# however the poller is set up; the watchdog sends nothing.  In code on purpose,
# not env.  Before turning it on: set each linked branch's grab_linked_at to
# the switch-on time (orders placed before it are never deducted, and orders
# sold while this was off must not be), restore the poller cron on the shopify
# server, check BRAVEPOS_GRAB_API_KEY there matches GRAB_SYNC_API_KEY here.
GRAB_STOCK_SYNC_ENABLED = False

# Creating products on Grab and TikTok Shop from the product form
# (bravepos.channels).  Grab goes through its merchant portal with the session
# shopify_django_app keeps fresh in ``home_grabtoken`` (shared DB), so it needs
# nothing here.  TikTok Shop's app credentials are the ones instamator and
# shopify_django_app already use.  Grab requires an English and a Chinese name
# on every item; the Chinese is machine-translated with this key (instamator
# did the same) and falls back to the English text when it is unset.
TIKTOKSHOP_APP_KEY = os.environ.get('TIKTOKSHOP_APP_KEY', '')
TIKTOKSHOP_APP_SECRET = os.environ.get('TIKTOKSHOP_APP_SECRET', '')
TIKTOKSHOP_SHOP_ID = os.environ.get('TIKTOKSHOP_SHOP_ID', '')
TIKTOKSHOP_SHOP_CIPHER = os.environ.get('TIKTOKSHOP_SHOP_CIPHER', '')
TIKTOKSHOP_REFRESH_TOKEN = os.environ.get('TIKTOKSHOP_REFRESH_TOKEN', '')
GOOGLE_TRANSLATE_API_KEY = os.environ.get('GOOGLE_TRANSLATE_API_KEY', '')
