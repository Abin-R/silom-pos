"""Brave POS HTTP views.

Each endpoint pairs 1:1 with a route from the legacy FastAPI backend
(``../backend/server.py``) so the frontend doesn't change.  Routes still
TODO return 501 so we always have a clear "not ported yet" signal during
the migration.
"""
from __future__ import annotations

import base64
import io
import logging
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from django.conf import settings as django_settings
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone as djtz
from PIL import Image as PILImage
from rest_framework import status, viewsets
from rest_framework.decorators import api_view
from rest_framework.response import Response

from . import audit, crm, discounts, gateways, images, loyalty, permissions, sale_windows, selforder
from . import add_ons, dry_ice, inventory_history, stock_units, till_devices
from . import payment_types as payment_type_rules
from .customers import phone_search_digits
from .orders import create_order_from_items, retake_bill_stock, return_bill_stock
from .peak import flag_branch_day_for_reissue
from .gateways import GatewayConfigError, GatewayError, get_shop_settings
from .models import (
    Branch, BranchSession, Category, Customer, DiscountType, DrawerCategory,
    Order, OrderItem,
    ParkedOrder, Product, SelfOrder, Settings, Shift, ShiftMovement, Staff,
    StockMovement, StockDocument, StockDocumentImage, StockDocumentItem, StockOutReason, StockInReason,
    SuggestionOverride, SuggestionRule, TillBeamCharge,
    RESERVED_STOCK_TYPE_MESSAGE, is_reserved_stock_type,
)
from .serializers import (
    BranchSerializer,
    CategorySerializer, CustomerSerializer, DrawerCategorySerializer,
    OrderSerializer, ParkedOrderSerializer, ProductSerializer, SaleWindowSerializer,
    SettingsSerializer,
    ShiftSerializer, ShiftMovementSerializer, StockMovementSerializer,
    StockDocumentSerializer, StockOutReasonSerializer, StockInReasonSerializer,
    SuggestionOverrideSerializer,
)

logger = logging.getLogger("bravepos")


# ─── Session / branch context ────────────────────────────────────────────────
def get_session(request):
    """Look up the BranchSession for the caller's bearer token.

    Returns the session (with branch + staff prefetched) or ``None`` if the
    request has no token, an invalid token, or a token that has been replaced
    by a newer login on the same branch.  Touches ``last_seen_at`` on hit.
    """
    auth = request.headers.get('Authorization', '')
    if not auth.lower().startswith('bearer '):
        return None
    token = auth[7:].strip()
    if not token:
        return None
    try:
        sess = BranchSession.objects.select_related('staff', 'branch').get(token=token)
    except BranchSession.DoesNotExist:
        return None
    # A filtered update, not ``sess.save(update_fields=...)``: a logout or a
    # newer login on the same branch can delete this row between the read
    # above and this write, and ``save`` then raises DatabaseError — the till
    # saw a 500 where it should have seen the 401 (PYTHON-DJANGO-1A, 155
    # events, mostly from the tablets' pollers).  Zero rows touched means
    # exactly what DoesNotExist means.
    sess.last_seen_at = djtz.now()
    if not BranchSession.objects.filter(pk=sess.pk).update(last_seen_at=sess.last_seen_at):
        return None
    # Which tablet, on which app build and OTA — for the backoffice Devices
    # page.  Throttled and exception-proof; see bravepos/till_devices.py.
    till_devices.touch(request, sess)
    # Single choke point for POS API auth — tell the audit log who is acting
    # so writes made further down the view stack are attributed to this staff
    # member rather than landing as anonymous.
    audit.set_actor(sess.staff)
    return sess


def require_session(view):
    """Decorator: 401s if the caller has no valid BranchSession.

    On success, exposes the session as ``request.session_obj`` so the view can
    pull ``request.session_obj.branch`` / ``.staff`` without re-querying.
    """
    from functools import wraps

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        sess = get_session(request)
        if sess is None:
            return Response(
                {'detail': 'Session expired or replaced by another login.'},
                status=401,
            )
        request.session_obj = sess
        return view(request, *args, **kwargs)
    return wrapped


def require_admin(view):
    """Decorator: 401 if no session, 403 if session isn't an admin."""
    from functools import wraps

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        sess = get_session(request)
        if sess is None:
            return Response({'detail': 'Session expired.'}, status=401)
        if sess.staff.role != 'admin':
            return Response({'detail': 'Admin role required.'}, status=403)
        request.session_obj = sess
        return view(request, *args, **kwargs)
    return wrapped


def _branch_payload(branch):
    """The branch as the sign-in answers describe it to the till.  ``is_cs``
    tells the app it is on the CS team branch, whose till is read-only (see
    ``bravepos_api.middleware.CsTillReadOnlyMiddleware``)."""
    return {'id': str(branch.id), 'name': branch.name, 'is_cs': branch.is_cs}


def perm_denied(staff, key):
    """403 if ``staff`` lacks till permission ``key`` (see bravepos.permissions),
    else None. ``code`` lets the till tell this apart from other 403s."""
    if staff.can(key):
        return None
    return Response({
        'detail': f"You don't have permission to {permissions.LABELS[key].lower()}.",
        'code': 'perm_denied',
        'permission': key,
    }, status=403)


class _Unauthenticated(Exception):
    """Raised by BranchScopedMixin.initial when no valid session exists.
    Mapped to a 401 by the ViewSet's ``handle_exception`` override below."""


class _PermissionMissing(Exception):
    """Raised by TillPermissionMixin.initial; mapped to ``perm_denied``."""

    def __init__(self, staff, key):
        super().__init__(key)
        self.staff, self.key = staff, key


class SessionRequiredMixin:
    """ViewSet mixin: 401s unless the caller holds a valid BranchSession, and
    hands the view ``request.session_obj``.

    Says nothing about *what* that session may see.  Most resources are the
    one branch's own (its products, its shifts) and want
    :class:`BranchScopedMixin` below; the customer book is shop-wide and wants
    only this.
    """

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        sess = get_session(request)
        if sess is None:
            raise _Unauthenticated()
        request.session_obj = sess

    def handle_exception(self, exc):
        if isinstance(exc, _Unauthenticated):
            return Response(
                {'detail': 'Session expired or replaced by another login.'},
                status=401,
            )
        if isinstance(exc, _PermissionMissing):
            return perm_denied(exc.staff, exc.key)
        return super().handle_exception(exc)


class BranchScopedMixin(SessionRequiredMixin):
    """ViewSet mixin: scopes the queryset to the caller's branch and stamps
    ``branch`` on every create/update.  Returns 401 if there is no valid session.
    """
    branch_field = 'branch'

    def get_queryset(self):
        qs = super().get_queryset()
        sess = getattr(self.request, 'session_obj', None)
        if sess is None:
            return qs.none()
        return qs.filter(**{self.branch_field: sess.branch})

    def perform_create(self, serializer):
        sess = self.request.session_obj
        serializer.save(**{self.branch_field: sess.branch})


class TillPermissionMixin:
    """ViewSet mixin: ``write_actions`` need till permission ``write_permission``;
    reads stay open to any session. List it before the session mixin so the
    session is resolved first."""
    write_permission = None
    write_actions = ('create', 'update', 'partial_update', 'destroy')

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        staff = request.session_obj.staff
        if self.action in self.write_actions and not staff.can(self.write_permission):
            raise _PermissionMissing(staff, self.write_permission)


# ─── Healthcheck ─────────────────────────────────────────────────────────────
@api_view(['GET'])
def api_root(_request):
    return Response({'service': 'bravepos', 'status': 'ok'})


@api_view(['GET'])
def app_config(_request):
    """Public: what a till needs to know before anyone signs in.

    The forced store update (frontend lib/storeUpdate.ts) runs on the PIN
    screen, where a till may hold no session, so this needs no auth. It only
    reveals whether forced updates are on. A till asks only after the store
    has reported a newer build, so a normal day sends no requests here.
    """
    row = Settings.objects.filter(id='shop').only('force_app_update').first()
    return Response({'force_app_update': row.force_app_update if row else True})


# ─── Auth (email + password, branch-scoped session) ──────────────────────────
# How long a till session can be silent before another tablet may take it
# over (see _open_session). Signed-in tills call the API every minute.
SESSION_ABANDONED_AFTER = timedelta(minutes=5)


def _open_session(staff, branch, request):
    """Start ``staff``'s session, or refuse because they hold one elsewhere.

    One active session per staff account: a second tablet is refused with
    "already signed in at X". The exception is the *same* tablet. Its logout
    is fire-and-forget (frontend lib/appLock): if that call fails — wifi still
    waking, tablet offline — the app forgets its token but the row stays, and
    without this the account is locked out of its own till. So a session
    opened on the device asking now is replaced rather than counted against
    it.

    A session that has gone quiet is replaced too. The device id lives in
    app storage, so uninstalling the app wipes it and the reinstalled app
    looks like a second tablet. The same happens when a tablet dies, is lost
    or goes for repair. A signed-in till calls the API at least once a minute
    (the refund-due poll, frontend lib/refundDue), so a session silent for
    SESSION_ABANDONED_AFTER belongs to a tablet that is off or gone. If that
    tablet comes back, its next call gets a 401 and it shows the PIN pad.
    Returns ``(session, None)`` or ``(None, 409 response)``.
    """
    device_id = str((request.data or {}).get('device_id') or '').strip()[:64]
    held = BranchSession.objects.select_related('branch').filter(staff=staff)
    if device_id:
        held.filter(device_id=device_id).delete()
    now = djtz.now()
    stale_before = now - SESSION_ABANDONED_AFTER
    for old in held.filter(last_seen_at__lt=stale_before):
        # Audited by hand: BranchSession is in audit.NEVER (see
        # backoffice.views._end_till_sessions).
        if BranchSession.objects.filter(pk=old.pk).delete()[0]:
            audit.record(
                'logout',
                model='BranchSession',
                object_id=str(old.id),
                object_label=f'{staff.name} at {old.branch.name}',
                branch_id=old.branch_id,
                note=(
                    f'replaced by a sign-in at {branch.name}: silent since '
                    f'{djtz.localtime(old.last_seen_at):%Y-%m-%d %H:%M}'
                ),
                actor=staff,
            )
    existing = held.first()
    if existing:
        wait = existing.last_seen_at + SESSION_ABANDONED_AFTER - now
        minutes = max(1, -(-int(wait.total_seconds()) // 60))
        return None, Response({
            'detail': (
                f'This account is already signed in at '
                f'{existing.branch.name}. Sign out there first. If that '
                f'tablet is off or the app was reinstalled, try again in '
                f'{minutes} min.'
            ),
            'code': 'user_already_signed_in',
            'occupied_branch': existing.branch.name,
        }, status=409)
    sess = BranchSession.objects.create(
        branch=branch, staff=staff, token=BranchSession.new_token(),
        device_id=device_id,
    )
    return sess, None


@api_view(['POST'])
def auth_login(request):
    """Body: { email, password, branch_id, device_id? }.

    Branch-scoped login. Refused if this account is signed in on another
    device (see _open_session).
    Returns: { token, staff: { id, name, role, email } }
    """
    email = (request.data or {}).get('email', '').strip().lower()
    password = (request.data or {}).get('password', '')
    branch_id = (request.data or {}).get('branch_id')

    if not email or not password:
        return Response({'detail': 'Email and password are required.'}, status=400)
    if not branch_id:
        return Response({'detail': 'Branch is required.'}, status=400)

    try:
        staff = Staff.objects.get(email=email, active=True)
    except Staff.DoesNotExist:
        return Response({'detail': 'Invalid credentials.'}, status=401)

    if not staff.check_password(password):
        return Response({'detail': 'Invalid credentials.'}, status=401)

    try:
        branch = Branch.objects.on_till().get(id=branch_id)
    except Branch.DoesNotExist:
        return Response({'detail': 'Branch not found.'}, status=404)

    # Cashiers must be explicitly assigned to the branch; admins can log into
    # any branch (so they don't get locked out of branch management).
    # Viewers, packers, logistics and stock supervisors are backoffice-only
    # logins; they never open a till.
    if staff.role in Staff.BACKOFFICE_ONLY_ROLES:
        return Response({'detail': 'This account can only be used in the backoffice.'}, status=403)
    if staff.role != 'admin' and not staff.branches.filter(id=branch.id).exists():
        return Response({'detail': 'This account is not allowed at this branch.'}, status=403)

    sess, refused = _open_session(staff, branch, request)
    if refused:
        return refused

    return Response({
        'token': sess.token,
        'staff': {
            'id': str(staff.id),
            'email': staff.email,
            'name': staff.name,
            'role': staff.role,
            'permissions': staff.effective_permissions(),
        },
        'branch': _branch_payload(branch),
        # legacy shape so older frontend code keeps working
        'role': staff.role,
        'name': staff.name,
    })


@api_view(['POST'])
def auth_switch_branch(request):
    """Body: { branch_id }.  Admin-only: swap the caller's session to a
    different branch without re-entering email/password.

    Returns the same shape as ``auth_login`` so the frontend can persist it
    identically (token + staff + branch).
    """
    sess = get_session(request)
    if sess is None:
        return Response({'detail': 'Session expired.'}, status=401)
    if sess.staff.role != 'admin':
        return Response({'detail': 'Admin role required to switch branches.'}, status=403)

    branch_id = (request.data or {}).get('branch_id')
    if not branch_id:
        return Response({'detail': 'Branch is required.'}, status=400)
    try:
        branch = Branch.objects.on_till().get(id=branch_id)
    except Branch.DoesNotExist:
        return Response({'detail': 'Branch not found.'}, status=404)

    if str(branch.id) == str(sess.branch.id):
        # No-op: already on this branch.  Return current session so the client
        # doesn't have to special-case it.
        return Response({
            'token': sess.token,
            'staff': {'id': str(sess.staff.id), 'email': sess.staff.email,
                      'name': sess.staff.name, 'role': sess.staff.role,
                      'permissions': sess.staff.effective_permissions()},
            'branch': _branch_payload(branch),
        })

    staff = sess.staff
    # Drop only our own current session (this admin can't hold two), then
    # create a new one bound to the target branch. Other staff already signed
    # in to that branch are left alone.
    sess.delete()
    new_sess = BranchSession.objects.create(
        branch=branch, staff=staff, token=BranchSession.new_token(),
    )
    return Response({
        'token': new_sess.token,
        'staff': {'id': str(staff.id), 'email': staff.email,
                  'name': staff.name, 'role': staff.role,
                  'permissions': staff.effective_permissions()},
        'branch': _branch_payload(branch),
    })


@api_view(['POST'])
def auth_logout(request):
    """Deletes the caller's session.  Idempotent.

    Token is read from the ``Authorization: Bearer <token>`` header (preferred)
    or, for legacy callers, from the JSON body's ``token`` field.
    """
    auth = request.headers.get('Authorization', '')
    token = auth[7:].strip() if auth.lower().startswith('bearer ') else ''
    if not token:
        token = (request.data or {}).get('token', '') or ''
    if token:
        BranchSession.objects.filter(token=token).delete()
    return Response({'ok': True})


@api_view(['GET'])
def auth_me(request):
    """Returns the current authenticated staff (validates the bearer token)."""
    auth = request.headers.get('Authorization', '')
    token = auth[7:] if auth.lower().startswith('bearer ') else ''
    if not token:
        return Response({'detail': 'Not authenticated.'}, status=401)
    try:
        sess = BranchSession.objects.select_related('staff', 'branch').get(token=token)
    except BranchSession.DoesNotExist:
        return Response({'detail': 'Session expired or replaced by another login.'}, status=401)
    sess.save(update_fields=['last_seen_at'])
    return Response({
        'staff': {
            'id': str(sess.staff.id),
            'email': sess.staff.email,
            'name': sess.staff.name,
            'role': sess.staff.role,
            'permissions': sess.staff.effective_permissions(),
        },
        'branch': _branch_payload(sess.branch),
    })


# Legacy PIN endpoint — kept so existing installed APKs keep working until
# the new login UI is deployed.  Will be removed once everyone migrated.
@api_view(['POST'])
def verify_pin(request):
    pin = (request.data or {}).get('pin', '')
    if pin == '1234':
        return Response({'role': 'admin', 'name': 'Admin'})
    if pin == '0000':
        return Response({'role': 'cashier', 'name': 'Cashier'})
    return Response({'detail': 'Invalid PIN'}, status=status.HTTP_401_UNAUTHORIZED)


# ─── PIN-pad login (new flow) ────────────────────────────────────────────────
@api_view(['GET'])
def auth_branch_users(request):
    """List the staff who can sign in at a given branch.

    Query: ?branch_id=<uuid>. Returns the admins and cashiers assigned to
    that branch (every branch gets its own Admin + Cashier on creation —
    see bravepos.staff_provisioning). Unauthenticated, since the PIN-pad
    screen needs this before any session exists.
    """
    branch_id = request.query_params.get('branch_id')
    if not branch_id:
        return Response({'detail': 'branch_id is required.'}, status=400)
    try:
        branch = Branch.objects.on_till().get(id=branch_id)
    except (Branch.DoesNotExist, ValueError):
        return Response({'detail': 'Branch not found.'}, status=404)

    admins = Staff.objects.filter(role='admin', active=True, branches=branch).order_by('name')
    cashiers = Staff.objects.filter(role='cashier', active=True, branches=branch).order_by('name')
    users = [
        {'id': str(s.id), 'name': s.name, 'role': s.role}
        for s in list(admins) + list(cashiers)
    ]
    return Response({'branch': {'id': str(branch.id), 'name': branch.name}, 'users': users})


@api_view(['POST'])
def auth_pin_login(request):
    """Body: { branch_id, staff_id, pin, device_id? }.

    PIN-pad equivalent of /auth/login. Same session semantics: multiple staff
    may be signed in to one branch at once, but a single staff account holds
    one active session (see _open_session).
    """
    branch_id = (request.data or {}).get('branch_id')
    staff_id = (request.data or {}).get('staff_id')
    pin = (request.data or {}).get('pin', '')

    if not branch_id or not staff_id or not pin:
        return Response({'detail': 'branch_id, staff_id, and pin are required.'}, status=400)

    try:
        staff = Staff.objects.get(id=staff_id, active=True)
    except (Staff.DoesNotExist, ValueError):
        return Response({'detail': 'Invalid credentials.'}, status=401)

    if not staff.check_pin(pin):
        return Response({'detail': 'Invalid PIN.'}, status=401)

    try:
        branch = Branch.objects.on_till().get(id=branch_id)
    except (Branch.DoesNotExist, ValueError):
        return Response({'detail': 'Branch not found.'}, status=404)

    # Viewers, packers, logistics and stock supervisors are backoffice-only
    # logins; they never open a till.
    if staff.role in Staff.BACKOFFICE_ONLY_ROLES:
        return Response({'detail': 'This account can only be used in the backoffice.'}, status=403)
    if staff.role != 'admin' and not staff.branches.filter(id=branch.id).exists():
        return Response({'detail': 'This account is not allowed at this branch.'}, status=403)

    sess, refused = _open_session(staff, branch, request)
    if refused:
        return refused
    return Response({
        'token': sess.token,
        'staff': {
            'id': str(staff.id),
            'email': staff.email,
            'name': staff.name,
            'role': staff.role,
            'permissions': staff.effective_permissions(),
        },
        'branch': _branch_payload(branch),
        'role': staff.role,
        'name': staff.name,
    })


# ─── ViewSets — basic CRUD ───────────────────────────────────────────────────
class CategoryViewSet(BranchScopedMixin, viewsets.ModelViewSet):
    queryset = Category.objects.all()
    serializer_class = CategorySerializer


class ProductViewSet(TillPermissionMixin, BranchScopedMixin, viewsets.ModelViewSet):
    """Products, as a till sees them: read, and mark favourites.

    Adding, editing and deleting products is the backoffice's alone since a
    product became one name across every branch: adding one creates it at
    every branch and renaming one renames it everywhere, and both ask the admin
    first.  The till cannot ask, so it is refused here — which also covers the
    builds already installed, whose Add and Edit buttons still show and get
    this message back.  The favourite star stays: it changes nothing but this
    branch's Sale screen.
    """
    queryset = Product.objects.all()
    serializer_class = ProductSerializer
    write_permission = 'manage_products'

    BACKOFFICE_ONLY = 'Products are added and edited in the backoffice.'
    TILL_WRITABLE = {'is_favorite'}

    def _refused(self):
        return Response({'detail': self.BACKOFFICE_ONLY}, status=403)

    def get_serializer_context(self):
        # Small photos: the Sale screen waits for this whole list
        # (images.thumbnail).  The till only reads photos, never saves them.
        context = super().get_serializer_context()
        context['till_thumbnails'] = True
        sess = getattr(self.request, 'session_obj', None)
        context['buy_units_enabled'] = dry_ice.enabled_for(sess.branch if sess else None)
        return context

    def create(self, request, *args, **kwargs):
        return self._refused()

    def destroy(self, request, *args, **kwargs):
        return self._refused()

    def update(self, request, *args, **kwargs):
        sent = set(request.data.keys()) if hasattr(request.data, 'keys') else set()
        if not sent or not sent <= self.TILL_WRITABLE:
            return self._refused()
        kwargs['partial'] = True
        return super().update(request, *args, **kwargs)

    def get_queryset(self):
        qs = super().get_queryset().select_related('unit')
        sess = getattr(self.request, 'session_obj', None)
        if dry_ice.enabled_for(sess.branch if sess else None):
            qs = qs.prefetch_related('stock_units__unit')
        category_id = self.request.query_params.get('category_id')
        active = self.request.query_params.get('active')
        if category_id:
            qs = qs.filter(category_id=category_id)
        if active in ('true', 'false'):
            qs = qs.filter(active=(active == 'true'))
        elif self.action == 'list':
            # Listings hide removed products unless asked otherwise.
            #
            # The default used to be "everything", and the till was the one
            # caller that never passed a filter — so a product taken off sale
            # in the backoffice stayed on the cashier's Sale screen while it
            # had already vanished from the self-order menu and the catalogue.
            # Fixing it here rather than in the app fixes every till at once,
            # including builds that are already installed and will not be
            # updated for a while.
            #
            # Only `list` is narrowed: retrieve and update still resolve any
            # row by id, so a removed product can still be read and restored.
            qs = qs.filter(active=True)
        return qs


# Shopster only ever feeds this one shop.  Matched by name, case-insensitive,
# because branch ids differ between prod and every local/test database.
SHOPSTER_BRANCH_NAME = 'BIO HOUSE'


def _shopster_image(value):
    """The ``image`` field as an ``image_url`` value, or None if unusable.

    Takes a hosted http(s) URL (stored as-is), a ``data:`` URI, or bare
    base64.  Bare base64 has no MIME type, so Pillow reads the format off the
    bytes.  Unlike the till's fields, junk is a 400 here rather than a quiet
    blank: the caller is a program, and a product that silently lost its
    picture is worse than an error it can log.
    """
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value.startswith(('http://', 'https://')):
        return value
    if not images.is_data_uri(value):
        try:
            raw = base64.b64decode(value, validate=True)
            fmt = PILImage.open(io.BytesIO(raw)).format
        except Exception:
            return None
        if not fmt:
            return None
        value = f'data:image/{fmt.lower()};base64,{value}'
    return images.normalize(value) or None


@api_view(['POST'])
def shopster_create_product(request):
    """Create a BIO HOUSE product from Shopster.

    No session, no key, and no branch in the body: every product lands at
    ``SHOPSTER_BRANCH_NAME``.  The category is named by ``category_id`` or
    ``category`` (a name within BIO HOUSE).  A category name that matches
    nothing is a 400, not a new category: a typo from outside should not grow
    the till's category bar.

    ``image`` takes a hosted URL, a data URI or bare base64 and lands in
    ``image_url``.  ``sale_windows`` is a list of ``{launch_date,
    discontinue_date}`` periods (ISO dates, either end may be null), applied
    the moment the product exists — one whose first launch is still ahead is
    created off sale and comes on by itself on that date.  Every other field
    is the till's own product payload, validated by the same serializer, so
    the image cap and field rules hold here too.
    """
    data = dict(request.data or {})

    branch = Branch.objects.filter(name__iexact=SHOPSTER_BRANCH_NAME).first()
    if branch is None:
        logger.error('shopster_create_product: no branch named %r', SHOPSTER_BRANCH_NAME)
        return Response({'detail': f'Branch {SHOPSTER_BRANCH_NAME} is not set up.'}, status=503)

    category_name = (data.pop('category', None) or '').strip()
    if data.get('category_id'):
        try:
            Category.objects.get(id=data['category_id'], branch=branch)
        except (Category.DoesNotExist, DjangoValidationError, ValueError):
            return Response({'detail': 'Category not found in this branch.'}, status=400)
    elif category_name:
        cat = Category.objects.filter(branch=branch, name__iexact=category_name).first()
        if cat is None:
            return Response({'detail': f'Category "{category_name}" not found in this branch.'}, status=400)
        data['category_id'] = cat.id

    if data.get('image'):
        image = _shopster_image(data.pop('image'))
        if image is None:
            return Response({'image': ['Not a valid image URL, data URI or base64 image.']}, status=400)
        data['image_url'] = image
    data.pop('image', None)

    windows = SaleWindowSerializer(data=data.pop('sale_windows', None) or [], many=True)
    if not windows.is_valid():
        return Response({'sale_windows': windows.errors}, status=400)

    # The id is ours to mint; an outside id would collide or overwrite.
    data.pop('id', None)
    serializer = ProductSerializer(
        data=data, context={'branch': branch, 'require_barcode': True})
    serializer.is_valid(raise_exception=True)
    with transaction.atomic():
        product = serializer.save(branch=branch)
        sale_windows.replace(product, [
            (w.get('launch_date'), w.get('discontinue_date'))
            for w in windows.validated_data
        ])
        sale_windows.apply(product)
    body = ProductSerializer(product).data
    body['sale_windows'] = SaleWindowSerializer(product.sale_windows.all(), many=True).data
    return Response(body, status=201)


class CustomerViewSet(TillPermissionMixin, SessionRequiredMixin, viewsets.ModelViewSet):
    """The customer book is shop-wide.

    Deliberately *not* ``BranchScopedMixin``.  A regular who registered at
    EmQuartier and walks into Silom is one person with one history and one
    loyalty membership, so every till reads and writes one list; scoping the
    book per branch made them two strangers who each knew half the story.

    ``Customer.branch`` survives as provenance only — the branch that first
    registered them, shown as "Home branch" in the back office — and filters
    nothing.
    """
    queryset = Customer.objects.all()
    serializer_class = CustomerSerializer
    # Registering a customer at checkout is part of making a sale, so create
    # stays open; changing or removing an existing one is the permission.
    write_permission = 'manage_customers'
    write_actions = ('update', 'partial_update', 'destroy')

    # A caller that asks for a page without saying how big gets this many, and
    # cannot ask for more than MAX in one go.  Going shop-wide multiplied the
    # unpaged response by the number of branches, and it was already the whole
    # book: the picker only ever shows a screenful, so it should only ever
    # fetch a screenful and let ``?q=`` reach the rest.
    DEFAULT_LIMIT = 200
    MAX_LIMIT = 1000

    def get_queryset(self):
        qs = super().get_queryset()
        if self.action != 'list':
            # retrieve/update/destroy resolve any row by id.  Filtering — let
            # alone slicing — would break them.
            return qs

        q = (self.request.query_params.get('q') or '').strip()
        if q:
            # Searched server-side because the client can no longer be assumed
            # to hold the whole book.  Matches the same fields the app used to
            # filter on in memory, plus last_name.
            match = Q(name__icontains=q) | Q(last_name__icontains=q)
            digits = phone_search_digits(q)
            if digits:
                # ``phone__contains=digits`` is the one that spans formats: it
                # finds a number stored as +66644184887 when the cashier typed
                # 0644184887.  The raw form stays in the OR for rows typed by
                # hand with separators, which the digit key would miss.
                match |= Q(phone__contains=digits) | Q(phone__icontains=q)
            qs = qs.filter(match)

        limit = self.request.query_params.get('limit')
        if limit is None:
            # No page asked for, no page imposed.  Tills already installed
            # predate paging and read the response as a plain array of the
            # whole book; capping the default would silently hide customers
            # from every build that will not be updated for a while.
            return qs
        try:
            limit = min(max(int(limit), 1), self.MAX_LIMIT)
        except (TypeError, ValueError):
            limit = self.DEFAULT_LIMIT
        try:
            offset = max(int(self.request.query_params.get('offset') or 0), 0)
        except (TypeError, ValueError):
            offset = 0
        # Name is not unique, so without a tiebreak two pages of the same book
        # could repeat a customer and skip another.
        return qs.order_by('name', 'id')[offset:offset + limit]

    def perform_create(self, serializer):
        # Stamp the home branch on the way in; never scope reads by it.
        serializer.save(branch=self.request.session_obj.branch)


class DrawerCategoryViewSet(BranchScopedMixin, viewsets.ModelViewSet):
    """Paid In / Paid Out reason codes, branch-scoped + admin-editable.

    Filter to one side with ``?type=paid_in`` / ``?type=paid_out``; the Drawer
    picker passes ``?active=true`` to hide deactivated rows from cashiers.
    """
    queryset = DrawerCategory.objects.all()
    serializer_class = DrawerCategorySerializer

    def get_queryset(self):
        qs = super().get_queryset()
        type_ = self.request.query_params.get('type')
        active = self.request.query_params.get('active')
        if type_ in ('paid_in', 'paid_out'):
            qs = qs.filter(type=type_)
        if active in ('true', 'false'):
            qs = qs.filter(active=(active == 'true'))
        return qs


class StockOutReasonViewSet(BranchScopedMixin, viewsets.ModelViewSet):
    """Stock-out reason codes, branch-scoped + admin-editable.

    The Stock-Out document form passes ``?active=true`` so a deactivated
    reason disappears from the picker without breaking the documents that
    already recorded it — those snapshot the name onto ``StockDocument.reason``.
    """
    queryset = StockOutReason.objects.all()
    serializer_class = StockOutReasonSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        active = self.request.query_params.get('active')
        if active in ('true', 'false'):
            qs = qs.filter(active=(active == 'true'))
        return qs


class StockInReasonViewSet(TillPermissionMixin, BranchScopedMixin, viewsets.ModelViewSet):
    """Stock-in types for the session branch; inventory permission gates writes."""
    queryset = StockInReason.objects.all()
    serializer_class = StockInReasonSerializer
    write_permission = 'manage_inventory'

    def get_queryset(self):
        qs = super().get_queryset()
        active = self.request.query_params.get('active')
        if active in ('true', 'false'):
            qs = qs.filter(active=(active == 'true'))
        return qs


@api_view(['GET'])
@require_session
def discount_types(request):
    """The discount presets this till's dropdown offers, and whether to use them.

    ``enabled`` is the branch's ``discount_types_enabled``.  When it is False
    the list is empty and the till keeps its plain ฿/% discount box, so a
    branch outside the rollout behaves exactly as it did before.

    ``product_ids`` is empty for a preset that applies to every product.  For
    a category preset it is the category's products *as of this request* —
    the till only understands a product list, and resolving it here is what
    covers a product added to the category after the preset was made.
    ``category_ids`` rides along for a till that wants to match on it itself.

    Combination and free-item discounts are sent only to a till that asks with
    ``?v=2``.  An older till reads every row as "percent, else baht off", so it
    would offer a free item as ฿0 off and a combination as a one-product
    discount — leaving them out is what keeps it correct.  "Apply
    automatically" free items go only to ``?v=4`` (see ``preset_feed``).

    ``free_on_slip``: print the bill's free items on the slip — dry-ice
    branches only, and False with discount types off, like everything else
    this answers.
    """
    branch = request.session_obj.branch
    if branch is None or not branch.discount_types_enabled:
        return Response({'enabled': False, 'discount_types': [], 'free_on_slip': False})
    return Response({
        'enabled': True,
        'discount_types': discounts.preset_feed(branch, request.query_params.get('v')),
        'free_on_slip': dry_ice.enabled_for(branch),
    })


@api_view(['GET'])
@require_session
def payment_types(request):
    """The Custom Pay options for this till's branch, in display order.

    Hidden types are left out.  The till asks each time Checkout opens, so a
    change in the backoffice reaches it on the next sale.
    """
    return Response({
        'payment_types': payment_type_rules.feed(request.session_obj.branch),
    })


@api_view(['GET'])
@require_session
def add_on_categories(request):
    """This till's branch's add-on categories, each with its add-ons and the
    products it is linked to.  The till loads it with the catalogue and asks
    for a pick when a linked product is tapped."""
    return Response({
        'add_on_categories': add_ons.till_feed(request.session_obj.branch),
    })


class BranchViewSet(viewsets.ModelViewSet):
    """Branches (physical shop locations).

    Reads are unauthenticated so the login screen can populate the branch
    dropdown.  Mutations need the "manage_settings" till permission.
    """
    queryset = Branch.objects.all()
    serializer_class = BranchSerializer

    def get_queryset(self):
        # BranchSerializer.cashier_email reads each branch's cashiers; fetch
        # them for the whole list in one query (PYTHON-DJANGO-1G).
        qs = super().get_queryset().prefetch_related(Prefetch(
            'staff',
            queryset=Staff.objects.filter(role='cashier').order_by('created_at'),
            to_attr='cashiers_by_age',
        ))
        if self.request.query_params.get('active') == 'true':
            # The till's feed (sign-in screen + Settings → Branch): till login
            # on and today inside the branch's open/close dates.
            qs = qs.on_till()
        return qs

    def _require_settings_perm(self):
        sess = get_session(self.request)
        if sess is None:
            from rest_framework.exceptions import NotAuthenticated
            raise NotAuthenticated('Session required.')
        if not sess.staff.can('manage_settings'):
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("You don't have permission to manage settings.")

    def create(self, request, *args, **kwargs):
        """Admin-only branch create.

        Accepts two optional fields, ``cashier_email`` + ``cashier_password``.
        When both are present, a Staff(role=cashier) is created in the same
        transaction and attached to the new branch.  Either both must be
        provided or both omitted.
        """
        self._require_settings_perm()
        data = request.data or {}
        cashier_email = (data.get('cashier_email') or '').strip().lower()
        cashier_password = data.get('cashier_password') or ''

        if bool(cashier_email) != bool(cashier_password):
            return Response(
                {'detail': 'Cashier email and password must both be provided, or both omitted.'},
                status=400,
            )

        if cashier_email and Staff.objects.filter(email=cashier_email).exists():
            return Response(
                {'detail': f'A staff account with email "{cashier_email}" already exists.'},
                status=400,
            )

        # Strip the cashier fields from the payload before DRF serializes the
        # Branch — the BranchSerializer doesn't know about them and DRF will
        # 400 on unknown fields in strict mode.
        clean = {k: v for k, v in data.items() if k not in ('cashier_email', 'cashier_password')}
        serializer = self.get_serializer(data=clean)
        serializer.is_valid(raise_exception=True)

        with transaction.atomic():
            self.perform_create(serializer)
            branch = serializer.instance
            if cashier_email:
                staff = Staff(
                    email=cashier_email,
                    name=f'{branch.name} Cashier',
                    role='cashier',
                )
                staff.set_password(cashier_password)
                staff.save()
                staff.branches.add(branch)

        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def update(self, request, *args, **kwargs):
        self._require_settings_perm()
        return self._update_with_cashier(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._require_settings_perm()
        return self._update_with_cashier(request, *args, partial=True, **kwargs)

    def _update_with_cashier(self, request, *args, **kwargs):
        """Branch update + optional cashier email/password change.

        - ``cashier_email`` (string): rename the branch's primary cashier.
        - ``cashier_password`` (string): reset that cashier's password.
        - If no cashier exists yet, both fields together create one.
        - Duplicate-email guard mirrors the create path.
        """
        partial = kwargs.pop('partial', False)
        data = dict(request.data or {})
        new_email = (data.pop('cashier_email', None) or '').strip().lower() or None
        new_password = data.pop('cashier_password', None) or None

        instance = self.get_object()

        # Validate the branch fields first (matches default DRF flow).
        serializer = self.get_serializer(instance, data=data, partial=partial)
        serializer.is_valid(raise_exception=True)

        cashier = instance.staff.filter(role='cashier').order_by('created_at').first()

        # Email-change collision check
        if new_email and (not cashier or cashier.email != new_email):
            if Staff.objects.filter(email=new_email).exclude(id=getattr(cashier, 'id', None)).exists():
                return Response(
                    {'detail': f'A staff account with email "{new_email}" already exists.'},
                    status=400,
                )

        with transaction.atomic():
            self.perform_update(serializer)

            if cashier:
                changed = False
                if new_email and new_email != cashier.email:
                    cashier.email = new_email
                    changed = True
                if new_password:
                    cashier.set_password(new_password)
                    changed = True
                if changed:
                    cashier.save()
            elif new_email or new_password:
                # No existing cashier — need both to create one.
                if not (new_email and new_password):
                    return Response(
                        {'detail': 'To add a cashier, provide both email and password.'},
                        status=400,
                    )
                staff = Staff(email=new_email, name=f'{instance.name} Cashier', role='cashier')
                staff.set_password(new_password)
                staff.save()
                staff.branches.add(instance)

        if getattr(instance, '_prefetched_objects_cache', None):
            instance._prefetched_objects_cache = {}
        # The to_attr prefetch isn't in that cache; drop it so a renamed or
        # newly-created cashier shows up in the response.
        instance.__dict__.pop('cashiers_by_age', None)

        return Response(self.get_serializer(instance).data)

    def destroy(self, request, *args, **kwargs):
        self._require_settings_perm()
        return super().destroy(request, *args, **kwargs)


# ─── Settings — singleton, GET + PUT only ────────────────────────────────────
# The Settings singleton accessor now lives in gateways.py (the payment layer
# needs it for credentials + fee rates, and importing it back from views would
# be circular).  Kept under the old name so the ~20 call sites below don't churn.
_get_or_create_settings = get_shop_settings


def _strip_payment_fields(data: dict) -> dict:
    """Remove payment config from anything crossing the POS API.

    Payment credentials are backoffice-only.  The app used to read and write
    them on this endpoint (Settings → Payment), but that screen is gone: a POS
    session is a tablet on a shop counter, and it has no business either
    learning the merchant account or being able to change where money lands.

    Stripping rather than masking, on both directions, so an older app build
    still in the field can neither read a key nor write one back — its stale
    copy of the payment fields is simply ignored.
    """
    for field in gateways.PAYMENT_FIELDS:
        data.pop(field, None)
    return data


@api_view(['GET', 'PUT'])
@require_session
def settings_view(request):
    obj = _get_or_create_settings()
    if request.method == 'GET':
        return Response(_strip_payment_fields(dict(SettingsSerializer(obj).data)))

    ser = SettingsSerializer(obj, data=_strip_payment_fields(dict(request.data)), partial=True)
    ser.is_valid(raise_exception=True)
    saved = ser.save()
    return Response(_strip_payment_fields(dict(SettingsSerializer(saved).data)))


# ─── CRM loyalty ─────────────────────────────────────────────────────────────
# The till never talks to the CRM directly.  ``CRM_API_KEY`` grants read and
# write on every member and every branch, and this repo — and the APK built
# from it — are public, so the key stays on the server and the app asks us.


def _reward_ids(raw) -> list[int]:
    """The voucher ids a cashier ticked, from an untrusted request body.

    Anything that is not a list of whole numbers is thrown away rather than
    passed on: the CRM refuses a bare ``"12"`` outright, and a bad id inside a
    good list is dropped there *silently*, so a mangled value would look to the
    cashier exactly like a reward that quietly failed to apply.  The CRM
    re-filters what it is given against the member and the voucher state
    anyway, so this list is a request, never an authorisation.
    """
    if not isinstance(raw, list):
        return []
    ids: list[int] = []
    for item in raw:
        try:
            ids.append(int(item))
        except (TypeError, ValueError):
            continue
    return ids


@api_view(['POST'])
@require_session
def crm_member(request):
    """The loyalty panel for a customer the cashier has just picked.

    Read-only: a customer the CRM has never seen is answered ``member: null,
    not_member: true`` and is not signed up (2026-12-01).  Still a POST so
    older tills keep working.

    ``{"enabled": false}`` is the ordinary answer for a branch outside the
    rollout or a customer with no phone number, and the till draws nothing for
    it.  A CRM that is down is a 502 instead — the cashier can retry that,
    whereas a silent empty panel would read as "this customer has no rewards"
    and the customer would be sent away without them.
    """
    branch = request.session_obj.branch
    if not loyalty.enabled_for(branch):
        return Response({'enabled': False, 'reason': 'branch'})

    # Shop-wide, like the book itself: any till may look up any customer, so a
    # member signed up at one branch can redeem at another.  A malformed id is
    # a 404 rather than the ValidationError-turned-500 that a bare filter on a
    # bad UUID would raise.
    try:
        customer = Customer.objects.get(
            id=(request.data or {}).get('customer_id'))
    except (Customer.DoesNotExist, DjangoValidationError, ValueError, TypeError):
        return Response({'detail': 'No such customer.'},
                        status=status.HTTP_404_NOT_FOUND)
    try:
        return Response(loyalty.member_for_customer(branch, customer))
    except crm.CrmError as exc:
        return Response({'enabled': True, 'error': str(exc)},
                        status=status.HTTP_502_BAD_GATEWAY)


@api_view(['GET'])
@require_session
def crm_members(request):
    """CRM members for the till's customer picker (2026-12).

    ``?q=`` is part of a name or a phone number; empty lists the most recent
    visitors.  ``{"enabled": false}`` for a branch outside the loyalty rollout
    — the till then falls back to its own customer book, read-only.  A CRM
    that is down is a 502 with the reason, so the picker can say so rather
    than show an empty list that reads as "no such member".
    """
    branch = request.session_obj.branch
    if not loyalty.enabled_for(branch):
        return Response({'enabled': False, 'members': []})
    try:
        rows = crm.search_members(request.query_params.get('q', ''))
    except crm.CrmError as exc:
        return Response({'enabled': True, 'error': str(exc), 'members': []},
                        status=status.HTTP_502_BAD_GATEWAY)
    return Response({'enabled': True, 'members': [{
        'id': row.get('id'),
        'phone': row.get('phone_number'),
        'name': row.get('name') or '',
        'tier': row.get('tier'),
        'points_balance': row.get('points_balance'),
        'last_visit_at': row.get('last_visit_at'),
    } for row in rows]})


@api_view(['POST'])
@require_session
def crm_member_pick(request):
    """Put a CRM member on the bill: ``{"phone": "+66812345678"}`` → the
    customer row they are rung up under (found or created), as ``/customers``
    returns one.  See :func:`loyalty.customer_for_member`.
    """
    branch = request.session_obj.branch
    if not loyalty.enabled_for(branch):
        return Response({'detail': 'Loyalty is off at this branch.'},
                        status=status.HTTP_409_CONFLICT)
    phone = str((request.data or {}).get('phone') or '').strip()
    if not phone:
        return Response({'detail': 'A phone number is needed.'},
                        status=status.HTTP_400_BAD_REQUEST)
    try:
        customer = loyalty.customer_for_member(branch, phone)
    except crm.MemberNotFound as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_404_NOT_FOUND)
    except crm.CrmError as exc:
        return Response({'detail': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)
    return Response(CustomerSerializer(customer).data)


@api_view(['POST'])
@require_session
def crm_viewer_link(request):
    """A link onto the CRM's own page for this customer, to open in a browser.

    The cart's loyalty panel is a summary; the CRM draws the whole thing —
    history, tier, the voucher wallet — and this is how a cashier gets a
    customer in front of it without the till re-implementing any of it.

    POST because it *mints*: each tap makes a fresh short-lived link, and the
    URL it returns is a bearer credential for that member's page until it
    lapses.  That is also why it is not cached, not stored and not logged, and
    why it is issued per customer rather than handed out as one shop-wide URL.

    ``{"enabled": false}`` for a branch outside the rollout, a customer with no
    phone number, or one the CRM has no membership for (``reason``
    ``not_a_member``) — none of those are faults, and the caller says so rather
    than offering a retry.  A CRM that is down is a 502 the cashier can retry,
    as with the lookup next door.
    """
    branch = request.session_obj.branch
    if not loyalty.enabled_for(branch):
        return Response({'enabled': False, 'reason': 'branch'})

    # Shop-wide like the customer book itself, and a malformed id is a 404
    # rather than the ValidationError-turned-500 a bare filter on a bad UUID
    # would raise.  Same shape as crm_member above.
    try:
        customer = Customer.objects.get(
            id=(request.data or {}).get('customer_id'))
    except (Customer.DoesNotExist, DjangoValidationError, ValueError, TypeError):
        return Response({'detail': 'No such customer.'},
                        status=status.HTTP_404_NOT_FOUND)
    try:
        return Response(loyalty.viewer_link_for_customer(branch, customer))
    except crm.MemberNotFound:
        # Ordinary, not a fault: the customer book is the shop's, and plenty of
        # the people in it never joined the loyalty programme.  Caught *before*
        # CrmError because it is one — a 502 here would tell an admin to retry
        # something that will never work, and they would keep retrying it.
        # Not registered: the POS never signs anyone up to the CRM.
        return Response({'enabled': False, 'reason': 'not_a_member'})
    except crm.CrmError as exc:
        return Response({'enabled': True, 'error': str(exc)},
                        status=status.HTTP_502_BAD_GATEWAY)


# ─── Orders ──────────────────────────────────────────────────────────────────
ORDERS_MAX_LIMIT = 500


def _parse_bound(raw):
    """Parse an ISO-8601 ``from``/``to`` query bound into an aware datetime.

    The client sends the *device's* local day boundary as a full ISO string
    (with offset), because "today" on the till has to mean today on the wall
    clock, not in UTC.  A naive value is read in the project timezone.
    Returns None for anything unparseable so a typo widens the window instead
    of 500-ing the till.
    """
    if not raw:
        return None
    raw = raw.strip().replace('Z', '+00:00')
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        # A "+07:00" offset that reached us unencoded arrives as a space.
        # Restore it rather than silently widening the window to every order
        # the branch has.  Re-raises if that wasn't the problem.
        parsed = datetime.fromisoformat(raw.replace(' ', '+'))
    if djtz.is_naive(parsed):
        parsed = djtz.make_aware(parsed)
    return parsed


@api_view(['GET', 'POST'])
@require_session
def orders_list_create(request):
    branch = request.session_obj.branch
    if request.method == 'GET':
        # prefetch the lines: the serializer nests them, so without this a
        # 500-order page issued 501 queries and the Transactions screen sat on
        # a spinner for seconds.
        # Explicit ordering: Order has no Meta.ordering, so an unordered
        # slice is undefined in Postgres — pages could repeat or skip rows,
        # and even the un-paged `[:limit]` was not guaranteed to be the newest.
        # id breaks ties so two bills in the same second can't swap places.
        qs = (
            Order.objects.filter(branch=branch)
            .select_related('branch')
            .prefetch_related('items')
            .order_by('-created_at', '-id')
        )
        source = request.query_params.get('source')
        status_ = request.query_params.get('status')
        if source and source != 'all':
            qs = qs.filter(source=Order.normalize_source(source))
        if status_:
            qs = qs.filter(status=status_)
        # By the SelfOrder link, not source='self_order' — that is a free-text
        # channel anyone posting an order can set.
        channel = request.query_params.get('channel')
        if channel == 'self_order':
            qs = qs.filter(self_order__isnull=False)
        elif channel == 'till':
            qs = qs.filter(self_order__isnull=True)

        # Order history filters (the till's Filters sheet).  Each is optional
        # and an unknown value is ignored rather than emptying the list.
        state = request.query_params.get('state')
        if state == 'paid':
            qs = qs.exclude(status='cancel')
        elif state == 'voided':
            qs = qs.filter(status='cancel').exclude(cancel_type='refund')
        elif state == 'refunded':
            qs = qs.filter(status='cancel', cancel_type='refund')
        elif state == 'not_refunded':
            qs = qs.filter(status='cancel').exclude(beam_refund_error='')
        elif state == 'tax_invoice':
            qs = qs.filter(pos_tax_invoice__isnull=False)
        payment = (request.query_params.get('payment') or '').strip()
        if payment:
            qs = qs.filter(payment_method__iexact=payment)
        staff_name = (request.query_params.get('staff') or '').strip()
        if staff_name:
            qs = qs.filter(staff=staff_name)
        try:
            min_total = request.query_params.get('min_total')
            if min_total not in (None, ''):
                qs = qs.filter(total__gte=Decimal(min_total))
            max_total = request.query_params.get('max_total')
            if max_total not in (None, ''):
                qs = qs.filter(total__lte=Decimal(max_total))
        except (InvalidOperation, ValueError):
            pass

        # Date window — Transactions asks only for the bucket it is showing
        # (today / yesterday / last 7 days) rather than pulling every order the
        # branch has ever rung up.
        try:
            created_from = _parse_bound(request.query_params.get('from'))
            created_to = _parse_bound(request.query_params.get('to'))
        except ValueError:
            created_from = created_to = None
        if created_from:
            qs = qs.filter(created_at__gte=created_from)
        if created_to:
            qs = qs.filter(created_at__lt=created_to)

        # Order-number search.  This has to happen server-side: the client
        # only holds one page, so filtering there would quietly search 50 rows
        # and report "no matching orders" for a bill sitting on page 2.
        # Bill number, customer name, or the customer's phone as typed off a
        # receipt (0812…), which ``phone_search_digits`` lines up with E.164.
        q = (request.query_params.get('q') or '').strip()
        if q:
            match = (Q(order_number__icontains=q) | Q(customer_name__icontains=q)
                     | Q(customer__name__icontains=q))
            # Four digits at least: a bill number like "PS…123" carries digits
            # too, and "3" would otherwise match half the phone book.
            digits = phone_search_digits(q)
            if len(digits) >= 4:
                match |= Q(customer__phone__contains=digits)
            qs = qs.filter(match)

        try:
            limit = int(request.query_params.get('limit', ORDERS_MAX_LIMIT))
        except (TypeError, ValueError):
            limit = ORDERS_MAX_LIMIT
        limit = max(1, min(limit, ORDERS_MAX_LIMIT))

        # Paging.  Without an offset the client could only ever see the newest
        # `limit` rows and had no way to reach the rest — "All" silently
        # truncated at ORDERS_MAX_LIMIT with nothing on screen to say so.
        try:
            offset = int(request.query_params.get('offset', 0))
        except (TypeError, ValueError):
            offset = 0
        offset = max(0, offset)

        # The total is sent as a header rather than wrapping the body, so
        # existing callers that expect a bare list keep working.
        total = qs.count()
        page = qs[offset:offset + limit]
        response = Response(OrderSerializer(page, many=True).data)
        response['X-Total-Count'] = str(total)
        return response

    # POST
    payload = dict(request.data)
    items_data = payload.pop('items', []) or []

    # A rung-up sale is finished the moment it is paid, so it lands as
    # "completed".  It used to land as "new" for the Order Hub kanban to walk
    # through Preparing → Completed, but that screen is switched off and no one
    # was using it — an order left in "new" would now have nothing to advance
    # it.  An explicit status is still honoured for any caller that wants one.
    requested_status = payload.get('status')
    initial_status = requested_status if requested_status in dict(Order.STATUS_CHOICES) else 'completed'

    order = create_order_from_items(
        branch=branch,
        items=items_data,
        # A promotion's free items: taken out of stock, not put on the bill.
        free_items=payload.get('free_items') or [],
        payment_method=payload.get('payment_method', '') or '',
        # The client sends ``total`` as the *goods* total (subtotal − discount);
        # VAT and the card fee are recomputed server-side so they can't be
        # tampered with and stay consistent with the payment link already paid.
        goods_total=Decimal(str(payload.get('total', 0))),
        charges=None,
        subtotal=Decimal(str(payload.get('subtotal', 0))),
        discount_type=payload.get('discount_type', 'none'),
        discount_value=Decimal(str(payload.get('discount_value', 0))),
        discount_amount=Decimal(str(payload.get('discount_amount', 0))),
        paid_amount=Decimal(str(payload.get('paid_amount', 0))),
        status=initial_status,
        source=Order.normalize_source(payload.get('source', 'counter')),
        # Stamp the cashier who rang up the sale.  Prefer the client-sent name
        # but fall back to the authenticated session's staff so the field is
        # never empty (the void/reprint copy reads it back from the DB, not the
        # live POS session).
        staff=(
            payload.get('staff')
            or (request.session_obj.staff.name if request.session_obj.staff else '')
            or ''
        ),
        customer_id=payload.get('customer_id'),
        customer_name=payload.get('customer_name', '') or '',
        gateway_ids={
            'beam_charge_id': payload.get('beam_charge_id'),
            'beam_link_id': payload.get('beam_link_id'),
            'omise_link_id': payload.get('omise_link_id'),
            'omise_charge_id': payload.get('omise_charge_id'),
        },
        delivery_provider=payload.get('delivery_provider', '') or '',
        delivery_status=payload.get('delivery_status', '') or '',
        reuse_paid_bill=True,
    )
    # This payment already has its bill: hand that back and skip everything
    # below, which ran when the bill was made.
    if getattr(order, 'replayed', False):
        logger.warning(
            'Repeat save for paid bill %s at %s ignored',
            order.order_number, branch.name if branch else '-',
        )
        return Response(OrderSerializer(order).data, status=status.HTTP_200_OK)
    # A cash sale just changed what is in the drawer.  Update the shift's cached
    # totals now so any reader — the Cash Drawer screen, the backoffice
    # unreconciled-cash tile — sees the sale without waiting for the round to close.
    refresh_shift_cash(order.shift)
    # File it with the CRM for loyalty points, and confirm any rewards the
    # cashier ticked.  Deliberately last, and deliberately unable to raise: the
    # sale is committed and the customer has paid, so nothing about a marketing
    # system may change what this endpoint returns.  Off at every branch until
    # it is linked to a CRM shop and in CRM_BRANCHES — see bravepos.loyalty.
    # One reward per bill (2026-12-01): anything past the first is dropped.
    loyalty.record_sale(order, _reward_ids(payload.get('crm_reward_ids'))[:1])
    # A hand-entered ("Other") discount is reported to SeaTalk.  Same footing
    # as the CRM call above: after the sale, off the request thread, unable to
    # raise.  Does nothing unless the branch has discount types switched on.
    try:
        discounts.alert_other_discounts(order)
    except Exception:  # noqa: BLE001 — the customer has already paid
        logger.exception("Other-discount alert failed for %s", order.order_number)
    return Response(OrderSerializer(order).data, status=status.HTTP_201_CREATED)


# Buyer particulars a Thai full tax invoice (ใบกำกับภาษีเต็มรูป) cannot legally
# omit.  Everything else on the form — branch designation, phone, email — is
# optional, matching the reference POS.
TAX_INVOICE_REQUIRED = (
    ('name', 'Taxpayer or company name is required'),
    ('tax_id', 'Tax ID is required'),
    ('address', 'Address is required'),
)
TAX_INVOICE_FIELDS = (
    'name', 'tax_id', 'tax_branch', 'address', 'phone', 'email', 'customer_id',
)


@api_view(['POST'])
@require_session
def order_tax_invoice(request, order_id):
    """Record the buyer details a full tax invoice was issued to.

    Writes ``Order.pos_tax_invoice``, which a reprint replays so the cashier
    never retypes the particulars.  See that field's comment for why this does
    NOT reuse ``tax_invoice_data``.

    Printing happens on the device; this endpoint only persists.  It does NOT
    push to Peak: the sale reaches Peak inside the nightly consolidation.
    """
    order = get_object_or_404(Order, id=order_id, branch=request.session_obj.branch)

    payload = request.data or {}
    data = {f: str(payload.get(f) or '').strip() for f in TAX_INVOICE_FIELDS}
    for field, message in TAX_INVOICE_REQUIRED:
        if not data[field]:
            return Response({'detail': message}, status=400)

    # Thai tax IDs are 13 digits (both juristic-person and citizen numbers).
    digits = ''.join(c for c in data['tax_id'] if c.isdigit())
    if len(digits) != 13:
        return Response({'detail': 'Tax ID must be 13 digits'}, status=400)
    data['tax_id'] = digits

    # Stamp who issued it and when, so a reissued invoice is attributable —
    # the printed slip itself carries no such trace.
    data['issued_by'] = request.session_obj.staff.name
    data['issued_at'] = djtz.now().isoformat()

    update_fields = ['pos_tax_invoice']

    # Issuing a full tax invoice names the buyer, so attach them to the bill if
    # it was rung up anonymously.  An existing customer link is left alone —
    # rewriting it would silently move the sale to a different customer's
    # history.
    customer_id = data.pop('customer_id', '')
    if customer_id and not order.customer_id:
        customer = Customer.objects.filter(id=customer_id).first()
        if customer:
            order.customer = customer
            order.customer_name = customer.name
            update_fields += ['customer', 'customer_name']

    order.pos_tax_invoice = data
    order.save(update_fields=update_fields)
    return Response(OrderSerializer(order).data)


@api_view(['PUT'])
@require_session
def order_update_status(request, order_id):
    payload = request.data or {}
    new_status = payload.get('status')
    if new_status not in dict(Order.STATUS_CHOICES):
        return Response({'detail': 'Invalid status'}, status=400)
    cancel_type = payload.get('cancel_type') or ''
    if cancel_type and cancel_type not in dict(Order.CANCEL_TYPES):
        return Response({'detail': 'Invalid cancel type'}, status=400)
    staff = request.session_obj.staff
    with transaction.atomic():
        # Locked so two voids of the same bill (two tablets, a double tap)
        # cannot both reach Beam and refund it twice.
        order = get_object_or_404(
            Order.objects.select_for_update(),
            id=order_id, branch=request.session_obj.branch,
        )
        # A closed day's figures are final, so its bills can't be cancelled,
        # refunded or brought back.  Checked here and not only on the till: a
        # till on an older bundle still shows the buttons.
        if ((new_status == 'cancel' or order.status == 'cancel')
                and inventory_history.order_is_closed(order)):
            return Response(
                {'detail': f'Bills more than {inventory_history.OPEN_DAYS} days old '
                           'cannot be voided or refunded.'},
                status=409,
            )
        # The money has gone back to the customer; un-voiding would put a sale
        # on the books that nobody paid for.
        if new_status != 'cancel' and order.beam_refund_id:
            return Response(
                {'detail': 'This bill was refunded through Beam and cannot be un-voided.'},
                status=409,
            )
        # Only cancelled-ness decides whether this bill's money is part of the day.
        # new/preparing/completed are kitchen flow and change nothing downstream.
        void_state_changed = (order.status == 'cancel') != (new_status == 'cancel')
        update_fields = ['status']
        if new_status == 'cancel':
            # A voided bill can still be refunded; nothing else changes the
            # kind, so a refund stays a refund and a repeat with no type, from
            # a till on an older bundle, stays what it was.  That till has one
            # button, which refunds a Beam bill and voids the rest.
            refunding_a_void = (order.status == 'cancel' and cancel_type == 'refund'
                                and order.cancel_type != 'refund')
            if refunding_a_void or not order.cancel_type:
                order.cancel_type = cancel_type or ('refund' if order.refund_on_void else 'void')
                update_fields.append('cancel_type')
            # Before Beam: anything here that fails should fail with the
            # customer's money still untouched.
            if void_state_changed:
                return_bill_stock(order, staff)
                order.stock_returned = True
                update_fields.append('stock_returned')
        else:
            if order.cancel_type:
                order.cancel_type = ''
                update_fields.append('cancel_type')
            if order.stock_returned:
                retake_bill_stock(order, staff)
                order.stock_returned = False
                update_fields.append('stock_returned')
        # A refund hands a Beam bill's money back through Beam.  Beam can
        # refuse — a charge it has already paid out refunds only from the
        # account balance — and the cancel must not hang on that: the bill is
        # cancelled either way and Beam's reason is kept, so the till can flag
        # the bill for a hand refund.
        if (new_status == 'cancel' and order.cancel_type == 'refund'
                and order.payment_method in gateways.BEAM_METHODS and not order.beam_refund_id):
            try:
                order.beam_refund_id = gateways.beam_refund_order(
                    order,
                    reason=f'Bill {order.order_number} refunded by {staff.name}',
                )
                order.beam_refund_error = ''
            except GatewayConfigError as e:
                order.beam_refund_error = str(e)
            except GatewayError as e:
                order.beam_refund_error = e.detail
            except Exception:  # noqa: BLE001 — a malformed Beam reply must not block the void
                logger.exception('Beam refund for order %s crashed', order.order_number)
                order.beam_refund_error = 'Beam refund could not be completed (unexpected error).'
            update_fields += ['beam_refund_id', 'beam_refund_error']
        order.status = new_status
        # Stamp the void audit the first time a bill is cancelled so the
        # receipt detail can show "Voided by: <name>".  Leave any earlier
        # stamp untouched on a re-cancel; clear it if a bill is un-cancelled.
        # Refunding a voided bill re-stamps it, as the till shows "Refunded by".
        if new_status == 'cancel':
            if not order.voided_at or refunding_a_void:
                order.voided_by = staff.name
                order.voided_at = djtz.now()
                update_fields += ['voided_by', 'voided_at']
        elif order.voided_at:
            order.voided_by = ''
            order.voided_at = None
            update_fields += ['voided_by', 'voided_at']
        # Un-voided: the sale stands again, so there is no refund owed.  A
        # later void asks Beam afresh.
        if new_status != 'cancel' and order.beam_refund_error:
            order.beam_refund_error = ''
            update_fields.append('beam_refund_error')
        order.save(update_fields=update_fields)
    # Cancelling (or un-cancelling) a cash bill moves the drawer, so the shift's
    # cash totals have to be recomputed against the new status.
    refresh_shift_cash(order.shift)
    # Voiding (or un-voiding) changes what the branch-day sold, so a consolidated
    # receipt already filed for that day now states the wrong total.  Flag it for
    # the nightly void-and-reissue; a day not yet billed has nothing to flag.
    # Gated on an actual change of state: every flag costs a live Peak document
    # its number when the sweep replaces it, so a re-cancel must not raise one.
    if void_state_changed:
        flag_branch_day_for_reissue(order)
        # Keep the customer's loyalty standing in step with the bill.  A void
        # claws back the points, spend and tier the sale earned and releases
        # the vouchers it consumed; an un-void files the sale afresh, which is
        # the CRM's own prescribed correction.  Neither can raise: a CRM that
        # is unreachable costs the cashier the call's timeout and nothing else,
        # and the bill is voided either way.
        if new_status == 'cancel':
            loyalty.reverse_sale(order, note=f'Voided at the till by {order.voided_by}.')
        else:
            loyalty.refile_sale(order)
    return Response(OrderSerializer(order).data)


# ─── Parked orders ───────────────────────────────────────────────────────────
@api_view(['GET', 'POST'])
@require_session
def parked_orders_list_create(request):
    branch = request.session_obj.branch
    if request.method == 'GET':
        return Response(ParkedOrderSerializer(
            ParkedOrder.objects.filter(branch=branch), many=True,
        ).data)
    ser = ParkedOrderSerializer(data=request.data)
    ser.is_valid(raise_exception=True)
    ser.save(branch=branch)
    return Response(ser.data, status=status.HTTP_201_CREATED)


@api_view(['DELETE'])
@require_session
def parked_orders_delete(request, pid):
    deleted, _ = ParkedOrder.objects.filter(
        id=pid, branch=request.session_obj.branch,
    ).delete()
    if not deleted:
        return Response({'detail': 'Not found'}, status=404)
    return Response(status=204)


# ─── Stock movements ─────────────────────────────────────────────────────────
@api_view(['GET', 'POST'])
@require_session
def stock_movements(request):
    branch = request.session_obj.branch
    if request.method == 'GET':
        qs = StockMovement.objects.filter(branch=branch)
        pid = request.query_params.get('product_id')
        if pid:
            qs = qs.filter(product_id=pid)
        return Response(StockMovementSerializer(qs[:500], many=True).data)

    # POST was the till's Stock Movement tab, which changed stock without a
    # document.  The tab is gone (its past entries are Stock In / Stock Out
    # documents of type "Stock Movement", migration 0104); a till still on an
    # older build shows ``detail`` as it is, so both languages.
    return Response({'detail': 'Stock Movement has been removed. Use Stock-In or Stock-Out. '
                               '/ ยกเลิกเมนูนี้แล้ว กรุณาใช้ รับสินค้าเข้า หรือ ตัดสินค้าออก'},
                    status=400)


# ─── Shifts ──────────────────────────────────────────────────────────────────
@api_view(['GET'])
@require_session
def shift_current(request):
    branch = request.session_obj.branch
    s = Shift.objects.filter(branch=branch, status='open').order_by('-opened_at').first()
    if not s:
        # DRF's JSONRenderer turns `Response(None)` into an empty body, which
        # makes the frontend's `r.json()` blow up.  Use Django's JsonResponse
        # so the wire shape is the JSON literal `null`.
        from django.http import JsonResponse
        return JsonResponse(None, safe=False)
    # Recompute before serialising.  The stored totals are a cache, and this is
    # the read the Cash Drawer screen polls, so it must never hand back a figure
    # that predates the last sale.
    refresh_shift_cash(s)
    return Response(ShiftSerializer(s).data)


@api_view(['POST'])
@require_session
def shift_open(request):
    branch = request.session_obj.branch
    if Shift.objects.filter(branch=branch, status='open').exists():
        return Response({'detail': 'Shift already open'}, status=400)
    count = Shift.objects.filter(branch=branch).count()
    s = Shift.objects.create(
        branch=branch,
        round_number=count + 1,
        start_cash=Decimal(str(request.data.get('start_cash', 0) or 0)),
        opened_by=request.data.get('opened_by', 'Admin') or 'Admin',
    )
    return Response(ShiftSerializer(s).data, status=201)


@api_view(['POST'])
@require_session
def shift_movement(request):
    branch = request.session_obj.branch
    s = Shift.objects.filter(branch=branch, status='open').first()
    if not s:
        return Response({'detail': 'No open shift'}, status=400)
    type_ = request.data.get('type')
    amount = Decimal(str(request.data.get('amount', 0) or 0))
    if type_ not in ('paid_in', 'paid_out'):
        return Response({'detail': 'Invalid type'}, status=400)
    mv = ShiftMovement.objects.create(
        shift=s, type=type_, amount=amount,
        category=request.data.get('category', '') or '',
        note=request.data.get('note', '') or '',
    )
    if type_ == 'paid_in':
        s.total_paid_in = (s.total_paid_in or 0) + amount
    else:
        s.total_paid_out = (s.total_paid_out or 0) + amount
    s.save(update_fields=['total_paid_in', 'total_paid_out'])
    # Paid in/out moves the drawer, so the expected figure has to follow it.
    refresh_shift_cash(s)
    return Response(ShiftMovementSerializer(mv).data, status=201)


@api_view(['PUT'])
@require_session
def shift_close(request):
    branch = request.session_obj.branch
    s = Shift.objects.filter(branch=branch, status='open').first()
    if not s:
        return Response({'detail': 'No open shift'}, status=400)
    s.status = 'closed'
    s.closed_at = djtz.now()
    s.closed_by = request.data.get('closed_by', 'Admin') or 'Admin'
    s.actual_in_drawer = Decimal(str(request.data.get('actual_in_drawer', 0) or 0))
    s.save()
    # Stamp the final cash figures *after* closed_at exists, so the window
    # fallback in ``shift_orders`` is bounded by the real close time.
    refresh_shift_cash(s)
    return Response({**ShiftSerializer(s).data, 'summary': _shift_summary(s)})


# Cash-equivalent payment methods — money that actually lands in the drawer.
CASH_METHODS = ['Cash', 'Easy Pay']


def shift_cash_sales(shift):
    """Cash that this round's sales put in the drawer.

    Excludes cancelled bills — a voided cash sale is money handed back, so
    counting it would overstate the drawer.  This is the same order set the
    printed summary's ``cash_sales`` line uses; they must agree or the slip
    doesn't add up.
    """
    from django.db.models import Sum
    return (
        shift_orders(shift)
        .exclude(status='cancel')
        .filter(payment_method__in=CASH_METHODS)
        .aggregate(t=Sum('total'))['t'] or Decimal('0')
    )


def refresh_shift_cash(shift):
    """Recompute and persist ``total_sales_cash`` / ``expected_in_drawer``.

    Both columns are a *cache* of an aggregate over orders and movements.  They
    used to be written only by ``shift_close``, so for the whole life of an open
    round they read back as their 0 defaults: the Cash Drawer screen showed
    "Total Sales (cash) 0.00" no matter how many bills were rung up, and the
    backoffice's unreconciled-cash figure was always ฿0.  Call this from every
    path that moves drawer cash so the stored numbers stay true between opens
    and closes.
    """
    if shift is None:
        return None
    cash_total = shift_cash_sales(shift)
    shift.total_sales_cash = cash_total
    shift.expected_in_drawer = (
        (shift.start_cash or 0) + cash_total
        + (shift.total_paid_in or 0) - (shift.total_paid_out or 0)
    )
    shift.save(update_fields=['total_sales_cash', 'expected_in_drawer'])
    return shift


def shift_orders(shift):
    """Every Order belonging to ``shift``.

    Prefers the ``shift`` FK, which is stamped at creation.  The old
    time-window-only query silently dropped any order that landed *outside*
    opened_at..closed_at — which a self-order can, because it is confirmed when
    the gateway says so, not when the cashier is looking: pay at 22:01, close
    the round at 22:02, confirm at 22:03, and the sale appeared in no round at all.

    Orders created before the FK existed have ``shift IS NULL``, so they still
    fall back to the window and historical summaries don't change.
    """
    window = Q(shift__isnull=True, created_at__gte=shift.opened_at)
    if shift.closed_at:
        window &= Q(created_at__lte=shift.closed_at)
    return Order.objects.filter(
        Q(branch=shift.branch) & (Q(shift=shift) | window)
    )


def _shift_summary(shift):
    """Aggregate everything the close-shift slip (ใบสรุปปิดรอบการขาย) prints.

    Returns plain JSON-able types (strings/floats) so it can be embedded in a
    Response and rendered straight onto the printed image.
    """
    from django.db.models import Count, Sum

    orders = shift_orders(shift)

    sold = orders.exclude(status='cancel')
    cancelled = orders.filter(status='cancel')

    def _money(v):
        return float(v or 0)

    nums = list(sold.order_by('created_at').values_list('order_number', flat=True))
    sales_total = sold.aggregate(t=Sum('total'))['t'] or Decimal('0')
    cash_sales = (
        sold.filter(payment_method__in=CASH_METHODS).aggregate(t=Sum('total'))['t']
        or Decimal('0')
    )

    payments = [
        {
            'method': p['payment_method'] or 'Cash',
            'amount': _money(p['amt']),
            'count': p['n'],
        }
        for p in sold.values('payment_method').annotate(amt=Sum('total'), n=Count('id')).order_by('-amt')
    ]

    def _movements(kind):
        return [
            {'category': m.category, 'note': m.note, 'amount': _money(m.amount)}
            for m in shift.movements.filter(type=kind).order_by('created_at')
        ]

    actual = shift.actual_in_drawer if shift.actual_in_drawer is not None else Decimal('0')

    return {
        'round_number': shift.round_number,
        'opened_at': shift.opened_at.isoformat() if shift.opened_at else None,
        'opened_by': shift.opened_by,
        'closed_at': shift.closed_at.isoformat() if shift.closed_at else None,
        'closed_by': shift.closed_by,
        'invoice_first': nums[0] if nums else '',
        'invoice_last': nums[-1] if nums else '',
        'bill_count': len(nums),
        # Cash drawer
        'start_cash': _money(shift.start_cash),
        'cash_sales': _money(cash_sales),
        'paid_in': _money(shift.total_paid_in),
        'paid_out': _money(shift.total_paid_out),
        'actual_in_drawer': _money(actual),
        'expected_in_drawer': _money(shift.expected_in_drawer),
        'difference': _money(actual - (shift.expected_in_drawer or 0)),
        'paid_in_items': _movements('paid_in'),
        'paid_out_items': _movements('paid_out'),
        # Payment + sales summary
        'payments': payments,
        'sales_total': _money(sales_total),
        'discount_total': _money(sold.aggregate(t=Sum('discount_amount'))['t'] or Decimal('0')),
        'cancelled_total': _money(cancelled.aggregate(t=Sum('total'))['t'] or Decimal('0')),
        'cancelled_count': cancelled.count(),
    }


@api_view(['GET'])
@require_session
def shift_summary(request, shift_id):
    """Re-fetch a (usually closed) shift's printable summary for reprint."""
    s = get_object_or_404(Shift, id=shift_id, branch=request.session_obj.branch)
    return Response(_shift_summary(s))


@api_view(['GET'])
@require_session
def shifts_list(request):
    return Response(ShiftSerializer(
        Shift.objects.filter(branch=request.session_obj.branch)[:100],
        many=True,
    ).data)


# ─── Customer stats ──────────────────────────────────────────────────────────
@api_view(['GET'])
@require_session
def customer_stats(request, customer_id):
    # Lifetime and shop-wide.  A regular's spend is their spend, not the slice
    # of it that happened to be rung up at whichever till is asking — a
    # cashier deciding how to treat someone needs the whole picture.
    try:
        Customer.objects.get(id=customer_id)
    except Customer.DoesNotExist:
        return Response({'detail': 'Customer not found'}, status=404)

    orders = list(
        Order.objects
        .filter(customer_id=customer_id)
        .prefetch_related('items')
    )
    completed = [o for o in orders if o.status == 'completed']
    outstanding = [o for o in orders if o.status not in ('completed', 'cancel')]

    success_total = sum((o.total or 0) for o in completed)
    bill_count = len(completed)
    avg_bill = (success_total / bill_count) if bill_count else 0
    outstanding_total = sum((o.total or 0) for o in outstanding)

    prod_totals: dict = {}
    cat_totals: dict = {}
    for o in completed:
        for item in o.items.all():
            line_total = float(item.price) * item.qty
            # An add-on line counts toward its product's category, but is
            # not a product of its own in the top list.
            if not item.parent_id:
                key = str(item.product_id) if item.product_id else item.name
                entry = prod_totals.setdefault(
                    key,
                    {'product_id': str(item.product_id) if item.product_id else None,
                     'name': item.name, 'total': 0, 'qty': 0},
                )
                entry['total'] += line_total
                entry['qty'] += item.qty
            cname = item.category_name or 'Other'
            cat_totals[cname] = cat_totals.get(cname, 0) + line_total

    top_products = sorted(prod_totals.values(), key=lambda x: -x['total'])[:5]
    top_categories = [
        {'name': k, 'total': v}
        for k, v in sorted(cat_totals.items(), key=lambda x: -x[1])[:5]
    ]
    return Response({
        'customer_id': str(customer_id),
        'success_total': float(success_total),
        'bill_count': bill_count,
        'avg_bill': float(avg_bill),
        'outstanding_total': float(outstanding_total),
        'outstanding_count': len(outstanding),
        'top_products': top_products,
        'top_categories': top_categories,
    })


# ─── Dashboard ───────────────────────────────────────────────────────────────
@api_view(['GET'])
@require_session
def dashboard(request):
    branch = request.session_obj.branch
    period = request.query_params.get('period', 'month')
    now = djtz.now()
    start, end = _period_range(
        period, now,
        request.query_params.get('start', ''),
        request.query_params.get('end', ''),
    )

    oq = Order.objects.filter(branch=branch, created_at__gte=start)
    if end:
        oq = oq.filter(created_at__lt=end)
    orders = list(oq.exclude(status='cancel').prefetch_related('items'))

    total_sales = sum(float(o.total or 0) for o in orders)
    tx_count = len(orders)
    avg_bill = (total_sales / tx_count) if tx_count else 0

    product_ids = {item.product_id for o in orders for item in o.items.all() if item.product_id}
    products = {
        str(p.id): p for p in
        Product.objects.filter(id__in=product_ids, branch=branch).only('id', 'cost', 'category_id')
    }

    cost_total = 0.0
    prod_totals: dict = {}
    cat_totals: dict = {}
    buckets: dict = {}
    for o in orders:
        bucket_key = o.created_at.date().isoformat()
        buckets[bucket_key] = buckets.get(bucket_key, 0) + float(o.total or 0)
        for item in o.items.all():
            line_total = float(item.price) * item.qty
            p = products.get(str(item.product_id)) if item.product_id else None
            if item.cost is not None:
                # An add-on line: its cost was snapshotted at the sale.
                cost_total += float(item.cost) * item.qty
            elif p:
                cost_total += float(p.cost or 0) * item.qty
            if not item.parent_id:
                entry = prod_totals.setdefault(
                    str(item.product_id) if item.product_id else item.name,
                    {'product_id': str(item.product_id) if item.product_id else None,
                     'name': item.name, 'total': 0, 'qty': 0},
                )
                entry['total'] += line_total
                entry['qty'] += item.qty
            cname = item.category_name or 'Other'
            cat_totals[cname] = cat_totals.get(cname, 0) + line_total

    profit = total_sales - cost_total
    timeline = [{'label': k, 'value': v} for k, v in sorted(buckets.items())[-7:]]
    top_products = sorted(prod_totals.values(), key=lambda x: -x['total'])[:5]
    top_categories = [
        {'name': k, 'total': v}
        for k, v in sorted(cat_totals.items(), key=lambda x: -x[1])[:5]
    ]
    return Response({
        'period': period,
        'total_sales': total_sales,
        'cost': cost_total,
        'profit': profit,
        'gp_percent': (profit / total_sales * 100) if total_sales else 0,
        'tx_count': tx_count,
        'avg_bill': avg_bill,
        'timeline': timeline,
        'top_products': top_products,
        'top_categories': top_categories,
    })


def _period_range(period, now, start_q='', end_q=''):
    """Return ``(start_dt, end_dt_or_None)`` for a dashboard period.

    ``period='custom'`` uses the ``YYYY-MM-DD`` strings ``start_q`` / ``end_q``
    (end is inclusive of the whole day).  Any other period is an open-ended
    range starting at the preset boundary."""
    if period == 'custom' and start_q:
        try:
            s = djtz.make_aware(datetime.strptime(start_q, '%Y-%m-%d'))
        except (ValueError, TypeError):
            return now - timedelta(days=30), None
        end_dt = None
        if end_q:
            try:
                end_dt = djtz.make_aware(datetime.strptime(end_q, '%Y-%m-%d')) + timedelta(days=1)
            except (ValueError, TypeError):
                end_dt = None
        return s, end_dt
    if period == 'today':
        return now.replace(hour=0, minute=0, second=0, microsecond=0), None
    if period == 'week':
        return now - timedelta(days=7), None
    if period == 'year':
        return now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0), None
    return now - timedelta(days=30), None


# ─── Sales channel report ────────────────────────────────────────────────────
CHANNEL_LABELS = {
    'counter': 'Counter',
    'delivery': 'Delivery',
    'self_order': 'Self Order',
    'other': 'Other',
    'cs': 'CS order',
}


@api_view(['GET'])
@require_session
def dashboard_channels(request):
    """Sales grouped by order source — one row per channel with the
    before-GP / GP / after-GP breakdown.  GP (a per-channel gross-profit
    deduction) is not configured per channel yet, so every channel reports
    ``has_gp: false`` → "No GP" and before == after, matching SilomPOS."""
    branch = request.session_obj.branch
    period = request.query_params.get('period', 'today')
    now = djtz.now()
    start, end = _period_range(
        period, now,
        request.query_params.get('start', ''),
        request.query_params.get('end', ''),
    )

    oq = Order.objects.filter(branch=branch, created_at__gte=start)
    if end:
        oq = oq.filter(created_at__lt=end)
    orders = oq.exclude(status='cancel').only('source', 'delivery_provider', 'total')

    rows: dict = {}
    for o in orders:
        provider = (o.delivery_provider or '').strip()
        if o.source == 'delivery' and provider:
            key, label = f'delivery:{provider}', provider
        else:
            key = o.source or 'other'
            label = CHANNEL_LABELS.get(o.source, 'Other')
        entry = rows.setdefault(
            key, {'channel': label, 'source': o.source, 'count': 0, 'before_gp': 0.0},
        )
        entry['count'] += 1
        entry['before_gp'] += float(o.total or 0)

    channels = []
    for r in sorted(rows.values(), key=lambda x: -x['before_gp']):
        gp = 0.0  # no per-channel GP deduction configured
        channels.append({
            'channel': r['channel'],
            'source': r['source'],
            'count': r['count'],
            'before_gp': r['before_gp'],
            'gp': gp,
            'after_gp': r['before_gp'] - gp,
            'has_gp': False,
        })

    return Response({
        'period': period,
        'channels': channels,
        'total_before_gp': sum(c['before_gp'] for c in channels),
        'total_gp': sum(c['gp'] for c in channels),
        'total_after_gp': sum(c['after_gp'] for c in channels),
        'total_count': sum(c['count'] for c in channels),
    })


# ─── Stock documents (multi-line stock-in / -out / adjust / check) ───────────
def _uuid_key(value) -> str:
    """A product id as ``str(product.id)`` spells it, whatever case it arrived in."""
    try:
        return str(uuid.UUID(str(value)))
    except ValueError:
        return str(value)


def _lock_products(products):
    """The given products' rows, locked in id order and read afresh inside the
    caller's transaction: ``{id: Product}``.  A stock write that reads the row,
    adds, and saves must hold this first, or it undoes a sale or a Grab
    deduction made in between."""
    ids = [p.pk for p in products]
    return {p.pk: p for p in Product.objects.select_for_update().filter(pk__in=ids).order_by('id')}


def _random_doc_suffix(n: int = 8) -> str:
    import secrets
    alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZ0123456789'
    return ''.join(secrets.choice(alphabet) for _ in range(n))


def _next_stock_doc_no(branch, doc_type, adjust_type='') -> str:
    """Document number matching SilomPOS conventions:
      • in/out  → ``#YYMMDD-XXXXXXXX`` (date prefix + random)
      • adjust  → ``A+0000001`` / ``A-0000001`` (sign + running count)
      • check   → ``CK0000001``
    """
    if doc_type in ('in', 'out'):
        return f"#{datetime.now(timezone.utc).strftime('%y%m%d')}-{_random_doc_suffix()}"
    seq = StockDocument.objects.filter(branch=branch, type=doc_type).count() + 1
    if doc_type == 'adjust':
        prefix = adjust_type if adjust_type in ('A+', 'A-') else 'A+'
        return f"{prefix}{seq:07d}"
    return f"CK{seq:07d}"


# Two saves of one stock in / out form a moment apart — a double tap on a till,
# a double click in the backoffice — are one document.  Khlong San's stock out
# was filed twice 86 ms apart on 2026-11-21 and took the stock off twice; the
# till now locks its Save button, but tablets on older builds and the
# backoffice's plain HTML forms still reach here twice.
DUPLICATE_STOCK_DOC_SECONDS = 10
_STOCK_DOC_HEADER_FIELDS = ('reason', 'note', 'ref_no', 'vendor', 'receiver')


def lock_branch_stock_documents(branch):
    """Serialise stock in / out creation for one branch until the transaction
    ends, so a second copy waits for the first to commit and then finds it.

    A transaction-scoped advisory lock, not the Branch row: order creation
    locks that row, and saving stock must never hold up a sale.  SQLite (the
    test database) allows one writer at a time anyway.
    """
    from django.db import connection
    if connection.vendor != 'postgresql':
        return
    with connection.cursor() as cur:
        cur.execute('SELECT pg_advisory_xact_lock(hashtext(%s))', [f'stock-doc:{branch.pk}'])


def _stock_doc_signature(header, lines):
    """What makes two stock documents the same paperwork: the header text and
    the product lines ``[(product_id or None, product_name, qty)]``."""
    def line_key(pid, name, qty):
        who = f'id:{pid}' if pid else f'name:{(name or "").strip()}'
        return who, Decimal(str(qty or 0)).quantize(Decimal('0.01'))
    return (
        tuple(str(header.get(k) or '').strip() for k in _STOCK_DOC_HEADER_FIELDS),
        sorted(line_key(*l) for l in lines),
    )


def find_duplicate_stock_document(branch, doc_type, arrived, created_by, header, lines):
    """The stock in / out document this request would repeat, or None.

    A match is the same branch, type, author, header and lines, created no
    more than DUPLICATE_STOCK_DOC_SECONDS before this request *arrived* — the
    second copy may have waited on the lock while the first compressed its
    photos.  Call it inside the transaction that holds
    ``lock_branch_stock_documents``.
    """
    want = _stock_doc_signature(header, lines)
    since = arrived - timedelta(seconds=DUPLICATE_STOCK_DOC_SECONDS)
    recent = (StockDocument.objects
              .filter(branch=branch, type=doc_type, created_by=created_by, created_at__gte=since)
              .prefetch_related('items'))
    for doc in recent:
        have = _stock_doc_signature(
            {k: getattr(doc, k) for k in _STOCK_DOC_HEADER_FIELDS},
            [(it.product_id, it.product_name, it.qty) for it in doc.items.all()],
        )
        if have == want:
            logger.warning('Refused a duplicate stock %s at %s: same as %s',
                           doc_type, branch.name, doc.document_no)
            return doc
    return None


def _stock_entry_lines(branch, doc_type, items):
    """A till's stock-document lines with buying units converted to the
    product's own unit.  Returns ``(items, entries, error)``: ``items``
    copied, each line sent with ``entry_unit_id`` converted, and ``entries``
    mapping a line's index to its ``entry_*`` snapshot.  The factor is
    always the server's; the till's own converted figures are ignored.

    - ``in`` / ``out``: ``entry_qty`` packages (1 or more) become ``qty``,
      and ``price`` per package becomes per own unit.
    - ``adjust`` / ``check``: ``entry_qty`` is the count on the shelf (0 or
      more packages); it becomes ``reconcile_qty``, and ``qty`` is the
      difference from the line's ``before_qty`` as the till computes it.

    Call only at a ``dry_ice.enabled_for`` branch."""
    count = doc_type in ('adjust', 'check')
    pids = [l.get('product_id') for l in items
            if isinstance(l, dict) and l.get('entry_unit_id') and l.get('product_id')]
    products = {}
    if pids:
        try:
            products = {str(p.id): p for p in Product.objects.filter(
                branch=branch, id__in=pids).select_related('unit')
                .prefetch_related('stock_units__unit')}
        except (ValueError, DjangoValidationError):
            products = {}
    out, entries = [], {}
    for idx, line in enumerate(items):
        if not isinstance(line, dict) or not line.get('entry_unit_id'):
            out.append(line)
            continue
        name = (line.get('product_name') or '').strip() or 'A product'
        product = products.get(_uuid_key(line.get('product_id')) or '')
        if product is None:
            return None, None, f'{name}: this product is not at this branch.'
        try:
            qty, price, entry = stock_units.to_base(
                product, line.get('entry_unit_id'), line.get('entry_qty'),
                None if count else line.get('price'), count=count)
        except stock_units.StockUnitError as exc:
            return None, None, f'{product.name}: {exc}'
        line = dict(line)
        if count:
            try:
                before = Decimal(str(line.get('before_qty') if line.get('before_qty')
                                     not in (None, '') else 0))
            except (InvalidOperation, ValueError):
                before = Decimal(0)
            line['reconcile_qty'] = qty
            line['qty'] = Decimal(qty) - before
        else:
            line['qty'] = qty
            line['price'] = price
        out.append(line)
        entries[idx] = entry
    return out, entries, None


@api_view(['GET', 'POST'])
@require_session
def stock_documents(request):
    branch = request.session_obj.branch

    if request.method == 'GET':
        qs = StockDocument.objects.filter(branch=branch).prefetch_related('items')
        doc_type = request.query_params.get('type')
        if doc_type in ('in', 'out', 'adjust', 'check'):
            qs = qs.filter(type=doc_type)
        start = request.query_params.get('start')
        end = request.query_params.get('end')
        if start:
            qs = qs.filter(created_at__date__gte=start)
        if end:
            qs = qs.filter(created_at__date__lte=end)
        return Response(StockDocumentSerializer(qs[:500], many=True).data)

    # POST — create the document, snapshot lines, and apply stock deltas.
    arrived = djtz.now()
    payload = dict(request.data)
    doc_type = payload.get('type')
    if doc_type not in ('in', 'out', 'adjust', 'check'):
        return Response({'detail': 'Invalid type'}, status=400)
    staff = request.session_obj.staff
    denied = perm_denied(staff, 'manage_inventory')
    if denied is None and doc_type == 'adjust':
        denied = perm_denied(staff, 'adjust_stock')
    if denied is not None:
        return denied
    in_reason = ''
    if doc_type == 'in':
        in_reason = str(payload.get('reason') or '').strip()
        if in_reason and not StockInReason.objects.filter(
                branch=branch, active=True, name=in_reason).exists():
            return Response({'detail': 'Choose a valid stock-in type.'}, status=400)
    if doc_type == 'out' and is_reserved_stock_type(payload.get('reason')):
        return Response({'detail': RESERVED_STOCK_TYPE_MESSAGE}, status=400)
    items = payload.get('items') or []
    if not items:
        return Response({'detail': 'At least one item is required'}, status=400)
    # Lines typed in a buying unit ("2 KG" of Dry-Ice → 8 Piece; a count of
    # "3 KG" → 12), at the branches that have them.  Anywhere else
    # ``entry_*`` is ignored and the line's own figures stand, as before.
    entries = {}
    if dry_ice.enabled_for(branch):
        items, entries, entry_error = _stock_entry_lines(branch, doc_type, items)
        if entry_error:
            return Response({'detail': entry_error}, status=400)
    photos = []
    if doc_type == 'out':
        # Photos taken with the stock-out (damage, a signed note), resized on
        # the tablet and re-encoded here.  Checked before anything is saved so
        # a bad one refuses the document instead of moving stock without it.
        try:
            photos = images.compress_data_uri_attachments(payload.get('images'))
        except images.InvalidImage as exc:
            return Response({'detail': str(exc)}, status=400)

    def _dec(v):
        return Decimal(str(v if v not in (None, '') else 0))

    if doc_type in ('in', 'out'):
        # A line left at 0 files paperwork that moves no stock (Central
        # Pinklao, 2026-11-23).  The till holds Save since 1.5.1's OTA; this
        # covers older builds, which show ``detail`` as it is — so both languages.
        for line in items:
            try:
                qty = _dec(line.get('qty'))
            except InvalidOperation:
                qty = Decimal(0)
            if qty <= 0:
                name = (line.get('product_name') or '').strip() or 'A product'
                return Response({'detail': f'{name}: enter a quantity above 0. '
                                           f'/ กรุณาใส่จำนวนมากกว่า 0'}, status=400)

    is_reconcile = doc_type in ('adjust', 'check')
    # For adjust, the "Update" delta per line (qty) reconciles on-hand to the
    # counted value; the document's A+/A- type is the sign of the net delta.
    net_delta = sum(_dec(l.get('qty')) for l in items)
    if doc_type == 'adjust':
        adjust_type = 'A+' if net_delta >= 0 else 'A-'
    else:
        adjust_type = payload.get('adjust_type', '') or ''
    staff_name = staff.name or ''
    doc_no = _next_stock_doc_no(branch, doc_type, adjust_type)

    with transaction.atomic():
        if doc_type in ('in', 'out'):
            lock_branch_stock_documents(branch)
            pids = [l.get('product_id') for l in items if l.get('product_id')]
            known = {str(i) for i in Product.objects.filter(
                branch=branch, id__in=pids).values_list('id', flat=True)}
            same = find_duplicate_stock_document(
                branch, doc_type, arrived, staff_name,
                {
                    'reason': (payload.get('reason', '') or '') if doc_type == 'out' else in_reason,
                    'note': payload.get('note', '') or '',
                    'ref_no': payload.get('ref_no', '') or '',
                    'vendor': payload.get('vendor', '') or '',
                    'receiver': payload.get('receiver', '') or '',
                },
                [(l.get('product_id') if str(l.get('product_id') or '') in known else None,
                  l.get('product_name', '') or '', _dec(l.get('qty')))
                 for l in items],
            )
            if same is not None:
                # The first copy already moved the stock; answer as if this
                # one had saved it, so the till closes the form either way.
                return Response(StockDocumentSerializer(same).data, status=200)
        doc = StockDocument.objects.create(
            branch=branch,
            type=doc_type,
            document_no=doc_no,
            document_name=payload.get('document_name', '') or '',
            adjust_type=adjust_type if doc_type == 'adjust' else '',
            ref_no=payload.get('ref_no', '') or '',
            vendor=payload.get('vendor', '') or '',
            receiver=payload.get('receiver', '') or '',
            # Snapshotted as text, not an FK, so renaming or
            # deleting the reason later can't rewrite a saved document.
            reason=(payload.get('reason', '') or '') if doc_type == 'out' else in_reason,
            note=payload.get('note', '') or '',
            tax_included=bool(payload.get('tax_included', False)),
            avg_cost=bool(payload.get('avg_cost', False)),
            subtotal=_dec(payload.get('subtotal')),
            discount=_dec(payload.get('discount')),
            tax=_dec(payload.get('tax')),
            total=_dec(payload.get('total')),
            created_by=staff_name,
        )
        # Every product the document touches, locked in id order and read now,
        # so a sale or a Grab deduction in the meantime is kept, and two
        # documents cannot lock the same rows in opposite orders.
        locked = {
            str(p.id): p for p in Product.objects.select_for_update()
            .filter(id__in=[l.get('product_id') for l in items if l.get('product_id')],
                    branch=branch).order_by('id')
        }
        for idx, line in enumerate(items):
            pid = line.get('product_id')
            product = locked.get(_uuid_key(pid)) if pid else None
            qty = _dec(line.get('qty'))           # in/out qty OR adjust update-delta
            reconcile = _dec(line.get('reconcile_qty'))
            before = _dec(line.get('before_qty'))
            StockDocumentItem.objects.create(
                **entries.get(idx, {}),
                document=doc,
                product=product,
                barcode=line.get('barcode', '') or (product.barcode if product else ''),
                product_name=line.get('product_name', '') or (product.name if product else ''),
                qty=qty,
                price=_dec(line.get('price')),
                discount=_dec(line.get('discount')),
                total=_dec(line.get('total')),
                before_qty=before,
                reconcile_qty=reconcile,
            )
            # Apply on-hand change per line.
            #   in   → +qty,  out → -qty
            #   adjust → set stock to the counted (reconcile) value
            #   check  → non-mutating audit (records the count, leaves stock)
            if product and doc_type != 'check':
                if doc_type == 'in':
                    product.stock = (product.stock or 0) + int(qty)
                elif doc_type == 'out':
                    product.stock = (product.stock or 0) - int(qty)
                else:  # adjust → reconcile to the counted value
                    product.stock = int(reconcile)
                product.save(update_fields=['stock'])
            if product and (qty or is_reconcile):
                StockMovement.objects.create(
                    branch=branch,
                    product=product,
                    product_name=product.name,
                    type=doc_type,
                    qty=int(qty),
                    # Reason first for a stock-out: it is now the structured
                    # field, and the movement ledger is what the Inventory
                    # screen shows when you tap a product's history.
                    note=doc.reason or doc.note or doc.document_name,
                    document_no=doc_no,
                    staff=staff,
                    created_by=staff_name,
                )
        StockDocumentImage.objects.bulk_create([
            StockDocumentImage(document=doc, data=data, width=w, height=h)
            for data, w, h in photos
        ])

    return Response(StockDocumentSerializer(doc).data, status=201)


def save_check_document(branch, name, wanted, doc=None, created_by='', entries=None):
    """Create or rewrite a check-stock document from ``{product_id: qty}``.

    A check document never moves stock, so unlike in/out it may be edited
    after saving — the backoffice and the till both edit through here.  The
    quantity is stored in ``reconcile_qty``; ``before_qty`` is on-hand when the
    line was first added (kept across edits) and ``qty`` the difference.
    Lines whose product row is gone can't be named by id, so an edit leaves
    them as saved.  Returns the document, or None when no line is valid.

    ``entries`` — ``{product_id: entry_* snapshot}`` for a count typed in a
    buying unit (`stock_units.to_base`); ``qty`` in ``wanted`` is then
    already in the product's own unit.
    """
    entries = entries or {}
    products = {str(p.id): p for p in Product.objects.filter(branch=branch, id__in=list(wanted))}
    orphans = doc.items.filter(product__isnull=True).exists() if doc else False
    if not products and not orphans:
        return None
    with transaction.atomic():
        if doc is None:
            doc = StockDocument.objects.create(
                branch=branch, type='check',
                document_no=_next_stock_doc_no(branch, 'check'),
                document_name=name, created_by=created_by,
            )
            before = {}
        else:
            doc.document_name = name
            doc.save(update_fields=['document_name'])
            before = {str(it.product_id): it.before_qty
                      for it in doc.items.filter(product__isnull=False)}
            doc.items.filter(product__isnull=False).delete()
        for pid, qty in wanted.items():
            p = products.get(pid)
            if p is None:
                continue
            on_hand = before.get(pid, Decimal(p.stock or 0))
            StockDocumentItem.objects.create(
                document=doc, product=p,
                barcode=p.barcode or '', product_name=p.name,
                before_qty=on_hand, reconcile_qty=qty, qty=qty - on_hand,
                **entries.get(pid, {}),
            )
    return doc


def _stock_doc_line(line):
    """One line of ``save_stock_in_document`` / ``save_stock_out_document``:
    ``(product, qty, price, discount[, entry])`` → ``(product, qty, price,
    discount, entry, total)``.  ``entry`` is the ``entry_*`` snapshot of a
    quantity typed in a buying unit (`stock_units.to_base`) — ``qty`` and
    ``price`` are then already in the product's own unit, and the total is
    what was typed, packages × price per package, so it is exact."""
    product, qty, price, discount = line[:4]
    entry = (line[4] if len(line) > 4 else None) or {}
    if entry and entry.get('entry_price') is not None:
        total = max(Decimal(0), entry['entry_qty'] * entry['entry_price'] - discount)
    else:
        total = max(Decimal(0), qty * (price or 0) - discount)
    return product, qty, price or 0, discount, entry, total


def _save_moving_stock_document(branch, doc_type, lines, created_by='', **header):
    """Stock in (``doc_type='in'``, adds) or stock out (``'out'``, deducts):
    the document, its lines, on-hand and the matching StockMovements, as a
    till's POST does.  Lines as in `_stock_doc_line`."""
    doc_no = _next_stock_doc_no(branch, doc_type)
    sign = 1 if doc_type == 'in' else -1
    label = header.get('reason') or header.get('note') or ''
    with transaction.atomic():
        doc = StockDocument.objects.create(
            branch=branch, type=doc_type, document_no=doc_no, created_by=created_by, **header,
        )
        total = Decimal(0)
        locked = _lock_products([line[0] for line in lines])
        for line in lines:
            product, qty, price, discount, entry, line_total = _stock_doc_line(line)
            product = locked.get(product.pk, product)
            total += line_total
            StockDocumentItem.objects.create(
                document=doc, product=product,
                barcode=product.barcode or '', product_name=product.name,
                qty=qty, price=price, discount=discount, total=line_total,
                **entry,
            )
            product.stock = (product.stock or 0) + sign * int(qty)
            product.save(update_fields=['stock'])
            StockMovement.objects.create(
                branch=branch, product=product, product_name=product.name,
                type=doc_type, qty=int(qty), note=label,
                document_no=doc_no, created_by=created_by,
            )
        doc.subtotal = doc.total = total
        doc.discount = sum((line[3] for line in lines), Decimal(0))
        doc.save(update_fields=['subtotal', 'total', 'discount'])
    return doc


def save_stock_out_document(branch, lines, reason, receiver='', ref_no='',
                            note='', created_by=''):
    """Create a stock-out document from ``[(product, qty, price, discount)]``.

    The backoffice's Create stock out page saves through here; it does what
    ``stock_documents`` does for a till's ``type=out`` POST — deduct each
    line from on-hand and write the matching StockMovement — so a document
    reads the same whichever side filed it.  A line may carry a fifth
    element, the ``entry_*`` snapshot (`_stock_doc_line`).  Returns the
    document.
    """
    return _save_moving_stock_document(
        branch, 'out', lines, created_by=created_by,
        reason=reason, receiver=receiver, ref_no=ref_no, note=note)


def save_stock_in_document(branch, lines, vendor='', ref_no='', note='',
                           created_by='', reason=''):
    """Create a stock-in document from ``[(product, qty, price, discount)]``.

    The backoffice's Create stock in page saves through here — the mirror of
    ``save_stock_out_document``: add each line to on-hand and write the
    matching StockMovement, as a till's ``type=in`` POST does.  A line may
    carry a fifth element, the ``entry_*`` snapshot (`_stock_doc_line`).
    """
    return _save_moving_stock_document(
        branch, 'in', lines, created_by=created_by,
        ref_no=ref_no, vendor=vendor, reason=reason, note=note)


def stock_document_reason_names(doc):
    """The types a saved stock in / out may be set to: its branch's active
    ones, plus the one already on it (renamed or retired since) so editing
    the note alone never forces a type change."""
    model = StockInReason if doc.type == 'in' else StockOutReason
    names = list(model.objects.filter(branch=doc.branch, active=True).values_list('name', flat=True))
    if doc.reason and doc.reason not in names:
        names.insert(0, doc.reason)
    return names


def update_stock_document_info(doc, reason, note):
    """Change a saved stock in / out's Type and Note — nothing else.

    The lines, quantities and parties stay as filed because the stock has
    already moved.  The ledger rows label each movement "type, else note"
    (the product history shows that), so they follow the edit.
    Returns an error message, or None once saved.
    """
    if doc.type not in ('in', 'out'):
        return 'Only stock in and stock out documents can be edited this way'
    reason = (reason or '').strip()[:120]
    note = (note or '').strip()
    if reason not in stock_document_reason_names(doc) and not (reason == '' == doc.reason):
        return 'Choose a type.'
    changed = [f for f, v in (('reason', reason), ('note', note)) if getattr(doc, f) != v]
    if not changed:
        return None
    old_label = doc.reason or doc.note or doc.document_name
    doc.reason, doc.note = reason, note
    new_label = doc.reason or doc.note or doc.document_name
    with transaction.atomic():
        doc.save(update_fields=changed)
        if new_label != old_label:
            StockMovement.objects.filter(
                branch=doc.branch, type=doc.type, document_no=doc.document_no, note=old_label,
            ).update(note=new_label)
    return None


@api_view(['GET', 'PUT', 'PATCH'])
@require_session
def stock_document_detail(request, doc_id):
    branch = request.session_obj.branch
    doc = StockDocument.objects.filter(id=doc_id, branch=branch).prefetch_related('items').first()
    if not doc:
        return Response({'detail': 'Not found'}, status=404)
    if request.method == 'PATCH':
        # Stock in / out: only the Type and Note, as in the backoffice.
        denied = perm_denied(request.session_obj.staff, 'manage_inventory')
        if denied is not None:
            return denied
        error = update_stock_document_info(
            doc, request.data.get('reason', doc.reason), request.data.get('note', doc.note))
        if error:
            return Response({'detail': error}, status=400)
        doc = StockDocument.objects.prefetch_related('items').get(id=doc.id)
    if request.method == 'PUT':
        denied = perm_denied(request.session_obj.staff, 'manage_inventory')
        if denied is not None:
            return denied
        # Only check documents are editable: every other type has already
        # moved stock, and rewriting its lines would desync on-hand.
        if doc.type != 'check':
            return Response({'detail': 'Only check stock documents can be edited'}, status=400)
        items = request.data.get('items') or []
        entries = {}
        if dry_ice.enabled_for(branch):
            # A count typed in a buying unit ("3 KG" → 12), as on create.
            items, entries, entry_error = _stock_entry_lines(branch, 'check', items)
            if entry_error:
                return Response({'detail': entry_error}, status=400)
        wanted, wanted_entries = {}, {}
        for idx, line in enumerate(items):
            try:
                qty = Decimal(str(line.get('reconcile_qty', 0) or 0))
            except (InvalidOperation, ValueError):
                return Response({'detail': 'Quantities must be numbers'}, status=400)
            if qty < 0:
                return Response({'detail': "Quantities can't be negative"}, status=400)
            if line.get('product_id'):
                wanted[str(line['product_id'])] = qty
                if idx in entries:
                    wanted_entries[str(line['product_id'])] = entries[idx]
                else:
                    wanted_entries.pop(str(line['product_id']), None)
        name = (request.data.get('document_name') or '').strip()[:200]
        if save_check_document(branch, name, wanted, doc=doc, entries=wanted_entries) is None:
            return Response({'detail': 'At least one item is required'}, status=400)
        doc = StockDocument.objects.prefetch_related('items').get(id=doc.id)
    return Response(StockDocumentSerializer(doc).data)


# ─── Payments (Beam + Omise) ─────────────────────────────────────────────────
# Thin HTTP wrappers.  All gateway logic — credentials, the HTTP calls, the
# VAT/fee math — lives in ``gateways.py`` so the public self-ordering views can
# reuse it without a session.  These endpoints exist for the POS (a cashier at
# the till) and stay @require_session.
#
# The two status vocabularies below are NOT accidental and must not be
# "harmonised": ``beam_charge_status`` returns Beam's raw string (SUCCEEDED /
# COMPLETED) while ``beam_link_status`` returns a normalised one (successful /
# failed / pending).  pos.tsx hard-codes both; changing either breaks checkout.
def _gateway_response(fn, *args, **kwargs):
    """Run a gateway call, mapping its exceptions onto DRF responses."""
    try:
        return fn(*args, **kwargs), None
    except GatewayConfigError as e:
        return None, Response({'detail': str(e)}, status=400)
    except GatewayError as e:
        return None, Response({'detail': e.detail}, status=e.status)


TILL_CHARGE_MAX_ITEMS = 100


def _till_charge_items(raw):
    """The till's basket as [{"product", "quantity"}], dropping anything
    malformed — a bad line must never stop the QR being recorded."""
    out = []
    for line in (raw if isinstance(raw, list) else [])[:TILL_CHARGE_MAX_ITEMS]:
        if not isinstance(line, dict):
            continue
        product = str(line.get('product') or '').strip()[:255]
        try:
            quantity = int(line.get('quantity'))
        except (TypeError, ValueError):
            continue
        if product and quantity > 0:
            out.append({'product': product, 'quantity': quantity})
    return out


def _record_till_beam_charge(request, res, reference_id, items):
    """Remember a till QR charge for ``check_till_beam_charges``.  Never fails
    the charge: the QR is already minted, and the customer is waiting."""
    session = request.session_obj
    try:
        with transaction.atomic():
            TillBeamCharge.objects.create(
                branch=session.branch,
                charge_id=res['charge_id'],
                reference_id=(reference_id or '')[:128],
                amount=res['amount'],
                staff=session.staff.name or '',
                items=items,
                status=res.get('status') or 'PENDING',
            )
    except Exception:  # noqa: BLE001 — see docstring
        logger.exception('Could not record till Beam charge %s', res.get('charge_id'))


@api_view(['POST'])
@require_session
def beam_charge_create(request):
    reference_id = request.data.get('reference_id') or request.data.get('reference', '')
    items = _till_charge_items(request.data.get('items'))
    res, err = _gateway_response(
        gateways.beam_create_promptpay_charge,
        amount=Decimal(str(request.data.get('amount', 0) or 0)),
        reference_id=reference_id,
        description=request.data.get('description') or '',
        # Route into this branch's own Beam account if it has one; falls back to
        # the shop account otherwise, so single-account shops are unaffected.
        branch=request.session_obj.branch,
    )
    if err:
        return err
    _record_till_beam_charge(request, res, reference_id, items)
    return Response({
        'charge_id': res['charge_id'],
        'status': res['status'],
        'qr_image': res['qr_image'],
        'qr_string': res['qr_string'],
        'amount': res['amount'],
        'currency': res['currency'],
    })


@api_view(['GET'])
@require_session
def beam_charge_status(request, charge_id):
    res, err = _gateway_response(gateways.beam_get_charge, charge_id, branch=request.session_obj.branch)
    if err:
        return err
    return Response({
        'charge_id': res['charge_id'],
        'status': res['status'],
        'amount': res['amount'],
        'currency': res['currency'],
    })


@api_view(['POST'])
@require_session
def beam_link_create(request):
    """Create a Beam card payment Link and return its hosted-checkout URL.

    ``amount`` is the *goods* total; the backend adds the card processing fee +
    fee VAT so the customer is charged the grand total.  The POS renders
    ``payment_uri`` as a QR the customer scans to pay.
    """
    reference_id = request.data.get('reference_id') or request.data.get('reference', '')
    res, err = _gateway_response(
        gateways.beam_create_card_link,
        goods_total=Decimal(str(request.data.get('amount', 0) or 0)),
        reference_id=reference_id,
        description=request.data.get('description') or '',
        # Cashier flow: the customer pays on a device at the counter and the
        # cashier is watching the POS, so bouncing the browser at the POS host
        # is fine.  Self-ordering overrides this with the customer's own
        # status page.
        redirect_url=None,
        branch=request.session_obj.branch,
    )
    if err:
        return err
    return Response({
        'link_id': res['link_id'],
        'payment_uri': res['payment_uri'],
        'goods_total': res['goods_total'],
        'vat_amount': res['vat_amount'],
        'processing_fee': res['processing_fee'],
        'processing_fee_vat': res['processing_fee_vat'],
        'amount_total': res['amount_total'],
        'currency': res['currency'],
    })


@api_view(['GET'])
@require_session
def beam_link_status(request, link_id):
    res, err = _gateway_response(gateways.beam_get_link, link_id, branch=request.session_obj.branch)
    if err:
        return err
    return Response({
        'link_id': res['link_id'],
        'status': res['status'],
        'charge_id': res['charge_id'],
    })


@api_view(['POST'])
@require_session
def omise_link_create(request):
    """Create an Omise payment Link for a card charge and return its hosted URL."""
    res, err = _gateway_response(
        gateways.omise_create_link,
        goods_total=Decimal(str(request.data.get('amount', 0) or 0)),
        title=request.data.get('title') or '',
        description=request.data.get('description') or '',
        branch=request.session_obj.branch,
    )
    if err:
        return err
    return Response({
        'link_id': res['link_id'],
        'payment_uri': res['payment_uri'],
        'goods_total': res['goods_total'],
        'vat_amount': res['vat_amount'],
        'processing_fee': res['processing_fee'],
        'processing_fee_vat': res['processing_fee_vat'],
        'amount_total': res['amount_total'],
        'currency': res['currency'],
    })


@api_view(['GET'])
@require_session
def omise_link_status(request, link_id):
    res, err = _gateway_response(gateways.omise_get_link, link_id, branch=request.session_obj.branch)
    if err:
        return err
    return Response({
        'link_id': res['link_id'],
        'status': res['status'],
        'charge_id': res['charge_id'],
    })


# ─── Seed (demo data) ────────────────────────────────────────────────────────
@api_view(['POST'])
def seed_data(_request):
    """Wipe + reseed the bravepos_* tables (demo/dev only).

    DANGER: this DELETES every product, order, shift, staff and branch row.
    It is public (no auth), so it is gated behind an explicit env flag —
    otherwise anything that can reach this server (e.g. a LAN-exposed dev box
    pointed at the production DB) could erase the whole shop.  Set
    ``BRAVEPOS_ALLOW_SEED=1`` in the environment to enable it deliberately.
    """
    import os
    if os.environ.get('BRAVEPOS_ALLOW_SEED') != '1':
        return Response(
            {'detail': 'Seeding is disabled. Set BRAVEPOS_ALLOW_SEED=1 to enable.'},
            status=403,
        )
    # Order matters because of FKs — children first.
    OrderItem.objects.all().delete()
    Order.objects.all().delete()
    ParkedOrder.objects.all().delete()
    StockMovement.objects.all().delete()
    ShiftMovement.objects.all().delete()
    Shift.objects.all().delete()
    Product.objects.all().delete()
    Customer.objects.all().delete()
    Category.objects.all().delete()
    BranchSession.objects.all().delete()
    Staff.objects.all().delete()
    Branch.objects.all().delete()

    # Seed default branch
    emq = Branch.objects.create(
        name="EmQuartier",
        code="EMQ",
        address="EmQuartier, Sukhumvit 39, Bangkok",
        phone="0644184887",
        tax_id="0105563083534",
        pos_id="E020140003A0087",
        active=True,
    )

    # Seed demo staff — admin can log into any branch, cashier only to EmQuartier.
    # PINs match the legacy /auth/verify-pin defaults so tutorials still work.
    admin = Staff(email="admin@rollingpinn.com", name="Admin", role="admin")
    admin.set_password("admin1234")
    admin.set_pin("1234")
    admin.save()

    cashier = Staff(email="cashier@rollingpinn.com", name="Cashier", role="cashier")
    cashier.set_password("cashier1234")
    cashier.set_pin("0000")
    cashier.save()
    cashier.branches.add(emq)

    cats_data = [
        ("Favorite", "รายการโปรด", "#00B14F", 0, ""),
        ("Valentine's Collection", "วาเลนไทน์", "#EC4899", 1, "Grabfood"),
        ("Hot Promotion!", "โปรโมชั่น", "#F59E0B", 2, "Grabfood"),
        ("Christmas Collection", "คริสต์มาส", "#EF4444", 3, "Grabfood"),
        ("Cake Slices", "เค้กชิ้น", "#94A3B8", 4, "Grabfood"),
        ("Choco Gems", "ช็อกโกเจม", "#00B14F", 5, "Grabfood"),
        ("Small Cookies", "คุกกี้เล็ก", "#00B14F", 6, ""),
        ("Cookie Cake", "คุกกี้เค้ก", "#00B14F", 7, "Grabfood"),
        ("Brownie Bites", "บราวนี่", "#7C2D12", 10, ""),
        ("Dubai Chocolate", "ดูไบช็อกโกแลต", "#92400E", 12, "Grabfood"),
    ]
    cats = {
        name: Category.objects.create(
            branch=emq,
            name=name, name_th=name_th, color=color, order=order, source=source,
        )
        for (name, name_th, color, order, source) in cats_data
    }

    IMG_GEMS = "https://images.pexels.com/photos/9419469/pexels-photo-9419469.jpeg?auto=compress&cs=tinysrgb&dpr=2&h=650&w=940"
    IMG_COOKIE = "https://images.pexels.com/photos/36500580/pexels-photo-36500580.jpeg?auto=compress&cs=tinysrgb&dpr=2&h=650&w=940"
    IMG_BROWNIE = "https://images.pexels.com/photos/45202/brownie-dessert-cake-sweet-45202.jpeg?auto=compress&cs=tinysrgb&dpr=2&h=650&w=940"
    IMG_CAKE = "https://images.unsplash.com/photo-1694588915262-30d22a36b379?crop=entropy&cs=srgb&fm=jpg&w=600"

    products = [
        ("Chocogems pop Baby edition", "ช็อกโกเจมป๊อปเบบี้", 350, 180, "Choco Gems", IMG_GEMS, True, 24),
        ("Choco Gems Pop", "ช็อกโกเจมป๊อป", 299, 150, "Choco Gems", IMG_GEMS, True, 32),
        ("Mayongchid Choco Gems Pop", "มะยงชิดช็อกโกเจม", 350, 180, "Choco Gems", IMG_GEMS, True, 18),
        ("Mama OG Dark Chocolate Walnut Cookie", "คุกกี้ดาร์ก", 95, 40, "Small Cookies", IMG_COOKIE, False, 0),
        ("The Marching Ladies Cookie", "มาร์ชิ่งเลดี้ส์", 95, 40, "Small Cookies", IMG_COOKIE, False, -59),
        ("Sexy Back Cookie", "เซ็กซี่แบ็กคุกกี้", 95, 40, "Small Cookies", IMG_COOKIE, True, -32),
        ("Pink Birthday Cookie Cake (1lb)", "พิงค์ เบิร์ธเดย์", 590, 280, "Cookie Cake", IMG_CAKE, True, 6),
        ("Mini Strawberry Shortcake", "มินิสตรอเบอร์รี่", 690, 320, "Cookie Cake", IMG_CAKE, False, 3),
        ("Red Velvet Cookie Cake Slice", "เรดเวลเว็ทชิ้น", 160, 70, "Cake Slices", IMG_CAKE, False, 12),
        ("Classic Brownie Bite", "บราวนี่คลาสสิก", 45, 18, "Brownie Bites", IMG_BROWNIE, False, 50),
        ("Salted Caramel Brownie", "ซอลเทดคาราเมล", 55, 22, "Brownie Bites", IMG_BROWNIE, False, 36),
        ("Box of 9pcs Bae Brownie", "แบบราวนี่ 9 ชิ้น", 380, 180, "Hot Promotion!", IMG_BROWNIE, False, 10),
        ("Strawberry Love Cake", "เค้กความรัก", 590, 280, "Valentine's Collection", IMG_CAKE, False, 6),
        ("Dubai Chewy Cookies", "ดูไบชิววี่", 299, 149, "Dubai Chocolate", IMG_COOKIE, False, 22),
        ("Crystal Velvet Tanghulu Cookie", "คริสตัลเวลเว็ท", 160, 70, "Christmas Collection", IMG_COOKIE, False, 18),
    ]
    for (name, name_th, price, cost, cat_name, img, fav, stock) in products:
        seeded = Product.objects.create(
            branch=emq,
            name=name, name_th=name_th,
            price=Decimal(price), cost=Decimal(cost),
            category=cats.get(cat_name),
            image_url=img, is_favorite=fav, stock=stock,
        )
        if stock:
            StockMovement.objects.create(
                branch=emq, product=seeded, product_name=seeded.name,
                type='in' if stock > 0 else 'adjust', qty=stock, note='Opening stock',
            )

    return Response({
        'ok': True,
        'categories': Category.objects.count(),
        'products': Product.objects.count(),
    })


# ─── Printer (stubs — receipt rendering is ported in a follow-up step) ───────
@api_view(['GET'])
def printer_detect(_request):
    """Detect attached usblp printers on the host."""
    import glob, os
    paths = sorted(glob.glob('/dev/usb/lp*'))
    return Response({
        'candidates': [{'path': p, 'writable': os.access(p, os.W_OK)} for p in paths],
    })


@api_view(['GET'])
def printer_status(_request):
    """Mirror of the FastAPI endpoint."""
    s = _get_or_create_settings()
    base = {
        'enabled': s.printer_enabled,
        'transport': s.printer_transport,
        'address': s.printer_address,
        'paper_width': s.printer_paper_width,
    }
    if s.printer_transport == 'disabled' or not s.printer_enabled:
        return Response({**base, 'connected': False, 'status': 'disabled'})

    if s.printer_transport == 'file':
        import os
        path = s.printer_address or '/dev/usb/lp0'
        if not os.path.exists(path):
            return Response({**base, 'connected': False, 'status': 'offline',
                             'error': f'Device {path} not found'})
        if not os.access(path, os.W_OK):
            return Response({**base, 'connected': False, 'status': 'offline',
                             'error': f'Device {path} not writable (permission?)'})
        return Response({**base, 'connected': True, 'status': 'connected'})

    if s.printer_transport == 'network':
        if not s.printer_address:
            return Response({**base, 'connected': False, 'status': 'offline',
                             'error': 'No address configured'})
        host, _, port_s = s.printer_address.partition(':')
        port = int(port_s) if port_s else 9100
        import socket
        try:
            with socket.create_connection((host, port), timeout=2.0):
                pass
            return Response({**base, 'connected': True, 'status': 'connected'})
        except Exception as e:
            return Response({**base, 'connected': False, 'status': 'offline',
                             'error': f'{type(e).__name__}: {e}'})

    return Response({**base, 'connected': False, 'status': 'offline',
                     'error': f'Unknown transport: {s.printer_transport}'})


@api_view(['POST'])
def print_test(_request):
    """Renders a sample receipt and dispatches.  Uses the FastAPI printer.py
    module unchanged — it's transport-agnostic Python."""
    s = _get_or_create_settings()
    if s.printer_transport == 'disabled':
        return Response(
            {'detail': "Set printer_transport to 'file' or 'network' in Settings first."},
            status=400,
        )
    try:
        from backend import printer as printer_mod  # noqa: WPS433  legacy module
    except Exception:
        # Fall back to the in-repo printer.py shipped with FastAPI.
        import importlib.util
        from pathlib import Path
        p = Path(django_settings.BASE_DIR).parent / 'backend' / 'printer.py'
        spec = importlib.util.spec_from_file_location('printer_mod', p)
        printer_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(printer_mod)
    fake_order = {
        'order_number': 'PS999000001',
        'items': [{'name': 'Test Item — ทดสอบ', 'qty': 1, 'price': 100.0}],
        'subtotal': 100.0, 'total': 100.0,
        'payment_method': 'Test', 'paid_amount': 100.0, 'change': 0,
        'created_at_local': datetime.now().strftime('%d/%m/%Y %H:%M'),
        'staff': 'TEST',
    }
    settings_dict = SettingsSerializer(s).data
    settings_dict['printer_enabled'] = True   # force-enable for the test
    try:
        printer_mod.print_receipt(fake_order, dict(settings_dict))
    except printer_mod.PrinterError as e:
        return Response({'detail': str(e)}, status=502)
    return Response({'ok': True})


@api_view(['POST'])
@require_session
def print_receipt(request, order_id):
    """Manually re-print a previously saved order."""
    try:
        order = (
            Order.objects
            .prefetch_related('items')
            .get(id=order_id, branch=request.session_obj.branch)
        )
    except Order.DoesNotExist:
        return Response({'detail': 'Order not found'}, status=404)
    s = _get_or_create_settings()
    if not s.printer_enabled:
        return Response(
            {'detail': 'Printer is disabled. Enable it in Settings.'},
            status=400,
        )
    import importlib.util
    from pathlib import Path
    p = Path(django_settings.BASE_DIR).parent / 'backend' / 'printer.py'
    spec = importlib.util.spec_from_file_location('printer_mod', p)
    printer_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(printer_mod)
    order_dict = OrderSerializer(order).data
    order_dict['created_at_local'] = order.created_at.astimezone().strftime('%d/%m/%Y %H:%M')
    try:
        printer_mod.print_receipt(dict(order_dict), dict(SettingsSerializer(s).data))
    except printer_mod.PrinterError as e:
        return Response({'detail': str(e)}, status=502)
    return Response({'ok': True})


# ─── Self-orders (POS side) ──────────────────────────────────────────────────
# The receipt for a self-order prints on the POS tablet, because printing is
# client-side (the Epson native module lives in the Expo app; the server-side
# print path here is a vestigial stub).  So the tablet has to *ask* for work.
#
# A branch can have several tablets, and printerQueue's in-flight Set only
# dedupes within one JS runtime — so two tablets polling this endpoint would
# both be handed the same order and both print it.  The claim is therefore
# server-side: a tablet wins a row with a conditional UPDATE and only prints
# what it won.

# How long a tablet's claim is honoured before another may steal it.  Covers a
# tablet that fetched a job then died (crash, battery, Wi-Fi) — without a lease
# that receipt would never print.
PRINT_CLAIM_LEASE_S = 90

# The tablet's poll also asks Beam about this branch's unpaid drafts, so a
# customer who pays and closes the tab still gets a slip within one poll (~10s)
# instead of waiting for the 2-minute sweeper.  Only recent drafts, and only a
# few: each one is an outbound call inside the tablet's request.  Anything
# older is left to reconcile_selforders.
PRINT_POLL_CONFIRM_MINUTES = 20
PRINT_POLL_CONFIRM_MAX = 5


def _confirm_recent_payments(branch) -> None:
    cutoff = djtz.now() - timedelta(minutes=PRINT_POLL_CONFIRM_MINUTES)
    drafts = (
        SelfOrder.objects
        .filter(branch=branch, status='pending', created_at__gte=cutoff)
        .exclude(beam_charge_id='', beam_link_id='')
        .select_related('branch')
        .order_by('-created_at')[:PRINT_POLL_CONFIRM_MAX]
    )
    for draft in drafts:
        try:
            selforder.promote(draft)
        except (GatewayError, GatewayConfigError) as e:
            # A Beam hiccup must not stop already-paid slips from printing;
            # the next poll or the sweeper retries this draft.
            logger.warning('self-order poll confirm failed token=%s: %s', draft.token[:8], e)


@api_view(['GET'])
@require_session
def self_orders_pending(request):
    """Paid self-orders this tablet should print.

    Claims each row it returns.  Claiming *is* the acknowledgement — we
    deliberately do not wait for the tablet to confirm the paper came out.
    Acking after the fact would mean a dropped connection re-serves the row and
    prints a **second receipt with the same queue number**, which is a dispute
    with a customer standing at the counter.  A missing receipt is recoverable
    (Reprint already exists in admin); a duplicate is not.
    """
    branch = request.session_obj.branch
    now = djtz.now()
    lease_cutoff = now - timedelta(seconds=PRINT_CLAIM_LEASE_S)
    claimant = str(request.session_obj.id)

    _confirm_recent_payments(branch)

    claimable = (
        SelfOrder.objects
        .filter(branch=branch, status='paid', printed_at__isnull=True)
        .filter(Q(print_claimed_at__isnull=True) | Q(print_claimed_at__lt=lease_cutoff))
        .values_list('id', flat=True)
    )

    claimed_ids = []
    for so_id in list(claimable):
        # Conditional UPDATE: only one caller can flip a given row, so only one
        # tablet is ever told to print it.  rowcount is the arbiter.
        won = (
            SelfOrder.objects
            .filter(pk=so_id, status='paid', printed_at__isnull=True)
            .filter(Q(print_claimed_at__isnull=True) | Q(print_claimed_at__lt=lease_cutoff))
            .update(print_claimed_at=now, print_claimed_by=claimant, printed_at=now)
        )
        if won:
            claimed_ids.append(so_id)

    orders = (
        Order.objects
        .filter(self_order__id__in=claimed_ids)
        .prefetch_related('items')
    )
    return Response(OrderSerializer(orders, many=True).data)


@api_view(['GET'])
@require_session
def cs_slips_pending(request):
    """Kitchen slips this tablet should print for customer-service orders.

    Only a till signed in to the CS branch gets any.  Like
    :func:`self_orders_pending`, returning a slip *claims* it: a lost
    connection means CS asks for the slip again from the backoffice, never
    that the kitchen gets two.  See ``bravepos.cs_orders.claim_due_slips``.
    """
    from . import cs_orders
    return Response(cs_orders.claim_due_slips(
        request.session_obj.branch, request.session_obj.id,
        confirm=request.GET.get("confirm") == "1"))


@api_view(['POST'])
@require_session
def cs_slip_printed(request, order_id):
    """The tablet printed a CS slip handed out with ``?confirm=1``:
    ``{"claim": "<the slip's claim>"}``.  See ``cs_orders.confirm_slip_printed``."""
    from . import cs_orders
    try:
        result = cs_orders.confirm_slip_printed(request.session_obj.branch, order_id,
                                                (request.data or {}).get("claim"))
    except cs_orders.CsOrderError as exc:
        return Response({"detail": str(exc)}, status=400)
    return Response({"result": result})


@api_view(['GET'])
@require_session
def cs_slip_for_order(request, order_id):
    """The kitchen slip of the CS order a sale belongs to, for Re-print on the
    CS branch's tablet.  Read-only: the print queue is not touched.  404 when
    the sale is not a CS order's.  See ``cs_orders.slip_for_reprint``."""
    from . import cs_orders
    try:
        data = cs_orders.slip_for_reprint(request.session_obj.branch, order_id)
    except cs_orders.CsOrderError as exc:
        return Response({"detail": str(exc)}, status=400)
    if data is None:
        return Response({"detail": "This bill is not a CS order."}, status=404)
    return Response(data)


# ─── Order history filter choices ────────────────────────────────────────────
ORDER_FILTER_LOOKBACK_DAYS = 90


@api_view(['GET'])
@require_session
def order_filter_options(request):
    """The payment methods and staff names worth offering as filters: those on
    this branch's bills in the last 90 days, most used first."""
    from django.db.models import Count
    since = djtz.now() - timedelta(days=ORDER_FILTER_LOOKBACK_DAYS)
    recent = Order.objects.filter(branch=request.session_obj.branch, created_at__gte=since)

    def ranked(field):
        return [
            row[field] for row in
            recent.exclude(**{field: ''}).values(field)
            .annotate(n=Count('id')).order_by('-n', field)[:30]
        ]
    return Response({'payment_methods': ranked('payment_method'), 'staff': ranked('staff')})


# ─── Late self-order payments ("Refund due") ─────────────────────────────────
@api_view(['GET'])
@require_session
def self_orders_refund_due(request):
    """Late payments at this branch nobody has settled.  Open to every
    session: the list and its badge are for anyone at the counter; settling
    one needs ``settle_late_payments``."""
    rows = selforder.refund_due(request.session_obj.branch)
    return Response([selforder.late_payment_row(d) for d in rows])


def _by_hand(request) -> bool:
    """Only ``{"via": "beam"}`` sends the money back through Beam.  A bare POST
    is a till on an older bundle, whose button said "this only records it", so
    it still only records it: refunding again there could pay the customer
    twice."""
    try:
        data = request.data
    except Exception:  # noqa: BLE001 — unparseable or non-JSON body
        return True
    return not (hasattr(data, 'get') and data.get('via') == 'beam')


def _settle_late_payment(request, draft_id, action):
    if request.method != 'POST':
        return Response({'detail': 'POST required'}, status=405)
    staff = request.session_obj.staff
    denied = perm_denied(staff, 'settle_late_payments')
    if denied is not None:
        return denied
    branch = request.session_obj.branch
    try:
        if action == 'refunded':
            draft = selforder.mark_refunded(
                draft_id, staff.name, branch=branch, by_hand=_by_hand(request))
        else:
            order = selforder.make_order(draft_id, staff.name, branch=branch)
            draft = order.self_order
    except selforder.LatePaymentNotFound as e:
        return Response({'detail': str(e)}, status=404)
    except selforder.RefundFailed as e:
        # Beam said no; nothing recorded.  The till offers "Refunded by hand".
        return Response({'detail': str(e), 'refund_failed': True}, status=502)
    except selforder.LatePaymentError as e:
        return Response({'detail': str(e)}, status=409)
    return Response(selforder.late_payment_row(draft))


@api_view(['POST'])
@require_session
def self_order_mark_refunded(request, draft_id):
    return _settle_late_payment(request, draft_id, 'refunded')


@api_view(['POST'])
@require_session
def self_order_make_order(request, draft_id):
    return _settle_late_payment(request, draft_id, 'make_order')


# ─── Upsell suggestions ──────────────────────────────────────────────────────
# Serves the cashier's "goes well with…" strip.  Everything expensive happened
# in the ``mine_suggestions`` cron; this endpoint is a lookup, not a
# computation, and deliberately imports nothing from ``efficient_apriori`` —
# ``deploy.sh`` imports the whole URLconf as its go/no-go gate, so a
# module-scope import of a package missing from the box would abort a deploy.
# Confined to the management command, a missing package can only ever break a
# cron job, never the till.

# How many cart lines feed the lookup.  Every subset of size 1 and 2 becomes a
# key, so this bounds the ``__in`` list at 8 + 28 + 1 = 37 rather than letting a
# 20-line catering order generate 210.  The most recently added items are the
# strongest signal, so it is the *tail* that is kept.
SUGGESTION_CART_CAP = 8
SUGGESTION_MAX_LIMIT = 6
SUGGESTION_DEFAULT_LIMIT = 4

# Walked in this order, and only in this order: ``score`` is comparable within
# a kind but not across them (a popularity score is a bare frequency, a pair
# score is a lift).  A single global sort would let a popular muffin outrank a
# genuine pairing.
SUGGESTION_TIERS = ('rule', 'pair', 'popular')

SUGGESTION_REASONS = {
    'rule': 'often_together',
    'pair': 'often_together',
    'popular': 'popular',
}


def _suggestion_payload(product, reason, because_id='', because_name=''):
    """Shape one chip.

    Product-shaped on purpose — it matches the client's ``Product`` type field
    for field, so the strip can hand it straight to the existing memoised
    ``addToCart`` with no adapter.

    ``image_base64`` is deliberately absent: it is an unbounded TextField
    holding a data URI, and four of them would be a fat response on a till over
    shop wifi.  The client already holds every product in memory and hydrates
    the image from there.

    ``because_name`` is likewise left empty for mined rules.  Resolving it here
    would cost a whole extra query to fetch names the client already has —
    every one of those products is in its own cart.
    """
    return {
        'id': str(product.id),
        'name': product.name,
        'name_th': product.name_th,
        'price': product.price,
        'category_id': str(product.category_id) if product.category_id else None,
        'image_url': product.image_url or '',
        'is_favorite': product.is_favorite,
        'reason': reason,
        'because_id': because_id or None,
        'because_name': because_name,
    }


def _norm_name(name):
    """Match ``mine_suggestions._norm`` exactly, or nothing ever looks up."""
    return (name or '').strip().casefold()


def _antecedent_keys(cart_names):
    """Every size-1 and size-2 subset of the cart, as sorted "a|b" strings.

    Mirrors exactly how ``mine_suggestions`` writes the key, which is the whole
    reason the lookup can be one indexed ``__in`` instead of a scan.
    """
    keys = list(cart_names)
    for i, a in enumerate(cart_names):
        for b in cart_names[i + 1:]:
            keys.append('|'.join(sorted((a, b))))
    return keys


@api_view(['POST'])
@require_session
def suggestions(request):
    """Products to offer alongside what is already in the cart.

    POST rather than GET because the input is a *set*, not a resource
    identifier — eight UUIDs is a 300-character query string, and with no cache
    layer anywhere in this project (there is no CACHES block at all) a GET buys
    nothing back.  Non-mutating and idempotent regardless.

    Two queries in the common case, three on a branch cold enough to fall
    through to favourites.  Cheaper than ``/dashboard``, which materialises
    every order in its period.
    """
    branch = request.session_obj.branch

    if branch is not None and not branch.suggestions_enabled:
        # The kill switch. Answered honestly rather than with an empty list so
        # the admin screen can tell "switched off" from "nothing mined yet".
        return Response({'suggestions': [], 'source': 'off'})

    picked, source = pick_suggestions(
        branch, request.data.get('product_ids'), request.data.get('limit'))
    return Response({'suggestions': picked, 'source': source})


def pick_suggestions(branch, raw_ids, limit=None, sellable=None):
    """``(suggestions, source)`` for a cart — the till's strip and the
    self-order menu's "frequently bought together" both ask this.

    ``sellable(product)``, when given, is a further test every pick must pass.
    Self-order passes its own sold-out rule, so a slot is never spent on an
    item the menu would hide — the next pairing takes it instead."""
    ok = sellable or (lambda p: True)
    try:
        limit = int(limit or SUGGESTION_DEFAULT_LIMIT)
    except (TypeError, ValueError):
        limit = SUGGESTION_DEFAULT_LIMIT
    limit = max(1, min(limit, SUGGESTION_MAX_LIMIT))

    # Parse defensively: this runs on every cart change, and a malformed id
    # must degrade to "no suggestions" rather than 500 behind the sale.
    raw_ids = raw_ids or []
    if not isinstance(raw_ids, list):
        raw_ids = []
    cart_ids, seen = [], set()
    for raw in raw_ids:
        try:
            pid = uuid.UUID(str(raw))
        except (TypeError, ValueError):
            continue
        if pid not in seen:
            seen.add(pid)
            cart_ids.append(pid)
    cart_ids = cart_ids[-SUGGESTION_CART_CAP:]

    cart_set = set(cart_ids)

    # ── Query 1: name the cart, so pooled rules can be looked up ────────
    # Rules are keyed by product name rather than by a branch's own Product
    # row, which is what lets a pairing learned at one branch be served at
    # another.  The price is this translation step.
    cart_products = list(
        Product.objects.filter(branch=branch, id__in=cart_set)
        .only('id', 'name')
    )
    cart_names = []
    for p in cart_products:
        nm = _norm_name(p.name)
        if nm and nm not in cart_names:
            cart_names.append(nm)
    keys = _antecedent_keys(cart_names) + ['']   # '' is the popularity tier

    # ── Query 2: the mined rules ────────────────────────────────────────
    # branch=NULL carries the shop-wide pairings, branch=<this one> its own
    # popularity. Hits Index(branch, antecedent_key, -score).
    rows = list(
        SuggestionRule.objects
        .filter(Q(branch=branch) | Q(branch__isnull=True))
        .filter(antecedent_key__in=keys)
        .exclude(consequent_name__in=cart_names)
        .order_by('-score')[:80]
    )

    # ── Query 3: the admin's own instructions ───────────────────────────
    overrides = list(
        SuggestionOverride.objects
        .filter(branch=branch, active=True)
        .filter(Q(trigger_id__isnull=True) | Q(trigger_id__in=cart_set))
        .select_related('product', 'trigger')
        .order_by('sort_order', 'created_at')
    )
    # Blocks are applied *before* anything is picked, so a blocked product can
    # never consume a slot a usable suggestion would have taken.  A block also
    # beats a pin when an admin has set both: they contradict each other, and
    # "never do this" is the safer half to honour.
    blocked = {o.product_id for o in overrides if o.mode == 'block'}

    picked, chosen_ids, source = [], set(cart_set | blocked), ''

    for o in overrides:
        if (o.mode != 'pin' or o.product_id in chosen_ids or not o.product.active
                or not ok(o.product)):
            continue
        picked.append(_suggestion_payload(
            o.product, 'pinned',
            because_id=str(o.trigger_id) if o.trigger_id else '',
            # Free here — select_related already loaded it.
            because_name=o.trigger.name if o.trigger_id else '',
        ))
        chosen_ids.add(o.product_id)
        source = source or 'pinned'
        if len(picked) >= limit:
            break

    by_kind = {tier: [] for tier in SUGGESTION_TIERS}
    for row in rows:
        by_kind.setdefault(row.kind, []).append(row)

    # ── Query 4: resolve suggested names to THIS branch's catalogue ─────
    # The filter is the point of the whole design: a pooled rule can only ever
    # surface something the serving branch actually stocks, is still selling,
    # and has not run out of.
    wanted = {r.consequent_name for r in rows}
    local = {}
    if wanted:
        for p in Product.objects.filter(branch=branch, active=True):
            nm = _norm_name(p.name)
            if nm in wanted and nm not in local:
                if p.par_level and p.par_level > 0 and (p.stock or 0) <= 0:
                    continue          # tracked and out of stock — unsellable
                if not ok(p):
                    continue
                local[nm] = p

    # Which cart item triggered a single-item rule, for the "goes with" label.
    trigger_by_name = {_norm_name(p.name): p for p in cart_products}

    for tier in SUGGESTION_TIERS:
        for row in by_kind.get(tier, []):
            if len(picked) >= limit:
                break
            product = local.get(row.consequent_name)
            if product is None or product.id in chosen_ids:
                continue
            trigger = (trigger_by_name.get(row.antecedent_key)
                       if row.antecedent_size == 1 else None)
            picked.append(_suggestion_payload(
                product,
                SUGGESTION_REASONS.get(row.kind, 'popular'),
                # Only a single-item antecedent names one thing the chip can
                # point at; {Latte, Croissant} → Cookie has no single "because".
                because_id=str(trigger.id) if trigger is not None else '',
                because_name=trigger.name if trigger is not None else '',
            ))
            chosen_ids.add(product.id)
            source = source or tier
        if len(picked) >= limit:
            break

    # ── Query 3: cold start ─────────────────────────────────────────────
    # Only when nothing above produced anything — a branch that opened this
    # morning.  ``is_favorite`` is the shop's own hand-picked answer to "what
    # do I show when I know nothing", already in the data model.
    if not picked:
        favourites = (
            Product.objects
            .filter(branch=branch, active=True, is_favorite=True)
            .exclude(id__in=chosen_ids)
            .order_by('sort_order', 'name')
        )
        picked = [_suggestion_payload(p, 'popular')
                  for p in favourites if ok(p)][:limit]
        source = 'none'

    return picked, source or 'none'


@api_view(['GET'])
@require_admin
def suggestions_status(request):
    """Is the miner actually producing anything?

    The one question an admin asks of this feature, and without an answer the
    empty-strip case is indistinguishable from a broken one.  Surfaced in
    Settings → Suggestions.
    """
    branch = request.session_obj.branch
    rows = SuggestionRule.objects.filter(branch=branch)
    counts = {tier: 0 for tier in SUGGESTION_TIERS}
    latest = None
    for kind, generated_at in rows.values_list('kind', 'generated_at'):
        counts[kind] = counts.get(kind, 0) + 1
        if latest is None or generated_at > latest:
            latest = generated_at
    return Response({
        'enabled': bool(branch is None or branch.suggestions_enabled),
        'rules': counts.get('rule', 0),
        'pairs': counts.get('pair', 0),
        'popular': counts.get('popular', 0),
        'generated_at': latest,
    })


class SuggestionOverrideViewSet(BranchScopedMixin, viewsets.ModelViewSet):
    """Admin pins and blocks.

    Readable by any session so the POS could show why a chip is there; writable
    only by an admin, because a pin is a merchandising decision the whole shop
    then sees.  Same gating shape as ``BranchViewSet``.
    """
    queryset = SuggestionOverride.objects.all().select_related('product', 'trigger')
    serializer_class = SuggestionOverrideSerializer

    def _require_admin(self):
        sess = getattr(self.request, 'session_obj', None)
        if sess is None:
            from rest_framework.exceptions import NotAuthenticated
            raise NotAuthenticated('Session required.')
        if sess.staff is None or sess.staff.role != 'admin':
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Admin role required to edit suggestions.')

    def create(self, request, *args, **kwargs):
        self._require_admin()
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        self._require_admin()
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        self._require_admin()
        return super().partial_update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        self._require_admin()
        return super().destroy(request, *args, **kwargs)
