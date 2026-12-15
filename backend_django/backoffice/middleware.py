"""Session-backed auth for backoffice Staff users.

Django's default ``AuthenticationMiddleware`` hydrates ``request.user`` via
``get_user()`` which does::

    get_user_model()._meta.pk.to_python(session[SESSION_KEY])

That path assumes the User model's PK type matches the session-stored value.
Our Staff PK is a UUID but ``get_user_model()`` returns ``auth.User`` (integer
PK), so the ``int()`` conversion blows up with ``ValidationError`` on every
authenticated request. We can't set ``AUTH_USER_MODEL = 'bravepos.Staff'``
either — Staff doesn't inherit ``AbstractBaseUser`` and shouldn't, since it
already models a per-branch PIN-login staff record.

This middleware bypasses the coercion entirely. It reads ``SESSION_KEY``,
looks the Staff up by UUID directly, and verifies the session-auth hash
(same rotation check Django does — Staff invalidation on password change).
"""
from __future__ import annotations

from django.conf import settings
from django.contrib.auth import (
    BACKEND_SESSION_KEY,
    HASH_SESSION_KEY,
    SESSION_KEY,
    load_backend,
)
from django.contrib.auth.models import AnonymousUser
from django.utils.crypto import constant_time_compare
from django.utils.functional import SimpleLazyObject


def _resolve_staff(request):
    session_key = request.session.get(SESSION_KEY)
    backend_path = request.session.get(BACKEND_SESSION_KEY)
    if not session_key or backend_path not in settings.AUTHENTICATION_BACKENDS:
        return AnonymousUser()
    backend = load_backend(backend_path)
    user = backend.get_user(session_key)
    if user is None:
        return AnonymousUser()
    # Session-auth-hash rotation check: if the Staff password changes, all
    # previously-issued sessions become invalid.
    stored_hash = request.session.get(HASH_SESSION_KEY) or ""
    fresh_hash = user.get_session_auth_hash()
    if not constant_time_compare(stored_hash, fresh_hash):
        request.session.flush()
        return AnonymousUser()
    return user


class StaffAuthMiddleware:
    """Drop-in replacement for ``django.contrib.auth.middleware.AuthenticationMiddleware``
    that hydrates ``request.user`` as a Staff instance (via the configured
    AUTHENTICATION_BACKENDS) instead of going through ``get_user_model()``."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.user = SimpleLazyObject(lambda: _resolve_staff(request))
        return self.get_response(request)


def _client_ip(request):
    """Real client IP behind nginx. `REMOTE_ADDR` is the proxy on this box, so
    the left-most `X-Forwarded-For` entry is the caller."""
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if forwarded:
        candidate = forwarded.split(",")[0].strip()
        if candidate:
            return candidate
    return request.META.get("REMOTE_ADDR") or None


class AuditContextMiddleware:
    """Opens an audit context for the duration of each request.

    The model signals in ``bravepos.audit`` fire far from the request — inside
    serializers, ``save()`` calls, management helpers — so this thread-local is
    how a write learns who made it and from where. Cleared in a ``finally`` so
    a thread returning to the pool can never inherit the previous request's
    actor.

    Must come **after** ``StaffAuthMiddleware`` so ``request.user`` exists.
    ``request.user`` is only touched lazily, at the moment an audit row is
    actually written, so read-only requests still cost no extra query.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from bravepos import audit

        path = request.path or ""
        source = "backoffice" if path.startswith("/backoffice") else "api"
        audit.set_context(
            actor=None,
            source=source,
            method=request.method or "",
            path=path,
            ip=_client_ip(request),
            user_agent=request.META.get("HTTP_USER_AGENT", ""),
        )
        # Backoffice requests are session-authenticated, so the actor is known
        # up front. POS API requests resolve theirs later, in
        # `bravepos.views.get_session`, once the bearer token is validated.
        if source == "backoffice":
            audit.set_context_actor_resolver(lambda: _authenticated_or_none(request))
        try:
            return self.get_response(request)
        finally:
            audit.clear_context()


def _authenticated_or_none(request):
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    return user


# What a "viewer" account may open: the Overview and Reports sections of the
# rail, their exports, and the pages those reports link into. An allowlist, not
# a blocklist — a page added to the backoffice later stays closed to viewers
# until someone decides it is a report.
VIEWER_URL_NAMES = frozenset({
    "login", "logout", "app_css", "favicon", "apple_touch_icon", "product_image",
    "home", "dashboard",
    "transactions", "transactions_export", "receipt_print",
    "report_daily", "report_daily_export",
    "report_daily_detail", "report_daily_detail_export",
    "report_sell", "report_sell_export",
    "report_sku", "report_sku_export",
    "report_add_on", "report_add_on_export",
    "report_tax", "report_tax_export",
    "inventory", "inventory_export",
    "stock_in", "stock_in_export", "stock_in_document",
    "stock_out", "stock_out_export", "stock_out_document", "stock_document_image",
    "periodic_checks",
    # The kitchen's production totals — read only, like everything above.
    "production_kitchen", "production_kitchen_export",
})

# What a "packer" account may open: the dashboard, Check stock and Packing.
# Unlike a viewer it may write, but only on those pages — neither a check
# document nor a packed quantity moves stock, so this can't change what the
# shop has on hand.
PACKER_URL_NAMES = frozenset({
    "login", "logout", "app_css", "favicon", "apple_touch_icon", "product_image",
    "home", "dashboard",
    "check_stock", "check_stock_new", "check_stock_document", "check_stock_delete",
    "production_packing", "production_packing_export",
    # Customer orders list and each order's summary, to read only (owner,
    # 2026-12-15): what is going out and when.  No driver giving, no export.
    "cs_orders", "cs_order_logistics_summary", "cs_order_slip_image",
    # Asking for an order's kitchen slip again (owner, 2026-12-15).
    "cs_order_reprint_slip",
})
PACKER_WRITE_URL_NAMES = frozenset({
    "logout", "check_stock_new", "check_stock_document", "check_stock_delete",
    "production_packing", "cs_order_reprint_slip",
})

# What a "stock_supervisor" account may open: the production request form,
# which it may save, and the history of its branches' requests. No dashboard —
# "home" and "dashboard" send it to the form.
STOCK_SUPERVISOR_URL_NAMES = frozenset({
    "login", "logout", "app_css", "favicon", "apple_touch_icon", "product_image",
    "production_request", "production_requests",
})
STOCK_SUPERVISOR_WRITE_URL_NAMES = frozenset({"logout", "production_request"})

# What a "cs" (customer-service agent) account may open: the Customer orders
# pages and the JSON API behind the take-order page, all of which it may also
# post to.  Nothing else — no dashboard, reports or catalogue.
# The take-order page and the API behind it: taking, editing, paying for and
# cancelling orders.  The CS team's alone (owner, 2026-12-15).
TAKE_ORDER_WRITE_URL_NAMES = frozenset({
    "cs_take_order", "cs_take_order_edit",
    "cs_delivery_quote", "cs_order_create", "cs_order_detail", "cs_order_place",
    "cs_order_cancel", "cs_order_fulfil", "cs_order_beam_link", "cs_order_slip_upload",
    "cs_order_reference_remove", "cs_order_reprint",
})
TAKE_ORDER_URL_NAMES = TAKE_ORDER_WRITE_URL_NAMES | frozenset({
    "cs_options", "cs_customer_lookup", "cs_order_tax_invoice",
})
# The Customer orders list and what is done from it: each order's summary, the
# logistics sheet, giving drivers, the Drivers page.
CS_LIST_WRITE_URL_NAMES = frozenset({
    "cs_orders_export_sheet", "cs_orders_assign_driver", "cs_driver_new", "cs_driver_edit",
})
CS_LIST_URL_NAMES = CS_LIST_WRITE_URL_NAMES | frozenset({
    "cs_orders", "cs_order_logistics_summary", "cs_drivers",
    # Reference photos linked from View summary (transfer slips are refused
    # in the view to anyone without the take-order page).
    "cs_order_slip_image",
})

CS_WRITE_URL_NAMES = frozenset({"logout"}) | TAKE_ORDER_WRITE_URL_NAMES | CS_LIST_WRITE_URL_NAMES
CS_URL_NAMES = CS_WRITE_URL_NAMES | TAKE_ORDER_URL_NAMES | CS_LIST_URL_NAMES | frozenset({
    "login", "app_css", "favicon", "apple_touch_icon", "product_image",
})

# What a "logistic" account may open: the Ninja delivery windows page and
# Delivery dates, which it may also save, plus the Customer orders list with
# everything done from it (summaries, the logistics sheet, drivers) — but not
# the take-order page (owner, 2026-12-15). No dashboard — "home" and
# "dashboard" send it to Ninja windows.
LOGISTIC_URL_NAMES = CS_LIST_URL_NAMES | frozenset({
    "login", "logout", "app_css", "favicon", "apple_touch_icon", "product_image",
    "ninja_windows",
    # Which days the kitchen delivers to each branch, and lead times.
    "production_delivery_dates",
    "cs_order_delivery_status",
})
LOGISTIC_WRITE_URL_NAMES = CS_LIST_WRITE_URL_NAMES | frozenset({
    "logout", "ninja_windows", "production_delivery_dates",
    # Where a delivery is on the road: logistics alone sets it (owner, 2026-12-15).
    "cs_order_delivery_status",
})

# role -> (pages it may open, pages it may also POST to)
LIMITED_ROLES = {
    "viewer": (VIEWER_URL_NAMES, frozenset({"logout"})),
    "packer": (PACKER_URL_NAMES, PACKER_WRITE_URL_NAMES),
    "logistic": (LOGISTIC_URL_NAMES, LOGISTIC_WRITE_URL_NAMES),
    "stock_supervisor": (STOCK_SUPERVISOR_URL_NAMES, STOCK_SUPERVISOR_WRITE_URL_NAMES),
    "cs": (CS_URL_NAMES, CS_WRITE_URL_NAMES),
}

# Pages every signed-in role may open and post to, whatever its allowlist:
# looking after your own sign-in is not a page any role should be kept from,
# and the PEAK receipt link in Grab / SilomPOS calendar events is for anyone
# with backoffice access (as it was for anyone with Shopster access).
EVERY_ROLE_URL_NAMES = frozenset({"change_password", "calendar_peak_receipt"})

# role -> where signing in (or opening the dashboard) lands, for a role that
# may not see the dashboard.
LANDING_URL_NAMES = {"logistic": "ninja_windows", "stock_supervisor": "production_request",
                     "cs": "cs_orders"}


def may_open(user, url_name, write=False):
    """Whether ``user`` may open (or, with ``write``, also post to) the
    backoffice page ``url_name`` — the same rule ViewerAccessMiddleware
    enforces, for templates to show only the links and buttons that work."""
    if url_name in EVERY_ROLE_URL_NAMES:
        return True
    limits = LIMITED_ROLES.get(getattr(user, "role", ""))
    if limits is None:
        return True
    pages, writable = limits
    return url_name in pages and (not write or url_name in writable)


class ViewerAccessMiddleware:
    """Keeps a ``role == "viewer"`` account to read-only reports, a
    ``role == "packer"`` account to the dashboard, Check stock and Packing, a
    ``role == "logistic"`` account to Ninja windows, Delivery dates and the
    Customer orders pages, a ``role == "cs"`` account to Customer orders, and a
    ``role == "stock_supervisor"`` account to Request production.

    Enforced here rather than per view because the backoffice has ~70 views
    that only say ``@login_required``; one gate in front of all of them can't
    be forgotten on the next one. A non-GET is refused unless the role may
    write to that page (a viewer only to sign out), so an allowlisted page
    can't be used to change anything else.

    Must come after ``StaffAuthMiddleware``. Only backoffice URLs are touched —
    the till API has its own token auth, and both roles are refused there at login.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = getattr(request, "resolver_match", None)
        if match is None or match.namespace != "backoffice":
            return None
        limits = LIMITED_ROLES.get(getattr(request.user, "role", ""))
        if limits is None:
            return None
        if match.url_name in EVERY_ROLE_URL_NAMES:
            return None
        pages, writable = limits
        read = request.method in ("GET", "HEAD")
        landing = LANDING_URL_NAMES.get(request.user.role)
        if landing and read and match.url_name in ("home", "dashboard"):
            from django.shortcuts import redirect
            return redirect(f"backoffice:{landing}")
        if match.url_name in pages and (read or match.url_name in writable):
            return None
        from .views import viewer_forbidden
        return viewer_forbidden(request)
