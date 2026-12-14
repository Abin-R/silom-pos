"""Test-only settings.  NEVER used by the running app or any deploy path.

The default ``DATABASES`` points at the shared *production* Azure Postgres, so
``manage.py test`` with the normal settings would create (and drop) a
``test_instamator3`` database ON THE PRODUCTION SERVER.  This module forces a
disposable in-memory SQLite database instead, so tests can run on any machine
with zero setup and cannot reach production.

Usage:
    python manage.py test bravepos --settings=bravepos_api.settings_test

Fidelity caveat: SQLite ignores ``SELECT ... FOR UPDATE``, so the concurrency
race tests are skipped here (they carry an ``@skipUnless(postgresql)`` guard).
Run those against a local Postgres before treating the feature as verified.
"""
import os

# The real settings module reads these at import time; provide throwaway values
# so importing it never requires (or touches) the production credentials.  They
# are unused — DATABASES is fully overridden below.
os.environ.setdefault('DATABASE_USER', 'test')
os.environ.setdefault('DATABASE_PASSWORD', 'test')
os.environ.setdefault('DATABASE_HOST', 'localhost')

from .settings import *  # noqa: F401,F403,E402

# Disposable, in-memory, local.  Cannot reach the shared Postgres.
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': ':memory:',
    }
}

# Keep the test run self-contained: no error reporting, faster password hashing.
SENTRY_DSN = None
SENTRY_SELFORDER_DSN = None
GA_SELFORDER_ID = None
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']

# No test may reach the live CRM (crm.rollingpinn.com).  Creating a branch
# copies it to the CRM, so a test run that picked up a real CRM_API_KEY (from a
# .env or the shell) filed its fixture branches there: 252 "Brand New" /
# "Reg Bio" / ... branches were found in the live CRM on 2026-12-08.  Assigned,
# not setdefault, so a key in the environment is overridden.  The address is a
# reserved name that never resolves, so even a test that patches a key back in
# without mocking httpx fails to connect instead of writing to the CRM.
os.environ['CRM_API_KEY'] = ''
os.environ['CRM_API_BASE_URL'] = 'http://crm.invalid/api'
