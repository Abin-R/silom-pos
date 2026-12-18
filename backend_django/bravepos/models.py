"""Brave POS models — mirror the MongoDB collections used by the legacy FastAPI
backend, but normalised into SQL tables.  Every model lives under the
``bravepos`` app label, so the underlying table is named ``bravepos_<model>``
and cannot collide with the other Django apps that share the production DB.

UUID primary keys preserve the existing API shape — the frontend already sends
and expects string UUIDs everywhere, so no client-side changes are needed when
we swap the backend.
"""
from __future__ import annotations

import datetime
import secrets
import uuid
from decimal import Decimal

from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

# The one definition of how a phone number is written down.  customers.py takes
# its models as arguments and imports nothing from here, so this cannot cycle.
from .customers import to_e164


# ─── Staff (email/password auth) ────────────────────────────────────────────
class Staff(models.Model):
    """A POS user who logs in with email + password.

    NOT using Django's built-in ``auth_user`` — we share that table with
    other apps in the same Postgres, and our role/branch model is custom.
    All Brave POS auth lives in this ``bravepos_staff`` table.
    """
    # "cashier" is shown as *Manager* on the backoffice Users page: the same
    # value is a till cashier on the Staff page, and the Android app reads it,
    # so the label changed and the stored value did not. "viewer" is a
    # backoffice-only, read-only reports account — never listed on the till's
    # PIN picker and refused by both till login endpoints. "packer" is the
    # same kind of backoffice-only login, limited to the dashboard and the
    # Check stock documents (which it may create, edit and delete).
    # "logistic" is another backoffice-only login that opens the Ninja
    # delivery windows and Delivery dates pages, plus the same Customer orders
    # pages as "cs". "stock_supervisor" is a backoffice-only login
    # that asks the central kitchen for stock — the Request production page
    # and its history, nothing else. "cs" is a customer-service agent: a
    # backoffice-only login to the Customer orders pages (take order, orders,
    # drivers), one per agent so every order says who took it.
    ROLE_CHOICES = [
        ("admin", "Admin"),
        ("cashier", "Cashier"),
        ("viewer", "Viewer"),
        ("packer", "Packer"),
        ("logistic", "Logistic"),
        ("stock_supervisor", "Stock supervisor"),
        ("cs", "Customer service"),
    ]
    # Roles that sign in to the backoffice only: refused by both till login
    # endpoints and never offered on the till's PIN picker.
    BACKOFFICE_ONLY_ROLES = ("viewer", "packer", "logistic", "stock_supervisor", "cs")
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(unique=True)
    # Backoffice sign-in accepts EITHER this username or the email above — the
    # login page defaults to username and has a button to switch the field to
    # email. Nullable (not blank="") because the column is unique: Postgres
    # allows many NULLs but only one "". Auto-provisioned PIN staff have none.
    username = models.CharField(
        max_length=64, unique=True, null=True, blank=True, db_index=True,
    )
    password_hash = models.CharField(max_length=256)
    # PIN is the only credential the in-app login uses. Email/password remain
    # in the schema so a Django-admin/script-driven flow can still seed staff,
    # but the cashier-facing PIN pad never touches them.
    pin_hash = models.CharField(max_length=256, blank=True, default="")
    # Encrypted copy of the till PIN so an admin can read it back on the
    # staff page (see pin_vault). Blank for PINs set before it existed.
    pin_encrypted = models.TextField(blank=True, default="")
    name = models.CharField(max_length=120)
    role = models.CharField(max_length=16, choices=ROLE_CHOICES, default="cashier")
    branches = models.ManyToManyField(
        "Branch", related_name="staff", blank=True,
    )
    # Can this account sign in to the web backoffice? The POS PIN pad ignores
    # this flag entirely — it only gates `backoffice.auth_backend.StaffBackend`.
    # Migration 0028 backfills True for every pre-existing row so nobody is
    # locked out; new PIN staff added from the Staff page default to False.
    backoffice_access = models.BooleanField(default=False)
    # Till permissions ticked on the Staff page — see bravepos.permissions.
    # NULL = never customised, so the role's defaults apply.
    permissions = models.JSONField(null=True, blank=True, default=None)
    # A CS agent's address in Chatwoot (the chat inbox), which can differ from
    # their sign-in.  The agent daily report matches chats to the orders this
    # agent took by it.
    chatwoot_email = models.EmailField(blank=True, default="")
    last_login_at = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return f"{self.name} <{self.email}>"

    @property
    def login_id(self) -> str:
        """What the user types to sign in — username when set, else email."""
        return self.username or self.email

    # ── Password helpers ──
    def set_password(self, plain: str) -> None:
        self.password_hash = make_password(plain)

    def check_password(self, plain: str) -> bool:
        return check_password(plain, self.password_hash)

    # ── Django auth duck-typing ──
    # The backoffice's `django.contrib.auth` machinery expects `request.user`
    # to look like Django's User. We stay off the shared `auth_user` table
    # (see [[reference-bravepos-deploy]] — Postgres is shared with `home`
    # and `instamator_app`, which rewrite that table). Instead the custom
    # `backoffice.auth_backend.StaffBackend` returns Staff instances, and
    # the properties below let @login_required / templates treat them as
    # regular users.
    is_authenticated = True
    is_anonymous = False

    @property
    def is_active(self):
        return self.active

    @property
    def is_staff(self):
        return True

    @property
    def is_superuser(self):
        return self.role == "admin"

    def get_username(self):
        return self.login_id

    def get_session_auth_hash(self):
        from django.utils.crypto import salted_hmac
        return salted_hmac(
            "backoffice.auth.Staff.get_session_auth_hash",
            self.password_hash or "",
        ).hexdigest()

    # ── PIN helpers (4-digit numeric; hashed for checking, encrypted for display) ──
    def set_pin(self, plain: str) -> None:
        from .pin_vault import seal
        self.pin_hash = make_password(plain)
        self.pin_encrypted = seal(plain)

    def current_pin(self):
        """The till PIN in plain digits, or None if it was set before PINs
        were stored reversibly."""
        from .pin_vault import unseal
        return unseal(self.pin_encrypted)

    def check_pin(self, plain: str) -> bool:
        if not self.pin_hash:
            return False
        return check_password(plain, self.pin_hash)

    # ── Till permissions ──
    def effective_permissions(self):
        from .permissions import effective
        return effective(self)

    # Not ``has_perm`` — that name belongs to Django's auth duck-typing above.
    def can(self, key: str) -> bool:
        from .permissions import has_perm
        return has_perm(self, key)


class BranchSession(models.Model):
    """An active login at a branch.

    Multiple staff (e.g. an admin phone + a cashier phone) can be signed in
    to the same branch at once — one row per device/login.  A given *staff*
    account is still limited to one active session at a time (enforced in the
    login views), so the same identity can't be held on two devices.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="sessions",
    )
    staff = models.ForeignKey(
        Staff, on_delete=models.CASCADE, related_name="sessions",
    )
    token = models.CharField(max_length=64, unique=True, db_index=True)
    # Random id the tablet keeps for its lifetime (frontend lib/deviceId).
    # Lets the same tablet reclaim a session it failed to log out of, while a
    # different tablet is still refused. Blank on logins from older apps.
    device_id = models.CharField(max_length=64, blank=True, default="")
    opened_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-opened_at"]

    @staticmethod
    def new_token() -> str:
        # 64 hex chars (256 bits) — opaque, secret, generated server-side.
        return secrets.token_hex(32)


# ─── Branches ───────────────────────────────────────────────────────────────
# The branch register (region, type, open/close dates, …) came over from the
# BRANCH_MASTER sheet that the shopify_django_app admin kept.  Choice values are
# copied from there verbatim so an export from either side lines up.
BRANCH_REGION_CHOICES = [("BKK", "BKK"), ("Upcountry", "Upcountry")]
BRANCH_TYPE_CHOICES = [("Permanent", "Permanent"), ("Pop-Up", "Pop-Up")]
BRANCH_LOCATION_TYPE_CHOICES = [
    ("Mall", "Mall"),
    ("Community_Mall", "Community Mall"),
    ("Stand_Alone", "Stand Alone"),
    ("Cafe_Sharing", "Cafe Sharing"),
]
BRANCH_DELIVERY_CHOICES = [("No", "No"), ("Grab", "Grab")]
BRANCH_POS_TYPE_CHOICES = [("SilomPOS", "SilomPOS"), ("BravePOS", "BravePOS"), ("-", "- (no POS)")]
BRANCH_PHONE_SHOP = "Shop"
BRANCH_PHONE_TYPE_CHOICES = [(BRANCH_PHONE_SHOP, "Shop phone"), ("WiFi", "Wi-Fi router SIM")]

BRANCH_STATUS_UPCOMING = "Upcoming"
BRANCH_STATUS_ACTIVE = "Active"
BRANCH_STATUS_CLOSED = "Closed"
BRANCH_STATUS_CHOICES = [
    (BRANCH_STATUS_UPCOMING, "Upcoming"),
    (BRANCH_STATUS_ACTIVE, "Active"),
    (BRANCH_STATUS_CLOSED, "Closed"),
]


def branch_register_status(open_date, close_date, today=None) -> str:
    """Upcoming / Active / Closed from a branch's open and close dates.

    The same rule the BRANCH_MASTER sheet and shopify's ``PosBranch`` use:
    inclusive at both ends, so a branch is Active on its open date and still
    Active on its close date.  No open date → "" (undated).

    Worked out on every read rather than stored, so it can never go stale as
    the days pass.  It says nothing about ``Branch.active``, which is the till
    login switch and is set by hand.
    """
    if not open_date:
        return ""
    today = today or timezone.localdate()
    if today < open_date:
        return BRANCH_STATUS_UPCOMING
    if close_date and today > close_date:
        return BRANCH_STATUS_CLOSED
    return BRANCH_STATUS_ACTIVE


class BranchQuerySet(models.QuerySet):
    def with_register_status(self, status, today=None):
        """Branches whose date-derived status is ``status`` ("" = undated)."""
        today = today or timezone.localdate()
        if status == BRANCH_STATUS_UPCOMING:
            return self.filter(open_date__gt=today)
        if status == BRANCH_STATUS_CLOSED:
            return self.filter(open_date__lte=today, close_date__lt=today)
        if status == BRANCH_STATUS_ACTIVE:
            return self.filter(open_date__lte=today).filter(
                models.Q(close_date__isnull=True) | models.Q(close_date__gte=today))
        if status == "":
            return self.filter(open_date__isnull=True)
        return self

    def on_till(self, today=None):
        """Branches the tills list and accept sign-ins for.

        Till login on, and today inside the open/close dates (inclusive).  A
        blank date doesn't limit that side, so an undated branch is governed by
        the till login switch alone.  Nothing is written as the dates pass:
        the branch drops off the tills the day after its close date and comes
        back if the close date is moved later.
        """
        return self.filter(active=True).filter(current_history_q("open_date", "close_date", today))


def current_history_q(start_field: str, end_field: str, today=None, prefix: str = "") -> models.Q:
    """History rows in force today: started (or undated) and not yet ended."""
    today = today or timezone.localdate()
    s, e = prefix + start_field, prefix + end_field
    return (
        (models.Q(**{f"{s}__isnull": True}) | models.Q(**{f"{s}__lte": today}))
        & (models.Q(**{f"{e}__isnull": True}) | models.Q(**{f"{e}__gte": today}))
    )


class Branch(models.Model):
    """A physical shop location.  Each tablet/POS terminal is assigned to one
    branch at login time.  Sales, shifts, etc. will eventually carry a branch
    FK; we keep the model nullable in those relations during the rollout so
    existing data isn't broken."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120, unique=True)
    code = models.CharField(max_length=16, blank=True, default="")  # optional short code
    address = models.TextField(blank=True, default="")
    # SilomPOS-style split: shown as two free-form lines on the Shop page
    # and printed on the per-branch receipt. The legacy `address` blob is
    # kept in sync on save for older callers that still read it.
    address_line_1 = models.CharField(max_length=200, blank=True, default="")
    address_line_2 = models.CharField(max_length=200, blank=True, default="")
    phone = models.CharField(max_length=32, blank=True, default="")
    tax_id = models.CharField(max_length=64, blank=True, default="")
    pos_id = models.CharField(max_length=64, blank=True, default="")
    # The merchant ID this branch's Grab outlet goes by (e.g. "3-C2M2RUXENZCZGT").
    # Setting it lets staff create products on that outlet (bravepos.channels)
    # and, when settings.GRAB_STOCK_SYNC_ENABLED is on (it is off), syncs the
    # branch's stock with Grab; blank means neither.  ``grab_linked_at`` is when it was set:
    # Grab orders placed before then are never deducted.
    grab_merchant_id = models.CharField(max_length=32, blank=True, default="")
    grab_linked_at = models.DateTimeField(null=True, blank=True)
    logo_url = models.TextField(blank=True, default="")
    open_time = models.CharField(max_length=8, default="09:00")
    close_time = models.CharField(max_length=8, default="22:00")
    # Peak payment account code used on this branch's consolidated receipts.
    # The default "BSV003" is Peak's generic payment method code; a branch
    # configured with a real chart-of-accounts code (e.g. "113105") is sent as
    # an ``accountCode`` instead.  See ``peak._payment_method``.
    peak_account_code = models.CharField(max_length=32, blank=True, default="BSV003")

    # Per-branch on/off switch for customer self-ordering — the feature flag for
    # a staged rollout AND the instant kill switch.  Default False, so deploying
    # the code exposes NO branch (biohouse included) until it is turned on here.
    # ``/api/branches`` is public and leaks branch ids, so this flag — not URL
    # obscurity — is what keeps self-ordering closed on a branch.
    self_order_enabled = models.BooleanField(default=False)

    # Unused since 2026-11-10: the minimum is per product now
    # (``Product.counter_stock``).  Kept for one release so the running code
    # never queries a dropped column mid-deploy; remove in the next migration.
    self_order_min_stock = models.PositiveIntegerField(default=0)

    # Per-branch on/off switch for the cashier upsell strip.  Defaults False so
    # deploying the code exposes NO branch until someone turns it on — the
    # rollout is "test branch first", and a flag that defaults on would put
    # suggestions in front of paying customers the moment this merges.
    # Same shape, and same reasoning, as self_order_enabled above.
    suggestions_enabled = models.BooleanField(default=False)

    # Per-branch switch for preset discounts at the till (see DiscountType).
    # Off, the cart-item screen keeps its free ฿/% discount box exactly as
    # before; on, the cashier picks a preset from a dropdown, and the free box
    # moves behind "Other", which needs a written reason and raises a SeaTalk
    # alert when the sale goes through.  Default False for the same
    # test-branch-first reason as the two flags above.
    discount_types_enabled = models.BooleanField(default=False)

    # Per-branch switch for the shared queue.  On, counter sales and self-orders
    # draw from one daily count, so a number is only ever called once, and the
    # slip prints the order type above it.  Off, the two count separately and
    # the slip prints no order type.  Default False for the same
    # test-branch-first reason as the flags above.
    common_queue_enabled = models.BooleanField(default=False)

    # Production lead time: how many days before a delivery this branch's
    # production request locks, at the shop's cut-off time.  1 is the original
    # rule (the evening before).  Set by logistics on the Delivery dates page;
    # this is the displayed value, and ``ProductionLeadTime`` keeps the history
    # that stops a change from reopening a date that has already closed.
    production_lead_days = models.PositiveSmallIntegerField(default=1)

    # ── CRM link ───────────────────────────────────────────────────────
    # This branch's id in the Rolling Pinn CRM (crm.rollingpinn.com), which
    # keeps a copy of the branch list.  BravePOS manages branches since
    # 2026-12: saving the branch form creates the CRM copy and links it here,
    # and sends a rename or an active change (``bravepos.crm_branch_sync``).
    #
    # Nullable and unique-where-set, on purpose.  Null is "not linked", which
    # is where every branch that predates this starts and is a perfectly
    # workable state.  Unique because two
    # tills claiming to be the same CRM shop would file their trade under one
    # another, which is the same failure the pos_id constraint exists to stop.
    crm_branch_id = models.PositiveIntegerField(null=True, blank=True)

    # RETIRED 2026-12-01 — nothing reads this column any more.  A linked
    # branch inside CRM_BRANCHES always does loyalty (``loyalty.enabled_for``);
    # the tick was removed from the backoffice.  Left in place rather than
    # dropped by a migration.  What follows is the original rationale.
    #
    # Loyalty at the till is a *separate* switch from the link above.
    # ``crm_branch_id`` states a fact — which CRM shop this is — and is true
    # whether or not a till ever calls the loyalty API.  This one says whether
    # the till should look a chosen customer up, show their rewards, and file
    # the finished sale for points.
    #
    # Default False, so deploying the code changes nothing anywhere until a
    # branch is ticked, and unticking is the kill switch for a CRM that has
    # started timing out — the loyalty call sits inside the checkout POST, so
    # this is the one control that gets a slow CRM out of the cashier's way.
    #
    # Only has effect where ``crm_branch_id`` is set: an order filed without a
    # branch would land in the CRM attributed to no shop at all.
    crm_loyalty_enabled = models.BooleanField(default=False)

    # ── Per-branch payment credentials ─────────────────────────────────
    # Every branch holds its own Beam/Omise credentials and its own test/live
    # lane; ``gateways.resolve_payment_config`` reads them straight off the
    # branch.  New branches are seeded from the shop ``Settings`` row (see
    # ``signals.seed_branch_payment``), which is a *template*: editing it later
    # does NOT reach back into branches that already exist, so a change there
    # can never silently redirect money at a shop that is already trading.
    #
    # ``beam_sandbox`` is that lane, and is set once in the backoffice.  A branch
    # is either a permanent test branch or a permanent live one — there is no
    # flipping back and forth, and the POS app deliberately has no UI for it.
    #
    # Secrets never leave the backoffice: neither BranchSerializer (the public
    # /branches feed the login screen reads) nor /api/settings exposes them.
    beam_merchant_id = models.CharField(max_length=128, blank=True, default="")
    beam_api_key = models.CharField(max_length=256, blank=True, default="")
    beam_sandbox = models.BooleanField(default=True)
    beam_card_fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=3.65)
    omise_public_key = models.CharField(max_length=128, blank=True, default="")
    omise_secret_key = models.CharField(max_length=128, blank=True, default="")
    omise_fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=3.65)

    # ── Branch register ────────────────────────────────────────────────
    # Master data from the BRANCH_MASTER sheet (shopify_django_app's
    # BranchMaster).  All optional: branches that predate it start blank.
    # ``branch_code`` is its own field, not ``code``: ``code`` is already the
    # staff-login slug and the consolidation key, and must not change under them.
    branch_code = models.CharField(max_length=32, blank=True, default="")   # BR-2026-0001
    region = models.CharField(max_length=20, choices=BRANCH_REGION_CHOICES, blank=True, default="")
    branch_type = models.CharField(max_length=20, choices=BRANCH_TYPE_CHOICES, blank=True, default="")
    location_type = models.CharField(
        max_length=20, choices=BRANCH_LOCATION_TYPE_CHOICES, blank=True, default="")
    delivery_platform = models.CharField(
        max_length=50, choices=BRANCH_DELIVERY_CHOICES, blank=True, default="")
    open_date = models.DateField(null=True, blank=True)
    close_date = models.DateField(null=True, blank=True)
    # The SilomPOS branch objectId.  Silom reuses a branch for the next
    # location, so the id moves with it — hence unique-when-set, not a key.
    silom_branch_id = models.CharField(max_length=50, blank=True, default="")
    # GP the location charges this branch: a percentage of sales (``gp_rate``,
    # e.g. 25.00 = 25 %) and/or a fixed amount in THB (``gp_fix``).  Null is
    # "not set", which is not the same as an agreed GP of 0.
    gp_rate = models.DecimalField("GP rate (%)", max_digits=5, decimal_places=2,
                                  null=True, blank=True)
    gp_fix = models.DecimalField("GP fix (THB)", max_digits=12, decimal_places=2,
                                 null=True, blank=True)

    active =models.BooleanField(default=True)
    # A branch kept for trying things out, not a shop ("test branch (IND)",
    # "test branch (TH)").  Ticked on the branch edit page.  Alerts that are
    # about how a shop is run leave it out — see periodic_check_alerts.
    is_test = models.BooleanField("Test branch", default=False)
    # The customer-service team's branch ("Biohouse CS team"): orders keyed in
    # the backoffice's take-order page are rung up here (see ``CsOrder``).  A
    # branch like any other — its products, stock, PEAK consolidation and CRM
    # shop are its own — except that its till is read-only: one tablet prints
    # the CS kitchen slips and may change nothing (see
    # bravepos_api.middleware.CsTillReadOnlyMiddleware).  Ticked on the edit page.
    is_cs = models.BooleanField("CS team branch", default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)

    objects = BranchQuerySet.as_manager()

    @property
    def register_status(self) -> str:
        return branch_register_status(self.open_date, self.close_date)

    @property
    def outside_dates(self) -> bool:
        """Today is before the open date or after the close date — the till
        hides this branch whatever the till login switch says (on_till)."""
        today = timezone.localdate()
        return bool((self.open_date and today < self.open_date)
                    or (self.close_date and today > self.close_date))

    @property
    def shows_on_till(self) -> bool:
        return bool(self.active) and not self.outside_dates

    class Meta:
        ordering = ["name"]
        constraints = [
            # The register's key — the BR-code the other sheets join on.
            models.UniqueConstraint(
                fields=["branch_code"],
                condition=~models.Q(branch_code=""),
                name="branch_code_register_unique_when_set",
            ),
            models.UniqueConstraint(
                fields=["silom_branch_id"],
                condition=~models.Q(silom_branch_id=""),
                name="branch_silom_id_unique_when_set",
            ),
            # The POS ID is the machine number the Revenue Department issues to
            # one till, and it is printed on that till's tax invoices — two
            # branches sharing one would be filing each other's sales.  Blank is
            # exempt: a branch that has not been registered yet has no number,
            # and any number of branches may be in that state (they simply
            # cannot issue a full tax invoice — see the POS Reprint menu).
            models.UniqueConstraint(
                fields=["pos_id"],
                condition=~models.Q(pos_id=""),
                name="branch_pos_id_unique_when_set",
            ),
            # One Grab outlet is one POS branch, or a Grab order could be taken
            # off the wrong branch's shelf.  Blank is exempt: most branches are
            # not on Grab.
            models.UniqueConstraint(
                fields=["grab_merchant_id"],
                condition=~models.Q(grab_merchant_id=""),
                name="branch_grab_merchant_id_unique_when_set",
            ),
            # One CRM shop is one POS branch.  Null is exempt and is where a
            # branch starts: not every branch has to be linked, and the ones
            # that predate the link are all in that state.
            models.UniqueConstraint(
                fields=["crm_branch_id"],
                condition=models.Q(crm_branch_id__isnull=False),
                name="branch_crm_id_unique_when_set",
            ),
        ]

    def __str__(self) -> str:
        return self.name


class BranchHistoryQuerySet(models.QuerySet):
    def current(self, today=None):
        model = self.model
        return self.filter(current_history_q(model.START_FIELD, model.END_FIELD, today))


class BranchLocation(models.Model):
    """Where in the mall a branch sits (the BRANCH_DETAILS sheet tab).

    Dated, so a branch that moves floor gets a new row rather than an
    overwrite.  Rows are never deleted from the backoffice — history is closed
    with a close date instead.
    """
    START_FIELD, END_FIELD = "open_date", "close_date"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="locations")
    floor = models.CharField(max_length=10, blank=True, default="")     # G, 1, 2 or "-"
    zone = models.CharField(max_length=100, blank=True, default="")     # "Public Market"
    open_date = models.DateField(null=True, blank=True)
    close_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = BranchHistoryQuerySet.as_manager()

    class Meta:
        ordering = ["branch__name", "open_date", "created_at"]

    def __str__(self) -> str:
        return f"{self.branch_id} floor {self.floor or '-'}"


class BranchManager(models.Model):
    """Who runs a branch, and when (the BRANCH_MANAGERS sheet tab).

    One manager covers several branches and a branch changes manager over
    time, so each row is one assignment bounded by start/end date.  Not a
    login: till and backoffice accounts are ``Staff``.  Never deleted from the
    backoffice — an assignment that ends gets an end date.
    """
    START_FIELD, END_FIELD = "start_date", "end_date"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="managers")
    manager_name = models.CharField(max_length=100, blank=True, default="")
    manager_email = models.EmailField(max_length=254, blank=True, default="")
    manager_phone = models.CharField(max_length=20, blank=True, default="")
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = BranchHistoryQuerySet.as_manager()

    class Meta:
        ordering = ["branch__name", "start_date", "created_at"]
        indexes = [models.Index(fields=["manager_email"])]

    def __str__(self) -> str:
        return f"{self.branch_id} {self.manager_name or '-'}"


class BranchPosHistory(models.Model):
    """Which POS a branch rings up on, and the name it carries there (the
    BRANCH_POS sheet tab) — e.g. "Central World" on SilomPOS until the move to
    BravePOS.  Unrelated to ``Branch.pos_id`` (the Revenue Department number).
    """
    START_FIELD, END_FIELD = "start_date", "end_date"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="pos_history")
    pos_name = models.CharField(max_length=200, blank=True, default="", db_index=True)
    pos_type = models.CharField(max_length=20, choices=BRANCH_POS_TYPE_CHOICES, blank=True, default="")
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = BranchHistoryQuerySet.as_manager()

    class Meta:
        verbose_name_plural = "branch POS history"
        ordering = ["branch__name", "start_date", "created_at"]

    def __str__(self) -> str:
        return f"{self.branch_id} {self.pos_type or '-'}: {self.pos_name or '-'}"


class BranchPhone(models.Model):
    """A phone number a branch has, and when: the shop's own phone, or the SIM
    in its Wi-Fi router (which accounting pays a monthly bill for).

    Dated like the other history tables, so a number that changes gets an end
    date and a new row rather than an overwrite.  ``Branch.phone`` keeps a
    copy of the current shop phone (``current_branch_phone``) for the API and
    the other apps that read the branch table.
    """
    START_FIELD, END_FIELD = "start_date", "end_date"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="phones")
    phone_number = models.CharField(max_length=32, blank=True, default="", db_index=True)
    phone_type = models.CharField(max_length=10, choices=BRANCH_PHONE_TYPE_CHOICES,
                                  default=BRANCH_PHONE_SHOP)
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = BranchHistoryQuerySet.as_manager()

    class Meta:
        ordering = ["branch__name", "start_date", "created_at"]

    def __str__(self) -> str:
        return f"{self.branch_id} {self.phone_type}: {self.phone_number or '-'}"


def current_branch_phone(rows, today) -> str:
    """The shop phone in force on ``today`` among ``rows`` (BranchPhone rows,
    saved or not): the one that started last, a row not yet saved counting as
    the newest.  ``""`` when there is none."""
    def in_force(r):
        return (r.phone_type == BRANCH_PHONE_SHOP and r.phone_number
                and (r.start_date is None or r.start_date <= today)
                and (r.end_date is None or r.end_date >= today))

    def newest(r):
        unsaved = r._state.adding
        return (r.start_date or datetime.date.min, unsaved,
                0.0 if unsaved or r.created_at is None else r.created_at.timestamp())

    current = sorted((r for r in rows if in_force(r)), key=newest, reverse=True)
    return current[0].phone_number if current else ""


# ─── Shop directory ──────────────────────────────────────────────────────────
class ParentCategory(models.Model):
    """The top level of the two-level catalogue: a group of categories (e.g.
    "Bakery" over "Croissants" and "Cookies").  Products still point only at
    a Category; their group is ``product.category.parent_category``.
    Backoffice-only for now — the till's category API does not carry it."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="parent_categories",
    )
    name = models.CharField(max_length=120)
    name_th = models.CharField(max_length=120, blank=True, default="")
    order = models.IntegerField(default=0)

    class Meta:
        ordering = ["order", "name"]
        indexes = [models.Index(fields=["branch"])]

    def __str__(self) -> str:
        return self.name


class Category(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="categories",
        null=True, blank=True,  # nullable for migration backfill; enforced at app level
    )
    # SET_NULL: deleting a parent leaves its categories (and their products)
    # in place, just ungrouped.
    parent_category = models.ForeignKey(
        ParentCategory, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="categories",
    )
    name = models.CharField(max_length=120)
    name_th = models.CharField(max_length=120, blank=True, default="")
    color = models.CharField(max_length=16, default="#00B14F")
    order = models.IntegerField(default=0)
    source = models.CharField(max_length=64, blank=True, default="")  # e.g. "Grabfood"
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["order", "name"]
        indexes = [models.Index(fields=["branch"])]

    def __str__(self) -> str:
        return self.name


class Unit(models.Model):
    """A unit of measure (e.g. BOX, Piece, KG, ชิ้น) a product is counted in.
    Mirrors the SilomPOS Unit list — name + active flag, with a last-updated
    timestamp shown in the management table."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="units",
        null=True, blank=True,  # nullable: shared units aren't branch-scoped
    )
    name = models.CharField(max_length=64)
    order = models.IntegerField(default=0)
    active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "name"]
        indexes = [models.Index(fields=["branch"])]

    def __str__(self) -> str:
        return self.name


class Product(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # What the catalogue's "Newest" sort orders by — the id is a random UUID,
    # so it says nothing about age.  Null for every product that existed
    # before this column did (2026-11-11): their creation was never recorded.
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="products",
        null=True, blank=True,
    )
    name = models.CharField(max_length=200)
    name_th = models.CharField(max_length=200, blank=True, default="")
    category = models.ForeignKey(
        Category, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="products",
    )
    unit = models.ForeignKey(
        Unit, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="products",
    )
    price = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    stock = models.IntegerField(default=0)
    # Reorder point: the on-hand level below which the backoffice flags this
    # product as needing a delivery. 0 means "not tracked" — the default, so
    # every existing product stays silent until someone sets a level for it.
    # Cannot be derived from sales history: how much stock is "enough"
    # depends on lead time and shelf life, which only the shop knows.
    par_level = models.IntegerField(default=0)
    # Stock for counter order: units kept back from self-order.  At or below
    # this the QR menu still lists the product but sends the customer to the
    # counter, and a QR order can never take stock below it.  The till is not
    # limited.  0 keeps nothing back.  Not ``par_level``, which is when to
    # reorder.
    counter_stock = models.PositiveIntegerField(default=3)
    # Days the product stays sellable after it is made. Null means nobody has
    # set one; 0 is a real answer (sell the same day), so it cannot stand in
    # for "not set" the way par_level's 0 does.
    shelf_life = models.PositiveIntegerField(null=True, blank=True)
    sku = models.CharField(max_length=64, blank=True, default="")
    # The Shopster product ID (labelled so everywhere a person sees it).  It is
    # what matches one branch's copy of a product to another's, ahead of the
    # name, so it is unique among a branch's on-sale products — see
    # ``product_barcode_unique_on_sale``.  Removed rows are exempt: old
    # duplicates live there and keep their history.  Blank is allowed by the
    # database for rows from before it was required; every form requires it.
    barcode = models.CharField(max_length=64, blank=True, default="")
    image_url = models.TextField(blank=True, default="")
    image_base64 = models.TextField(blank=True, default="")
    is_favorite = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    # True when ``active`` was turned off by the product's sale dates rather
    # than by someone pressing Remove.  Only these come back on their own when
    # a later launch date arrives — a product an admin removed by hand stays
    # removed whatever its dates say.  See bravepos.sale_windows.
    removed_by_schedule = models.BooleanField(default=False)
    sort_order = models.IntegerField(default=0)

    class Meta:
        ordering = ["sort_order", "name"]
        indexes = [
            models.Index(fields=["category"]),
            models.Index(fields=["branch"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["branch", "barcode"],
                condition=models.Q(active=True) & ~models.Q(barcode=""),
                name="product_barcode_unique_on_sale",
            ),
            # The name is what matches one branch's copy of a product to
            # another's, so a branch has one product per name — Removed rows
            # included, or a product coming back would be added beside its
            # own removed copy instead of restored.  Case-insensitive; the
            # spacing and invisible characters are settled by `save`.  Every
            # writer checks first (`catalog.name_taken`); this is the backstop.
            models.UniqueConstraint(
                Lower("name"), "branch",
                name="product_name_unique_per_branch",
            ),
        ]

    def save(self, *args, **kwargs):
        # One stored form per name, whoever saves it — see
        # `catalog.normalize_name`.  Imported here: catalog imports this module.
        from .catalog import normalize_name
        self.name = normalize_name(self.name)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name


class ProductStockUnit(models.Model):
    """A unit a product is *bought* in, and how many of the product's own unit
    one of it holds: Dry-Ice is counted in Piece (250 g) and bought in KG,
    1 KG = 4 Piece.  Stock in offers these beside the product's own unit and
    converts what is typed (``stock_units.to_base``); stock itself is always
    kept in the product's own unit.  A product may have several (KG ×4,
    BOX ×20).  Only used at ``dry_ice.enabled_for`` branches for now."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="stock_units",
    )
    unit = models.ForeignKey(Unit, on_delete=models.PROTECT, related_name="+")
    factor = models.PositiveIntegerField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["factor"]
        constraints = [
            models.UniqueConstraint(fields=["product", "unit"], name="product_stock_unit_once"),
        ]

    def __str__(self) -> str:
        return f"1 {self.unit.name} = {self.factor}"


class AddOn(models.Model):
    """A priced extra sold on a product line — a "Congrats!" sign on a cake, a
    postcard.  Mirrors the SilomPOS Add-on list.  Branch-scoped like the rest
    of the catalogue.  Not stock-tracked: a sale records it as its own
    OrderItem (``add_on`` set, ``product`` empty, ``parent`` = the line it
    was added to), so it never touches stock."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="add_ons",
    )
    name = models.CharField(max_length=200)
    name_th = models.CharField(max_length=200, blank=True, default="")
    cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    order = models.IntegerField(default=0)
    # Retiring an add-on that has sold is active=False, never a delete, the
    # same rule as products.
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["branch"])]

    def __str__(self) -> str:
        return self.name


class AddOnCategory(models.Model):
    """A group of add-ons offered together on the products linked to it — e.g.
    "Postcards" on every cake.  On the till, tapping a linked product asks for
    a pick from each of its categories.

    ``min_select`` 0 makes the group optional; ``max_select`` 0 means no
    limit.  Both count add-on units for one unit of the product."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="add_on_categories",
    )
    name = models.CharField(max_length=120)
    name_th = models.CharField(max_length=120, blank=True, default="")
    min_select = models.PositiveIntegerField(default=0)
    max_select = models.PositiveIntegerField(default=0)
    order = models.IntegerField(default=0)
    active = models.BooleanField(default=True)
    add_ons = models.ManyToManyField(AddOn, blank=True, related_name="categories")
    products = models.ManyToManyField(
        "Product", blank=True, related_name="addon_categories",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["order", "name"]
        indexes = [models.Index(fields=["branch"])]

    def __str__(self) -> str:
        return self.name


class ProductSaleWindow(models.Model):
    """One stretch of dates a product is on sale: launch → discontinue.

    A product may have several (1–15 Jan, then 25–30 Jan); with none at all it
    is on sale indefinitely, which is every product made before these existed.
    Either end may be blank — no launch date means "from now", no discontinue
    date means "until further notice".  Both ends are inclusive: a window
    ending on the 15th still sells on the 15th.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="sale_windows",
    )
    launch_date = models.DateField(null=True, blank=True)
    discontinue_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["launch_date", "discontinue_date"]

    def __str__(self) -> str:
        return f"{self.product_id}: {self.launch_date} → {self.discontinue_date}"


class StockMovement(models.Model):
    TYPES = [
        ("in", "Stock in"),
        ("out", "Stock out"),
        ("adjust", "Adjust"),
        ("check", "Check"),
        # Back on the shelf from a voided or refunded bill.  Not "in": that
        # means stock received, and the inventory page shows the last one.
        ("return", "Returned from bill"),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="stock_movements",
        null=True, blank=True,
    )
    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, related_name="movements",
    )
    product_name = models.CharField(max_length=200, blank=True, default="")  # snapshot
    type = models.CharField(max_length=16, choices=TYPES)
    qty = models.IntegerField()
    note = models.TextField(blank=True, default="")
    document_no = models.CharField(max_length=64, blank=True, default="")
    # Who moved the stock. FK for lookups, name snapshot so the record still
    # reads right after the staff member is renamed or removed.
    staff = models.ForeignKey(
        Staff, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="stock_movements",
    )
    created_by = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            # "Movements at this branch since ...": the Grab stock read's
            # ``target_changed_at`` and the count guard.  Built by 0102.
            models.Index(fields=["branch", "created_at"], name="stockmov_branch_created_idx"),
        ]


# ─── Customers ───────────────────────────────────────────────────────────────
class Customer(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="customers",
        null=True, blank=True,
    )
    GENDER_CHOICES = [
        ("male", "Male"),
        ("female", "Female"),
        ("unspecified", "Unspecified"),
    ]
    name = models.CharField(max_length=200)
    # A customer with no number on file stores NULL, not "".  Plenty of them
    # have none — a walk-in who just wants a name on the bill — and "no phone"
    # therefore has to be the SQL kind of empty: "" is an ordinary value, and
    # two of them are equal, while two NULLs are not.  That is what lets any
    # number of customers share "no number" while a real number can still be
    # held to one customer.
    #
    # ``save()`` folds "" to None, so the two kinds of empty cannot both end up
    # in the column and no reader has to remember which one they got.
    #
    # ``unique`` is what stops one number reaching two customers.  The CRM keys
    # a loyalty membership on the phone number and never renames an existing
    # one, so a second row on a number it already knows rings up against the
    # first row's member, under the first row's name, and the points land on a
    # customer nobody is looking at.  A screen check could not hold that on its
    # own — the till's could be tapped through, the tax-invoice buyer form has
    # none, and two branches saving the same number in the same second both
    # pass their own check.
    #
    # It compares the stored characters, so it catches a number typed the same
    # way twice.  ``+66812345678`` and ``0812345678`` are one person to a
    # reader and two values to the index; ``bravepos/customers.py`` holds the
    # normalising the till and ``merge_customers`` compare on.
    phone = models.CharField(
        max_length=32, blank=True, null=True, default=None, unique=True)
    last_visit = models.CharField(max_length=32, blank=True, default="")
    color = models.CharField(max_length=16, default="#94A3B8")

    # ── Profile ────────────────────────────────────────────────────────
    # ``name`` predates this block and holds the *given* name for people
    # and the whole company name for juristic buyers, so it stays the
    # display field; ``last_name`` is additive and blank for companies.
    last_name = models.CharField(max_length=200, blank=True, default="")
    gender = models.CharField(
        max_length=16, choices=GENDER_CHOICES, blank=True, default="",
    )
    birth_date = models.DateField(null=True, blank=True)
    group = models.CharField(max_length=64, blank=True, default="")

    # ── Full tax-invoice identity ──────────────────────────────────────
    # A full tax invoice (ใบกำกับภาษีเต็มรูป) must name the buyer and carry
    # their Revenue Department tax ID and registered address — none of
    # which fit in name/phone.  Captured once from Transactions → Reprint →
    # Receipt / Tax Invoice and reused on every later invoice for the same
    # buyer, which is why it lives on Customer and not only on the Order.
    #
    # ``tax_branch`` is the buyer's own branch designation printed after
    # the company name ("Head Office" / "สำนักงานใหญ่", or a branch name) —
    # unrelated to Customer.branch, which is *our* shop location.
    tax_id = models.CharField(max_length=32, blank=True, default="")
    tax_branch = models.CharField(max_length=120, blank=True, default="")
    address = models.TextField(blank=True, default="")
    email = models.EmailField(max_length=254, blank=True, default="")

    # ── CRM membership ─────────────────────────────────────────────────
    # The till's customer picker lists CRM members (2026-12); picking one
    # finds or creates the customer row on that phone number and records the
    # member's CRM id here.  Bills keep pointing at this row (Order.customer),
    # so receipts, reports, history and tax invoices are unchanged.  Null for
    # a customer never picked from the CRM (older rows, tax-invoice buyers).
    crm_member_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)

    def save(self, *args, **kwargs):
        """Settle what the phone column holds, however the caller spelled it.

        Two foldings, both here rather than in each caller, because the callers
        disagree and a caller added later would not know to:

        * emptiness becomes NULL.  The till posts ``null`` and the back-office
          form posts "", and a column holding both has two kinds of empty for
          every query, template and comparison to handle separately.
        * a real number becomes E.164.  ``PhoneInput`` already posts that, but
          the back-office web form is a bare text box, and a number stored as
          ``026625644`` beside the same number stored as ``+6626625644`` is two
          customers as far as the unique constraint is concerned.

        Normalising what is *stored* is safe here in a way it would not have
        been for an arbitrary column: ``loyalty.member_for_customer`` hands
        this string to the CRM verbatim, and loyalty is enabled per branch —
        every customer at a branch that has it on was registered through the
        picker and is already E.164, so this rewrites none of them.
        """
        self.phone = to_e164(self.phone)
        return super().save(*args, **kwargs)

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["branch"])]


class CustomerMergeBackup(models.Model):
    """The undo tape for the shop-wide customer merge.

    Folding customers who share a phone number into one row is not reversible
    from the schema alone: the absorbed rows are deleted, and the bills that
    pointed at them now point somewhere else.  A backup of the customer table
    by itself would not be enough either — restoring the rows without the bill
    links would leave every moved sale attached to the survivor.

    So this holds all three: every customer row as it stood, and the previous
    owner of every order and held cart the merge moves.  Written inside the
    same transaction as the merge, immediately before the first delete, so it
    cannot be forgotten or go stale.

    One row of JSON, a few thousand customers at most.  It costs nothing to
    keep and everything to not have, so it is kept until somebody is satisfied
    the merge was right and runs
    ``manage.py customer_merge_backup --delete``.
    """
    id = models.AutoField(primary_key=True)
    created_at = models.DateTimeField(auto_now_add=True)
    note = models.CharField(max_length=200, blank=True, default="")
    payload = models.JSONField(default=dict)

    class Meta:
        ordering = ["-created_at"]


# ─── Settings (single-row config) ────────────────────────────────────────────
class Settings(models.Model):
    """One row per deployment.  ``id`` is hardcoded to ``"shop"`` so there is
    always exactly one Settings instance per database."""
    id = models.CharField(primary_key=True, max_length=32, default="shop")
    shop_name = models.CharField(max_length=200, default="Brave POS")
    business_type = models.CharField(max_length=64, default="Restaurant")
    tax_id = models.CharField(max_length=64, blank=True, default="")
    # No pos_id here.  The Revenue Department issues a machine number per till,
    # so it belongs to Branch, not to this shop-wide singleton.  Holding one
    # here meant every branch printed the same number: a receipt rung up at
    # Silom carried BIO HOUSE's registered number.  See Branch.pos_id.
    branch = models.CharField(max_length=120, default="Main")
    pos_number = models.CharField(max_length=16, default="001")
    open_time = models.CharField(max_length=8, default="09:00")
    close_time = models.CharField(max_length=8, default="22:00")
    tax_percent = models.DecimalField(max_digits=5, decimal_places=2, default=7)
    tax_mode = models.CharField(max_length=16, default="exclusive")  # exclusive|inclusive
    service_charge_enabled = models.BooleanField(default=False)
    service_charge_percent = models.DecimalField(max_digits=5, decimal_places=2, default=10)
    logo_url = models.TextField(blank=True, default="")
    logo_path = models.TextField(blank=True, default="")
    address = models.TextField(blank=True, default="")
    # SilomPOS-style split: the dashboard shows two free-form lines. We keep
    # the legacy single `address` blob for back-compat (older callers still
    # read it), but new edits write both lines and receipts render them.
    address_line_1 = models.CharField(max_length=200, blank=True, default="")
    address_line_2 = models.CharField(max_length=200, blank=True, default="")
    # Legal entity printed above the address on tax-invoice receipts.
    company_name = models.CharField(max_length=200, blank=True, default="")
    # The authorised signature on A4 tax invoices (bravepos.tax_invoice):
    # accounting requires it.  A PNG data URI uploaded in Shop settings, kept
    # here rather than in the code so it can be changed without a release.
    tax_invoice_signature = models.TextField(blank=True, default="")
    tax_invoice_signer = models.CharField(max_length=120, blank=True, default="")
    currency = models.CharField(max_length=8, default="THB")
    phone = models.CharField(max_length=32, blank=True, default="")

    # Beam gateway
    beam_merchant_id = models.CharField(max_length=128, blank=True, default="")
    beam_api_key = models.CharField(max_length=256, blank=True, default="")
    beam_sandbox = models.BooleanField(default=True)
    # Processing fee passed on to the customer for Beam card payments, as a
    # percentage of the goods total (kept separate from Omise's rate so each
    # gateway can carry its own surcharge).
    beam_card_fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=3.65)

    # Omise gateway (credit-card payment links).  Omise has no separate base
    # URL for test vs live — the key prefix (pkey_test_/skey_test_ vs
    # pkey_/skey_) determines the environment, so there is no sandbox flag.
    omise_public_key = models.CharField(max_length=128, blank=True, default="")
    omise_secret_key = models.CharField(max_length=128, blank=True, default="")
    # Processing fee passed on to the customer for card payments, as a
    # percentage of the goods total (Omise Thailand's standard rate is 3.65%).
    omise_fee_percent = models.DecimalField(max_digits=5, decimal_places=2, default=3.65)

    # Production requests lock at this time on the day before delivery: a
    # request for Friday can be changed until Thursday at this time and never
    # after, by anyone.  It is what lets the kitchen start baking and the
    # packer start packing from numbers that will not move under them.
    # Admins change the time; nobody can reopen a locked request.
    production_cutoff = models.TimeField(default=datetime.time(23, 30))

    # Tills on a build older than the one live in Google Play / the App Store
    # are sent straight to the store's update screen and cannot be used until
    # they update (frontend lib/storeUpdate.ts). This is the off switch for
    # when that goes wrong: a bad build, or tills that cannot install it.
    # Read by tills through the public /api/app-config.
    force_app_update = models.BooleanField(default=True)

    # Printer
    printer_enabled = models.BooleanField(default=False)
    printer_transport = models.CharField(max_length=16, default="disabled")
    printer_address = models.CharField(max_length=200, blank=True, default="")
    printer_paper_width = models.IntegerField(default=80)

    class Meta:
        verbose_name = "Settings"
        verbose_name_plural = "Settings"

    def __str__(self) -> str:
        return f"Settings({self.shop_name})"


# ─── Orders ──────────────────────────────────────────────────────────────────
class Order(models.Model):
    STATUS_CHOICES = [
        ("new", "New"),
        ("preparing", "Preparing"),
        ("completed", "Completed"),
        ("cancel", "Cancelled"),
    ]
    SOURCE_CHOICES = [
        ("counter", "Counter"),
        ("delivery", "Delivery"),
        ("self_order", "Self Order"),
        ("other", "Other"),
        # A customer-service order (``CsOrder``), rung up when it is paid.
        ("cs", "CS order"),
    ]
    # Renamed 2026-11-03 from "table" / "kiosk" (migration 0078).  Tills still
    # on older JS keep sending the old values until their OTA lands, so
    # anything coming in over the API goes through normalize_source().
    LEGACY_SOURCES = {"table": "counter", "kiosk": "self_order"}

    @classmethod
    def normalize_source(cls, value):
        return cls.LEGACY_SOURCES.get(value, value)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="orders",
        null=True, blank=True,
    )
    order_number = models.CharField(max_length=32, unique=True, db_index=True)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    discount_type = models.CharField(max_length=16, default="none")  # none|amount|percent
    discount_value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    payment_method = models.CharField(max_length=64, blank=True, default="")
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    change = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="completed")
    source = models.CharField(max_length=16, choices=SOURCE_CHOICES, default="counter")
    customer = models.ForeignKey(
        Customer, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="orders",
    )
    customer_name = models.CharField(max_length=200, blank=True, default="")
    beam_charge_id = models.CharField(max_length=128, blank=True, default="")
    # Beam credit-card payment link (mirrors the Omise link fields below).
    beam_link_id = models.CharField(max_length=128, blank=True, default="")

    # ── Tax + card processing fee ──────────────────────────────────────
    # ``vat_amount`` is the 7% VAT *already contained* in the goods total
    # (prices are VAT-inclusive): vat = goods × 7/107.  For Omise card
    # payments the customer also covers the processing fee plus 7% VAT on
    # that fee; ``total`` is the grand total actually charged
    # (goods + processing_fee + processing_fee_vat).
    vat_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    processing_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    processing_fee_vat = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    omise_link_id = models.CharField(max_length=128, blank=True, default="")
    omise_charge_id = models.CharField(max_length=128, blank=True, default="")
    delivery_provider = models.CharField(max_length=64, blank=True, default="")
    delivery_status = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    created_time = models.CharField(max_length=8, blank=True, default="")  # "HH:MM"
    staff = models.CharField(max_length=120, blank=True, default="")

    # ── Shift attribution ──────────────────────────────────────────────
    # Stamped at creation so an order always belongs to exactly one round.
    # ``_shift_summary`` used to window purely on ``created_at`` between the
    # shift's opened_at/closed_at, which silently *drops* an order that lands
    # after the cashier closed the round — a self-order paid at 22:01 and
    # confirmed at 22:03, after a 22:02 close, appeared in neither round's
    # totals.  The summary now prefers this FK and only falls back to the
    # time window for orders created before the field existed (hence null=True).
    shift = models.ForeignKey(
        "Shift", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="orders",
    )

    # Per-branch, per-day number the customer is called by.  Previously derived
    # on the client as the last two digits of the *global* order_number
    # sequence (ReceiptImage.tsx), which collided across branches and repeated
    # every 100 orders.  Null for orders created before this field existed —
    # the receipt falls back to the old derivation for those.
    queue_number = models.IntegerField(null=True, blank=True)

    @property
    def receipt_order_type(self):
        """The order type to print on the slip, which is ``source`` on branches
        with the shared queue.  Blank everywhere else: the slip prints no line."""
        if self.branch_id and self.branch.common_queue_enabled:
            return self.source
        return ""

    # ── Void / cancel audit ────────────────────────────────────────────
    # Set when a cashier voids a completed bill from the Transactions
    # screen.  ``voided_by`` snapshots the staff name (history-safe like
    # ``staff`` above) and ``voided_at`` the moment of the void so the
    # receipt detail can show "Voided by: <name>".
    voided_by = models.CharField(max_length=120, blank=True, default="")
    voided_at = models.DateTimeField(null=True, blank=True)

    # ── Beam refund on void ────────────────────────────────────────────
    # Voiding a Beam-paid bill refunds the charge through Beam.  Only bills
    # rung up after that shipped are refunded: ``refund_on_void`` is stamped
    # at creation, so every older row reads False and voids exactly as it
    # always did (the money for those was handled by hand, if at all).
    # ``beam_refund_id`` is set once Beam accepts the refund; it is what stops
    # a re-void refunding twice and an un-void reinstating a refunded sale.
    # ``beam_refund_error`` is Beam's reason when it refused: the bill is voided
    # anyway and the till flags it, so someone pays the customer back by hand.
    refund_on_void = models.BooleanField(default=False)
    beam_refund_id = models.CharField(max_length=128, blank=True, default="")
    beam_refund_error = models.TextField(blank=True, default="")

    # ── How the bill was cancelled ──────────────────────────
    # Both kinds are ``status='cancel'``, so every report treats them alike:
    # the sale is off the books and its stock is back.  A refund also hands the
    # customer their money (through Beam, or by hand); a void does not.  Blank
    # on bills cancelled before the till offered the choice.
    CANCEL_TYPES = [("void", "Void"), ("refund", "Refund")]
    cancel_type = models.CharField(max_length=8, blank=True, default="", choices=CANCEL_TYPES)
    # True while this bill's stock sits back in inventory.  Bills cancelled
    # before voids returned stock read False, so un-voiding one takes nothing.
    stock_returned = models.BooleanField(default=False)

    # ── CRM loyalty ────────────────────────────────────────────────────
    # The id the CRM gave this sale when it was filed for points (see
    # ``bravepos.loyalty``).  Stored because it is the *only* handle for a
    # void: one receipt number can name several CRM orders over its life —
    # keyed, voided, re-keyed — so the receipt cannot identify the one we mean.
    #
    # Null is the ordinary state, not a fault: no customer on the bill, the
    # customer has no phone, loyalty is off at this branch, or the CRM was
    # unreachable when the sale was rung up.  Anything that reads this must
    # treat null as "this bill was never filed" and do nothing.
    crm_order_id = models.PositiveIntegerField(null=True, blank=True)
    # A CRM call this bill still owes, because the CRM failed when it was made:
    # {"kind": "sale" | "void", "attempts", "error", "first_failed_at", ...}.
    # ``manage.py retry_crm_sales`` (cron, every 5 min) tries again and clears
    # it; past the limit it marks "gave_up" and reports to Sentry.  Null = owes
    # nothing.  See bravepos.loyalty.
    crm_retry = models.JSONField(null=True, blank=True)

    # The promotion free items given with this bill: what ``free_items`` the
    # till sent, as [{product_id, name, qty, code, label}].  Not bill lines —
    # they never touch the totals — kept so a reprint can print them beside
    # the bought items.  Stock-wise they live in StockMovement ("Free item ·
    # …"), see ``orders._record_free_items``.  Empty on bills before 2026-12.
    free_items = models.JSONField(default=list, blank=True)

    # ── Peak full-tax-invoice integration (removed 2026-12-02) ─────────
    # Written by the per-bill Peak tax-invoice form, which no longer exists:
    # Brave POS files nothing to Peak but the nightly consolidation.  Kept for
    # the nine bills that form filed — ``consolidate_daily`` still leaves out
    # any bill with ``peak_queue_id`` set, because Peak already holds it.
    # ``tax_invoice_data`` was the form verbatim, ``peak_queue_id`` Peak's
    # queue id, ``peak_response`` the final queue payload.  Nothing writes them now.
    tax_invoice_data = models.JSONField(null=True, blank=True)
    peak_queue_id = models.CharField(max_length=128, blank=True, default="")
    peak_response = models.JSONField(null=True, blank=True)

    # ── In-app full tax invoice ────────────────────────────────────────
    # Buyer particulars captured when a cashier issues a full tax invoice from
    # Transactions → Reprint, and replayed verbatim when that slip is
    # reprinted.
    #
    # Deliberately NOT ``tax_invoice_data`` above: that was the removed Peak
    # form's field, with a different schema (registered_address / _province /
    # _district / _postal_code instead of one ``address``).  This one never
    # reaches Peak.
    pos_tax_invoice = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["source"]),
            models.Index(fields=["status"]),
            models.Index(fields=["branch"]),
            # Transactions pages by branch + date bucket, newest first.
            models.Index(fields=["branch", "-created_at"]),
        ]


class OrderItem(models.Model):
    """One line of an Order.  De-normalised name / price / category snapshots
    so that future product edits never rewrite history."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="items")
    product = models.ForeignKey(
        Product, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="order_items",
    )
    name = models.CharField(max_length=200)
    price = models.DecimalField(max_digits=10, decimal_places=2)
    qty = models.IntegerField(default=1)
    # Per-line discount (flat THB). There is no order-level discount in the POS —
    # the order's discount_amount is just the sum of these line discounts.
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Which discount the cashier chose for this line: a preset's name as it
    # read at the time of sale (a snapshot, so renaming the preset later does
    # not rewrite history), or "Other" for a hand-entered one.  Blank for an
    # undiscounted line and for every line from a branch without presets.
    discount_label = models.CharField(max_length=120, blank=True, default="")
    # The cashier's written reason for an "Other" discount.  Required by the
    # till before it will apply one; blank everywhere else.
    discount_reason = models.TextField(blank=True, default="")
    # The promotion's ID (PR-0003) as it was when the sale was rung up — a
    # snapshot, so the bill still names it after the promotion is edited or
    # deleted.  Blank for "Other" and undiscounted lines.
    discount_code = models.CharField(max_length=16, blank=True, default="")
    # How the promotion applied to this line, in words: "combination (all of
    # these) · 2 sets · capped at ฿100".  What an auditor reads to see *why*
    # the line got the amount it did.
    discount_logic = models.CharField(max_length=300, blank=True, default="")
    # A free item given by a promotion, as opposed to one the customer bought.
    is_free = models.BooleanField(default=False)
    # The product's SKU at the time of sale.  ``product`` points at the live
    # row, whose SKU can change; this is what it was on the day.
    sku = models.CharField(max_length=64, blank=True, default="")
    category_id = models.UUIDField(null=True, blank=True)
    category_name = models.CharField(max_length=120, blank=True, default="")

    # True when this line entered the cart from the upsell suggestion strip
    # rather than the product grid.  The only way to answer "is the strip
    # earning its screen space?" — without it the feature can only be judged
    # on a feeling about the average bill.
    #
    # Counts *lines opened by a suggestion*, not units: a cashier who taps
    # the chip once and then bumps the qty to three still produced one
    # suggested line.  Sticky on merge (see addToCart on the client) so
    # that bump cannot erase the attribution.
    #
    # Measures acceptance, not incrementality — it cannot tell you whether
    # the guest would have bought the croissant anyway.  A real answer needs
    # a holdout, which Branch.suggestions_enabled makes possible later.
    suggested = models.BooleanField(default=False)

    # Add-on lines.  An add-on chosen on a line is saved as its own OrderItem
    # right after it: ``parent`` is the line it was added to, ``add_on`` the
    # add-on, ``product`` empty (so stock never moves), ``qty`` the add-on
    # units for the whole line.  Keeping it a line means every price × qty
    # total already counts its money.  ``cost`` is the add-on's cost on the
    # day, so its margin is not rewritten by a later cost edit.
    parent = models.ForeignKey(
        "self", on_delete=models.CASCADE, null=True, blank=True,
        related_name="add_on_lines",
    )
    add_on = models.ForeignKey(
        AddOn, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="order_items",
    )
    cost = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)


# ─── Parked orders ───────────────────────────────────────────────────────────
class ParkedOrder(models.Model):
    """A held cart that hasn't been paid yet.  Items are stored as JSON because
    they're rarely queried and the shape is identical to the in-memory cart."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="parked_orders",
        null=True, blank=True,
    )
    name = models.CharField(max_length=200)
    items = models.JSONField(default=list)
    customer_id = models.UUIDField(null=True, blank=True)
    customer_name = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["branch"])]


# ─── Customer self-ordering ──────────────────────────────────────────────────
class SelfOrder(models.Model):
    """A cart a customer built on their own phone, before it becomes a sale.

    Deliberately NOT an ``Order``.  An Order row is a real sale — every
    dashboard, report, kanban and shift query in the codebase assumes so.  An
    unpaid or abandoned self-order must not pollute those, so the draft lives
    here and is *promoted* into an Order only once the gateway confirms
    payment.  Same reasoning (and same JSON-items shape) as ``ParkedOrder``.

    ``items`` are priced SERVER-SIDE from the Product table at /start/ and
    frozen here.  The customer's browser is untrusted, so its prices are never
    read; and freezing means a menu price change mid-checkout can't alter what
    they were quoted.  The money fields are frozen for the same reason: the fee
    and VAT percentages live in the editable ``Settings`` singleton, and a
    self-order's build→pay window is minutes (vs. seconds at the till), so
    recomputing at promotion time could make Order.total disagree with the
    satang the gateway actually captured.
    """
    STATUS_CHOICES = [
        ("pending", "Pending"),    # created, not yet paid
        ("paid", "Paid"),          # gateway confirmed → promoted to an Order
        ("failed", "Failed"),      # gateway said expired/voided/refunded
        ("expired", "Expired"),    # never paid; aged out by the sweeper
        ("late_paid", "Paid late"),  # money came after the payment ended: no
                                     # sale yet. "Refund due" on the till and
                                     # backoffice until staff resolve it, as
                                     # "refunded" or by making the order (→ paid)
        ("refunded", "Refunded"),    # a late payment staff gave back (in the
                                     # Beam dashboard; nothing here calls Beam)
    ]
    METHOD_QR = "Beam QR"
    METHOD_CARD = "Beam Card"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # The bearer secret for the whole flow — whoever holds it owns the cart.
    # Deliberately NOT the order_number: that is a guessable running sequence
    # (PS000000123) and is already public on the receipt page.
    token = models.CharField(max_length=64, unique=True, db_index=True)

    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="self_orders",
    )
    items = models.JSONField(default=list)

    # Frozen money.  goods_total is VAT-inclusive; vat_amount is the 7/107
    # already contained in it.  processing_fee (+ its VAT) is added only for
    # card, so `total` differs by method — which is why it is only final once
    # the customer has picked one at /pay/.
    goods_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    vat_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    processing_fee = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    processing_fee_vat = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    payment_method = models.CharField(max_length=64, blank=True, default="")
    beam_charge_id = models.CharField(max_length=128, blank=True, default="")
    beam_link_id = models.CharField(max_length=128, blank=True, default="")
    # Set when "Refunded" on a late payment sent the money back through Beam;
    # blank on a late payment staff refunded by hand.
    beam_refund_id = models.CharField(max_length=128, blank=True, default="")

    # Beam hands back the QR image / checkout URL exactly once, when the charge
    # or link is *created* — the status endpoint doesn't repeat them.  Cached
    # here so a customer who reloads the payment page (or comes back to it) is
    # shown the same QR instead of us minting a second charge for the same cart.
    qr_image_cache = models.TextField(blank=True, default="")
    payment_uri_cache = models.TextField(blank=True, default="")

    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="pending")

    # Until when this draft's items are reserved.  Set when the customer starts
    # paying; see ``selforder.held_quantities``.  Null means nothing is held.
    hold_expires_at = models.DateTimeField(null=True, blank=True)

    # The sale this draft became.  OneToOne is a DB-level backstop against
    # double promotion: two pollers (the customer's phone and the POS) can race
    # on the same token, and the unique constraint makes a second Order for the
    # same draft impossible even if the row lock were somehow bypassed.
    order = models.OneToOneField(
        "Order", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="self_order",
    )

    # ── Print claim ────────────────────────────────────────────────────
    # The receipt prints on the POS tablet, not the server, and a branch can
    # have several tablets.  printerQueue's in-flight Set only dedupes within
    # one JS runtime, so the claim has to be server-side: a tablet wins the row
    # with a conditional UPDATE and only prints what it won.  ``print_claimed_at``
    # doubles as a lease — a stale claim (dead tablet) becomes stealable.
    print_claimed_at = models.DateTimeField(null=True, blank=True)
    print_claimed_by = models.CharField(max_length=64, blank=True, default="")
    printed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    # How a late payment was settled: who did it and when.  Set together with
    # the move out of ``late_paid`` (to ``refunded``, or to ``paid`` when staff
    # made the order instead).  Blank on every other draft.
    resolution = models.CharField(max_length=16, blank=True, default="")
    resolved_by = models.CharField(max_length=120, blank=True, default="")
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["branch", "status"]),
            models.Index(fields=["status", "created_at"]),  # the sweeper's scan
        ]

    def __str__(self):
        return f"SelfOrder {self.token[:8]}… ({self.status})"

    @staticmethod
    def new_token() -> str:
        return secrets.token_urlsafe(32)


class TillBeamCharge(models.Model):
    """A Beam PromptPay QR the till put on screen, kept so a payment the till
    never saw is still noticed.

    At the till the sale is only saved when the tablet's own poll sees "paid".
    Cancel the QR a second too early (PS000011903: the money landed 0.8 s
    after the last poll) and the charge is forgotten — the customer has paid,
    Beam has the money, and no bill points at it.  Self-orders have
    ``reconcile_selforders`` for exactly this; the till had nothing.

    Written when the charge is created; ``check_till_beam_charges`` polls the
    unfinished ones and raises an alert for a paid charge that no bill carries.
    It never creates a sale itself: the basket lives only on the tablet.
    """
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="till_beam_charges",
    )
    charge_id = models.CharField(max_length=128, unique=True)
    reference_id = models.CharField(max_length=128, blank=True, default="")
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    staff = models.CharField(max_length=128, blank=True, default="")
    # What the cashier rang up for this QR: [{"product": name, "quantity": n}].
    # The basket otherwise lives only on the tablet, so an unpaid QR could not
    # say what it was for.  Empty from a till that predates sending it.
    items = models.JSONField(default=list, blank=True)
    # Beam's raw charge status, as last seen by the sweep.
    status = models.CharField(max_length=32, blank=True, default="PENDING")
    # When the sweep first saw it paid.  The till saves the bill within a
    # poll (3 s) of that, so a paid charge with no bill is only alerted once
    # it has stayed that way for a while.
    paid_seen_at = models.DateTimeField(null=True, blank=True)
    alerted_at = models.DateTimeField(null=True, blank=True)
    # Nothing left to do: failed, matched to a bill, or alerted.
    done = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["done", "created_at"])]  # the sweep's scan

    def __str__(self):
        return f"TillBeamCharge {self.charge_id} ({self.status})"


# ─── Grab stock sync ─────────────────────────────────────────────────────────
class GrabOrderDeduction(models.Model):
    """One Grab order, and what BravePOS has deducted for it.

    Grab takes an order's units off its count the moment the order is
    accepted and never puts them back, cancelled or not; BravePOS does the
    same.  The poller sends every order it sees, every cycle: the first time,
    the units are deducted; later, only units added by an edit.  This row is
    what makes that safe.  See ``bravepos.grab_sync``.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="grab_order_deductions",
    )
    # Grab's order ID (27 characters).  ``display_id`` ("GF-921") repeats, so it
    # is never a key.
    order_id = models.CharField(max_length=64)
    display_id = models.CharField(max_length=64, blank=True, default="")
    placed_at = models.DateTimeField(null=True, blank=True)
    # {product_id: qty}: everything deducted for this order so far.
    deducted = models.JSONField(default=dict, blank=True)
    first_seen_at = models.DateTimeField(default=timezone.now)
    changed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-first_seen_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["branch", "order_id"], name="grab_deduction_branch_order_unique",
            ),
        ]

    def __str__(self):
        return f"Grab {self.display_id or self.order_id}"


class GrabSyncStatus(models.Model):
    """The poller's last word on one branch: when it last finished a good cycle.

    Only the watchdog reads it, to tell SeaTalk when the poller goes quiet.
    Nothing a cashier does depends on it.  A table of its own, not columns on
    ``Branch``, because till checkout locks the Branch row on every sale and a
    heartbeat every two minutes has no business queueing behind it.
    """
    branch = models.OneToOneField(
        "Branch", on_delete=models.CASCADE, related_name="grab_sync_status",
    )
    last_ok_at = models.DateTimeField(null=True, blank=True)
    # Blank when healthy.
    problem = models.TextField(blank=True, default="")
    # Set by the watchdog when it alerts that the poller went quiet, cleared
    # when it is back, so each quiet spell is announced once.
    quiet_alerted_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"GrabSyncStatus {self.branch_id}"


# ─── Shifts ──────────────────────────────────────────────────────────────────
class Shift(models.Model):
    STATUS_CHOICES = [("open", "Open"), ("closed", "Closed")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="shifts",
        null=True, blank=True,
    )
    round_number = models.IntegerField(default=1)
    start_cash = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    opened_at = models.DateTimeField(auto_now_add=True)
    opened_by = models.CharField(max_length=120, default="Admin")
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.CharField(max_length=120, blank=True, default="")
    total_sales_cash = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_paid_in = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total_paid_out = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    expected_in_drawer = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    actual_in_drawer = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
    )
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="open")

    class Meta:
        ordering = ["-opened_at"]
        indexes = [models.Index(fields=["branch"])]


class ShiftMovement(models.Model):
    TYPE_CHOICES = [("paid_in", "Paid In"), ("paid_out", "Paid Out")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="movements")
    type = models.CharField(max_length=16, choices=TYPE_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    # Snapshot of the chosen DrawerCategory name at the time of the movement,
    # so renaming/deleting a category later never rewrites historical records.
    category = models.CharField(max_length=120, blank=True, default="")
    note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class DrawerCategory(models.Model):
    """Reason codes for cash Paid In / Paid Out movements.

    Branch-scoped and editable by admins in Settings → Drawer.  Defaults
    (Thai reason codes) are seeded per branch on creation, but each row can be
    renamed, reordered, deactivated, or deleted independently.
    """
    TYPE_CHOICES = [("paid_in", "Paid In"), ("paid_out", "Paid Out")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="drawer_categories",
        null=True, blank=True,
    )
    type = models.CharField(max_length=16, choices=TYPE_CHOICES)
    name = models.CharField(max_length=120)
    name_th = models.CharField(max_length=120, blank=True, default="")
    sort_order = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "name"]
        indexes = [models.Index(fields=["branch", "type"])]

    def __str__(self) -> str:
        return f"{self.type}:{self.name}"


# Default stock-out reason codes (Thai + English), seeded per branch.  Named
# here rather than inside the migration that first writes them so the
# new-branch signal and the migration can't drift apart — a branch created
# today must offer the same list as one created before the feature existed.
#
# The wording and the split mirror the shop's stock-out spreadsheet: damage is
# recorded separately for in-store and in-transit because the two have
# different owners (the branch vs the delivery run), and grouping them under
# one "Damaged" made the sheet unable to tell them apart.
DEFAULT_STOCK_OUT_REASONS = [
    ("Expired", "หมดอายุ"),
    ("Tasting", "ชิม"),
    ("Damaged (In-Store)", "สินค้าชำรุด (ในร้าน)"),
    ("Damaged (In-Transit)", "สินค้าชำรุด (ระหว่างขนส่ง)"),
    ("Stock Transfer", "โอนสต๊อก"),
    ("Unit Split", ""),
]

# Default types that are waste: stock lost rather than moved or used. Ticked
# on every branch by migration 0127 and on each new branch; the backoffice's
# Manage stock out types page changes it per type.
DEFAULT_WASTE_STOCK_OUT_REASONS = (
    "Expired", "Tasting", "Damaged (In-Store)", "Damaged (In-Transit)",
)

# The list this replaced.  Migration 0040 uses it to recognise a row no admin
# has touched, so it can retire the superseded defaults without deleting a
# reason someone renamed or added by hand.
SUPERSEDED_STOCK_OUT_REASONS = [
    "Waste / Expired",
    "Damaged",
    "Staff consumption",
    "Tasting / Sample",
    "Transfer to branch",
    "Return to vendor",
    "Complimentary",
    "Other",
]


class StockOutReason(models.Model):
    """Reason codes for stock-out documents — why stock left the branch.

    Same shape and lifecycle as :class:`DrawerCategory` (branch-scoped,
    renameable, reorderable, deactivatable), because it solves the same
    problem: staff were typing free-text remarks, so the same reason arrived
    spelled six different ways and nothing could be grouped or counted.

    Unlike DrawerCategory these are also seeded for branches created *after*
    the migration ran — see ``signals.seed_new_branch_stock_out_reasons``.
    Without that a new branch opens with an empty dropdown and the cashier
    has no way to record a stock-out at all.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="stock_out_reasons",
        null=True, blank=True,
    )
    name = models.CharField(max_length=120)
    name_th = models.CharField(max_length=120, blank=True, default="")
    sort_order = models.IntegerField(default=0)
    active = models.BooleanField(default=True)
    # Stock lost rather than moved or used (expired, damaged, tasted): the
    # documents of these types count as waste.
    is_waste = models.BooleanField(default=False)

    class Meta:
        ordering = ["sort_order", "name"]
        indexes = [models.Index(fields=["branch"])]

    def __str__(self) -> str:
        return self.name


DEFAULT_STOCK_IN_REASONS = [
    ("Shop Supply", "รับสินค้าจากร้าน"),
    ("Entry Correction", "แก้ไขการบันทึกข้อมูล"),
    ("Branch Transfer", "รับโอนระหว่างสาขา"),
]


# The type the till's old Stock Movement tab is filed under (migration 0104).
# It belongs to those documents alone: no branch may create a type of that
# name, and no other document may be switched to it.
STOCK_MOVEMENT_TYPE = "Stock Movement"

# The type of the Stock In / Stock Out a backoffice Periodic stock check files
# (backoffice/periodic_check_views.py).  Reserved for the same reason, and
# because those documents are left out of the repeat-stock alert: a branch
# type of this name would take its everyday paperwork out of the alert too.
PERIODIC_CHECK_TYPE = "Periodic stock check"

RESERVED_STOCK_TYPES = (STOCK_MOVEMENT_TYPE, PERIODIC_CHECK_TYPE)


def is_reserved_stock_type(name) -> bool:
    """Is ``name`` one of RESERVED_STOCK_TYPES, whatever its case or spacing?"""
    wanted = " ".join(str(name or "").split()).casefold()
    return any(wanted == t.casefold() for t in RESERVED_STOCK_TYPES)


RESERVED_STOCK_TYPE_MESSAGE = (
    f'That name is reserved ("{STOCK_MOVEMENT_TYPE}", "{PERIODIC_CHECK_TYPE}"). Choose another name.')


class StockInReason(models.Model):
    """Branch-scoped types for stock received; documents snapshot the name."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="stock_in_reasons",
    )
    name = models.CharField(max_length=120)
    name_th = models.CharField(max_length=120, blank=True, default="")
    sort_order = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "name"]
        indexes = [models.Index(fields=["branch"])]

    def __str__(self) -> str:
        return self.name


# ─── Discount presets ────────────────────────────────────────────────────────
# What the till's Custom Pay list offered before it could be configured.  Every
# branch starts from these (migration 0083, `signals.seed_new_branch_payment_types`)
# so nothing a cashier relies on disappears.  frontend/lib/payments.ts keeps the
# same list for a till that cannot reach the server.
DEFAULT_PAYMENT_TYPES = [
    "EDC Kbank", "EDC Bangkok", "Brave Brand Co.,Ltd",
    "Thai Dot Com Pay", "คนละครึ่ง", "EDC SCB", "QR",
]

# ``Order.payment_method`` is 64 characters and the till prefixes "Custom · ",
# so a longer name would fail the sale at the moment it is rung up.
PAYMENT_TYPE_NAME_MAX = 50


class PaymentType(models.Model):
    """An entry in the till's Custom Pay list — money taken outside the till's
    own rails, such as a bank terminal or a delivery platform.

    Branch-scoped because which platforms a shop sells through is a fact about
    that shop; the backoffice's "Sync to all branches" covers a list that is
    meant to be the same everywhere.

    A sale keeps the name as text in ``Order.payment_method``, so renaming or
    deleting a row here leaves past sales and reports exactly as they were.
    ``active`` is the backoffice's hide/show: a hidden type stays listed there
    and leaves the till.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="payment_types",
    )
    name = models.CharField(max_length=PAYMENT_TYPE_NAME_MAX)
    sort_order = models.IntegerField(default=0)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["sort_order", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["branch", "name"], name="uniq_payment_type_per_branch",
            ),
        ]

    def __str__(self):
        return self.name


class DiscountType(models.Model):
    """A discount the cashier can pick from the till's dropdown.

    Set up in the backoffice so the shop, not the cashier, decides what a
    discount is worth: "Staff 20%" or "Damaged box ฿30" arrive the same way
    every time and can be counted.  Anything else goes through the dropdown's
    "Other" entry, which is free-form but must carry a reason and is reported
    to SeaTalk.

    Branch-scoped like Category: each branch owns its own Product rows, so a
    product list only means something inside one branch.  ``applies_to`` says
    which products the preset is offered on: every product (the default), the
    ``products`` picked, or every product in the ``categories`` picked.  The
    category form is resolved when the till asks, not when the preset is
    saved, so a product added to the category later is covered without anyone
    touching the preset.  Only read by a till whose branch has
    ``discount_types_enabled``.
    """
    KIND_PERCENT = "percent"
    KIND_FIXED = "fixed"
    # Free item: choosing the discount on a product gives ``free_qty`` pcs of
    # ``free_product`` — or of whichever ``free_category`` product the cashier
    # picks at the till — for every unit on that line (since 2026-12-01; was
    # once per line).  Not a bill line: the order only takes it out of
    # stock (a "Free item" stock-history line).  One-product discounts only.
    KIND_FREE = "free"
    KIND_CHOICES = [
        (KIND_PERCENT, "Percentage"),
        (KIND_FIXED, "Fixed amount"),
        (KIND_FREE, "Free item"),
    ]
    APPLIES_ALL = "all"
    APPLIES_PRODUCTS = "products"
    APPLIES_CATEGORIES = "categories"
    # A combination: every row in ``conditions`` must be in the cart together
    # (Product A AND Product B, Product AND Category, Category ≥ Y pcs …).
    # The discount is taken off the matched items as a set and split across
    # their lines in proportion to price — the POS has no order-level discount.
    APPLIES_COMBO = "combo"
    APPLIES_CHOICES = [
        (APPLIES_ALL, "All products"),
        (APPLIES_PRODUCTS, "Selected products"),
        (APPLIES_CATEGORIES, "Selected categories"),
        (APPLIES_COMBO, "Combination"),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="discount_types",
        null=True, blank=True,
    )
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=8, choices=KIND_CHOICES, default=KIND_PERCENT)
    # Percent (0–100) for ``percent``; baht off the line for ``fixed``.
    value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    applies_to = models.CharField(max_length=12, choices=APPLIES_CHOICES, default=APPLIES_ALL)
    products = models.ManyToManyField(
        Product, blank=True, related_name="discount_types",
    )
    categories = models.ManyToManyField(
        Category, blank=True, related_name="discount_types",
    )
    free_product = models.ForeignKey(
        Product, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="free_with_discount_types",
    )
    free_category = models.ForeignKey(
        Category, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="free_with_discount_types",
    )
    free_qty = models.PositiveIntegerField(default=1)
    # How a combination's rows combine: every row together ("all", AND) or
    # any one row on its own ("any", OR).  Each complete set / met row is one
    # set the discount applies to.
    MATCH_ALL = "all"
    MATCH_ANY = "any"
    MATCH_CHOICES = [(MATCH_ALL, "All of these together"), (MATCH_ANY, "Any one of these")]
    combo_match = models.CharField(max_length=3, choices=MATCH_CHOICES, default=MATCH_ALL)
    # Only offered once the bill, before any discount, reaches this.  Blank =
    # no minimum.  Checked by the till, which also takes the discount back off
    # if the bill later drops below it.
    min_order_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # The most this promotion can take off one bill, all its lines together.
    # Blank = no cap.
    max_discount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # "PR-0001": the promotion's ID on paper, receipts and in conversation.
    # Assigned once on first save and never reused or edited.  Shared by the
    # copies of one promotion at other branches (see ``group_id``), so it is
    # unique per branch rather than globally.
    code = models.CharField(max_length=16, null=True, blank=True, editable=False)
    # One promotion run at several branches is one row per branch — each
    # branch's discount has to point at that branch's own product rows — tied
    # together by this id.  Editing any copy with branches ticked updates the
    # others; see ``discounts.sync_promotion``.
    group_id = models.UUIDField(null=True, blank=True, db_index=True, editable=False)
    # Validity period, inclusive, in shop-local dates.  Blank = open-ended.
    # The status (scheduled / active / ended) is derived from these and the
    # transaction date — nobody sets it by hand.
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    # Who made the promotion and who last changed it.  The audit log keeps
    # every change; these are the two a person asks first.
    created_by = models.ForeignKey(
        Staff, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    updated_by = models.ForeignKey(
        Staff, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    # The manual pause switch ("Offer this discount on the till").  Separate
    # from the date-driven status: it stops a promotion early without
    # rewriting the dates it was planned with.
    active = models.BooleanField(default=True)
    # Also offered to customers on the self-order menu.  Off by default: a
    # cashier judges who gets a staff or near-expiry discount, and a customer
    # picking for themselves can't be trusted to — only the deals meant for
    # everyone are ticked.  The till ignores this.
    self_order = models.BooleanField(default=False)
    # "Apply automatically": the till adds the free item by itself whenever a
    # qualifying product is in the cart, without taking that line's discount
    # slot — so a shop promotion or a CRM reward can still go on the bill
    # (dry ice with frozen cakes).  Free items with a fixed product only; sent
    # only to tills at ``dry_ice.enabled_for`` branches.  Ticked for
    # self-order too, the menu adds it the same way, with no question.
    auto_apply = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    STATUS_ACTIVE = "active"
    STATUS_SCHEDULED = "scheduled"
    STATUS_ENDED = "ended"
    STATUS_PAUSED = "paused"

    class Meta:
        ordering = ["name"]
        indexes = [models.Index(fields=["branch"])]
        constraints = [
            models.UniqueConstraint(fields=["code", "branch"], name="discounttype_code_per_branch"),
            models.UniqueConstraint(fields=["group_id", "branch"], name="discounttype_one_copy_per_branch"),
        ]

    def __str__(self) -> str:
        return self.name

    def status_on(self, day) -> str:
        """The promotion's status on ``day`` (a shop-local date)."""
        if not self.active:
            return self.STATUS_PAUSED
        if self.start_date and day < self.start_date:
            return self.STATUS_SCHEDULED
        if self.end_date and day > self.end_date:
            return self.STATUS_ENDED
        return self.STATUS_ACTIVE

    @property
    def status(self) -> str:
        return self.status_on(timezone.localdate())

    def save(self, *args, **kwargs):
        if not self.code:
            # Next number after the highest issued.  Promotions are made by
            # hand a few at a time, so the unique constraint is the guard
            # against the vanishingly rare race rather than a lock.
            last = (DiscountType.objects.exclude(code__isnull=True)
                    .order_by("-code").values_list("code", flat=True).first())
            n = int(last.split("-")[1]) + 1 if last else 1
            self.code = f"PR-{n:04d}"
        if not self.group_id:
            self.group_id = self.id
        super().save(*args, **kwargs)


class DiscountCondition(models.Model):
    """One row of a combination discount: a product or a category, and how
    many pieces of it the cart must hold.  All rows must be met together."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    discount_type = models.ForeignKey(
        DiscountType, on_delete=models.CASCADE, related_name="conditions",
    )
    # Exactly one of the two is set.
    product = models.ForeignKey(
        Product, on_delete=models.CASCADE, null=True, blank=True, related_name="+",
    )
    category = models.ForeignKey(
        Category, on_delete=models.CASCADE, null=True, blank=True, related_name="+",
    )
    min_qty = models.PositiveIntegerField(default=1)
    sort_order = models.IntegerField(default=0)

    class Meta:
        ordering = ["sort_order"]

    def __str__(self) -> str:
        target = self.product or self.category
        return f"{target} ≥ {self.min_qty}"


# ─── Upsell suggestions ──────────────────────────────────────────────────────
# "Customers who ordered this also ordered…", surfaced to the cashier in the
# POS product column.  Two tables with deliberately opposite lifecycles:
# ``SuggestionRule`` is machine-generated and rewritten wholesale by the
# ``mine_suggestions`` cron; ``SuggestionOverride`` is hand-made by an admin and
# never touched by the job.  Keeping them apart is what lets the job truncate
# freely without ever destroying a human decision.

class SuggestionRule(models.Model):
    """One mined "if the cart holds X, suggest Y" rule.

    Populated by ``manage.py mine_suggestions`` from real basket history, in
    three tiers that form a fallback ladder at serve time:

      * ``rule``    — an association rule from the Apriori algorithm
                      (``efficient-apriori``).  Its unique contribution over
                      the tier below is *multi-item* antecedents
                      ({Latte, Croissant} → Cookie), which plain counting
                      cannot cheaply give you.  Gated behind a basket-count
                      threshold, so at low volume this tier is simply empty.
      * ``pair``    — pairwise co-occurrence lift.  Produces useful output at
                      volumes where Apriori can't clear its own thresholds, so
                      in practice this is the tier that carries the feature.
      * ``popular`` — branch top sellers.  The cold-start floor; works from the
                      very first order ever rung up.

    ``branch`` is NULL for the two learned tiers: pairings are mined once
    across every branch's history and served everywhere.  Only one branch has
    enough multi-item receipts to learn anything on its own, so scoping the
    learning per-branch would leave the other eleven permanently ignorant —
    the shop knows things no single quiet branch can discover alone.
    ``popular`` stays per-branch, because "what sells best here" is inherently
    local and means nothing pooled.

    ``score`` is only comparable *within* a kind, which is why the endpoint
    walks the tiers in order rather than sorting the whole table at once.
    """
    KIND_CHOICES = [
        ("rule", "Association rule"),
        ("pair", "Pairwise lift"),
        ("popular", "Popularity"),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="suggestion_rules",
        null=True, blank=True,
    )
    kind = models.CharField(max_length=8, choices=KIND_CHOICES, default="pair")

    # Sorted, normalised product *names* joined by "|" — "" for the popularity
    # tier, which has no antecedent.
    #
    # Names rather than product ids because a rule has to cross branches.  Each
    # branch owns a separate Product row for the same item, so an id-keyed rule
    # learned at Krabi could never be applied at Silom.  Names are what the two
    # have in common: 10 of the 12 branches carry byte-identical 52-product
    # catalogues.  ``OrderItem.name`` is a snapshot, so this also survives a
    # product being deleted.
    #
    # A joined string rather than a Postgres ArrayField because the test
    # settings run on SQLite, and because it turns the subset lookup into one
    # plain ``__in`` against a btree index.
    antecedent_key = models.CharField(max_length=420, blank=True, default="")
    antecedent_size = models.IntegerField(default=0)

    # The suggested item, again by normalised name.  Resolved to the *serving*
    # branch's own Product row at request time, which is what stops a branch
    # being offered something it does not stock.
    consequent_name = models.CharField(max_length=200, blank=True, default="")

    support = models.FloatField(default=0)       # P(antecedent ∪ consequent)
    confidence = models.FloatField(default=0)    # P(consequent | antecedent)
    lift = models.FloatField(default=0)          # 1.0 == statistically independent
    basket_count = models.IntegerField(default=0)  # the honest sample size
    score = models.FloatField(default=0)         # what the endpoint sorts on
    generated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-score"]
        constraints = [
            models.UniqueConstraint(
                fields=["branch", "kind", "antecedent_key", "consequent_name"],
                name="uniq_suggestion_rule",
            ),
        ]
        # Exactly the serving access path: filter branch + antecedent_key__in,
        # take the best scores.  ``kind`` is deliberately absent — the endpoint
        # buckets by it in Python, and the job rewrites this table wholesale so
        # every extra index is pure write cost.
        indexes = [models.Index(fields=["branch", "antecedent_key", "-score"])]

    def __str__(self) -> str:
        return f"{self.kind}: {self.antecedent_key or '*'} → {self.consequent_name}"


class SuggestionOverride(models.Model):
    """An admin's manual "always suggest this" / "never suggest this".

    Exists because mined rules need history and a new branch has none, and
    because someone who runs the shop knows things the till has never seen —
    that the new pastry needs pushing, that nobody wants bottled water offered.

    A block always beats a pin.  Both are the admin's own instruction, but
    "never do this" is the safer one to honour when they contradict.
    """
    MODE_CHOICES = [("pin", "Always suggest"), ("block", "Never suggest")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="suggestion_overrides",
    )
    mode = models.CharField(max_length=8, choices=MODE_CHOICES, default="pin")

    # "when the cart contains this" — NULL means "whatever is in the cart".
    # CASCADE rather than SET_NULL: SET_NULL would silently promote a scoped
    # rule into an unconditional one the day its trigger product is deleted.
    trigger = models.ForeignKey(
        "Product", on_delete=models.CASCADE, related_name="+",
        null=True, blank=True,
    )
    product = models.ForeignKey(
        "Product", on_delete=models.CASCADE, related_name="+",
    )
    sort_order = models.IntegerField(default=0)
    note = models.CharField(max_length=200, blank=True, default="")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "created_at"]
        # Two partial constraints rather than one: Django 4.2 on Postgres
        # treats NULLs as distinct, so a single constraint spanning ``trigger``
        # would not stop the same unconditional block being added twice.
        constraints = [
            models.UniqueConstraint(
                fields=["branch", "mode", "trigger", "product"],
                condition=models.Q(trigger__isnull=False),
                name="uniq_suggestion_override_scoped",
            ),
            models.UniqueConstraint(
                fields=["branch", "mode", "product"],
                condition=models.Q(trigger__isnull=True),
                name="uniq_suggestion_override_global",
            ),
        ]
        indexes = [models.Index(fields=["branch", "active"])]

    def __str__(self) -> str:
        return f"{self.mode} {self.product_id}"


# ─── Peak (full tax-invoice) integration ────────────────────────────────────
# The customer-receipt landing page lets shoppers request a "full tax
# invoice" — the form data goes to Peak's API and produces a downloadable
# tax-invoice document, mirroring what Shopster's Django app already does
# for SilomPOS / Grab / Buzzb. These three models cover what we need to
# replicate that flow ourselves.

class PeakProductMap(models.Model):
    """Maps one of our Products to its Peak product code, so receipt
    submissions don't have to create a fresh Peak product for every item
    every time.  Created lazily — on the first receipt that includes a
    product, we POST /products to Peak, get a code back, and cache the
    pair here.  Subsequent receipts reuse it."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    product = models.OneToOneField(
        Product, on_delete=models.CASCADE, related_name="peak_map",
    )
    peak_code = models.CharField(max_length=64, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)


class PeakRequest(models.Model):
    """Audit log of every outbound Peak API call.  Mirrors the structure
    of Shopster's PeakRequest table — invaluable for debugging when a
    receipt fails to materialise (the response body is the only source
    of truth for Peak's error codes)."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    url = models.TextField()
    method = models.CharField(max_length=8)
    headers = models.JSONField(null=True, blank=True)
    body = models.JSONField(null=True, blank=True)
    response = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["-created_at"])]



class ConsolidatedReceipt(models.Model):
    """The one Peak receipt that bills a whole branch-day.

    This row is what makes ``consolidate_daily --issue`` safe to re-run: it is
    the only record of whether a branch-day has already been billed. Without
    it a second run enqueues a second receipt for the same sales and nothing
    detects the double-count — Peak accepts both, and the first document's
    code is nowhere to void from.

    ``unique_together`` on (branch, date) is the hard guarantee; the queue id
    and response are the soft state of one issuance attempt:

    * ``peak_queue_id`` set, ``response`` null — enqueued, not yet confirmed.
      A re-run polls this queue id instead of enqueuing again.
    * ``response`` set — Peak materialised the document; its ``code`` is what
      a later reissue must void first.
    * ``needs_reissue`` — a late or voided bill landed in a day already
      billed, so the figures are stale. SilomPOS calls this
      ``is_reconsolidate``. Raised by ``peak.flag_branch_day_for_reissue``
      from the write paths that can invalidate a filed receipt (a bill
      getting its own tax invoice, a void, an un-void), and cleared only by
      the reissue sweep in ``consolidate_daily --issue`` once the stale
      document has actually been voided and replaced. A row that stays
      flagged is a branch-day Peak is still describing wrongly.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="consolidated_receipts",
    )
    date = models.DateField(db_index=True)
    # "" for a retail branch: one receipt a day.  The CS branch files one per
    # channel (a source code, "internal", or "hr" for the monthly HR receipt
    # dated the month's last day) — see bravepos.cs_peak.
    channel = models.CharField(max_length=24, blank=True, default="")
    peak_queue_id = models.CharField(max_length=128, blank=True, default="")
    response = models.JSONField(null=True, blank=True)
    needs_reissue = models.BooleanField(default=False)
    # Exactly the bills this receipt covers. Set (not added to) on every
    # issuance so a reissued receipt never keeps links to bills the live
    # document doesn't count.
    orders = models.ManyToManyField(
        Order, related_name="consolidated_receipts", blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-date"]
        unique_together = [("branch", "date", "channel")]

    def __str__(self):
        channel = f" {self.channel}" if self.channel else ""
        return f"{self.date} {self.branch_id}{channel} ({self.peak_code or 'pending'})"

    @property
    def peak_code(self) -> str:
        """The live Peak document code, once the queue has materialised it.
        Empty while the receipt is still queued."""
        receipts = (self.response or {}).get("PeakReceipts", {}).get("receipts") or []
        return receipts[0].get("code") or "" if receipts else ""


class PeakClientToken(models.Model):
    """Singleton-ish row holding Peak's rotating client token.  On a
    fresh install seed it from the env var PEAK_CLIENT_TOKEN.  The token
    refresh flow (when Peak returns resCode '600') is intentionally
    out-of-band for now — set up an admin/cron task to update this row
    when the token expires."""
    id = models.CharField(primary_key=True, max_length=16, default="default")
    token = models.CharField(max_length=512)
    updated_at = models.DateTimeField(auto_now=True)


# ─── Stock Documents (multi-line stock-in / stock-out) ───────────────────────
class StockDocument(models.Model):
    """A multi-line stock-in or stock-out document — the SilomPOS-style
    inventory paperwork (vendor / receiver, reference no., a table of
    product lines).  Saving one applies the per-line stock deltas and
    snapshots a StockMovement per line so the movement ledger stays the
    single source of truth for on-hand quantities."""
    TYPES = [
        ("in", "Stock in"),
        ("out", "Stock out"),
        ("adjust", "Adjust stock"),
        ("check", "Check stock"),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="stock_documents",
        null=True, blank=True,
    )
    type = models.CharField(max_length=8, choices=TYPES)
    document_no = models.CharField(max_length=64, db_index=True)
    document_name = models.CharField(max_length=200, blank=True, default="")  # adjust / check
    adjust_type = models.CharField(max_length=8, blank=True, default="")      # "A+" / "A-"
    ref_no = models.CharField(max_length=120, blank=True, default="")  # purchasing / ref doc no.
    vendor = models.CharField(max_length=200, blank=True, default="")    # stock-in
    receiver = models.CharField(max_length=200, blank=True, default="")  # stock-out
    # Snapshot of the chosen stock-in or stock-out type at the time of the document,
    # so renaming or deleting a reason later never rewrites history — the same
    # reasoning as ShiftMovement.category. Blank on older documents and other types.
    reason = models.CharField(max_length=120, blank=True, default="")
    note = models.TextField(blank=True, default="")
    tax_included = models.BooleanField(default=False)
    avg_cost = models.BooleanField(default=False)  # "AVG Cost Calculate" toggle (stock-in)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_by = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        # Register the creation event atomically, including direct ORM saves.
        # Daily counter locks and chat delivery run only after this commits.
        if self._state.adding and self.branch_id and self.type in ("in", "out"):
            from django.db import router, transaction
            using = kwargs.get("using") or router.db_for_write(type(self), instance=self)
            with transaction.atomic(using=using):
                return super().save(*args, **kwargs)
        return super().save(*args, **kwargs)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["branch", "type", "-created_at"]),
        ]


class StockDocumentAlertDay(models.Model):
    """Serialize daily creations and record when the alert threshold was reached.

    Keep the reservation after a document is deleted. Chat delivery uses the
    existing best-effort SeaTalk sender and must never undo stock changes.
    """
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE)
    document_type = models.CharField(max_length=8, choices=[("in", "Stock in"), ("out", "Stock out")])
    day = models.DateField()
    document_count = models.PositiveIntegerField(default=0)
    triggered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["branch", "document_type", "day"], name="unique_stock_document_alert_day",
            ),
        ]


class StockDocumentAlertEvent(models.Model):
    """Durable creation records; deleting a document must not reset its count."""
    document_id = models.UUIDField(unique=True)
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE)
    document_type = models.CharField(max_length=8)
    day = models.DateField()
    created_at = models.DateTimeField()
    processed = models.BooleanField(default=False)

    class Meta:
        indexes = [
            models.Index(fields=["branch", "document_type", "day", "processed"]),
        ]


class StockDocumentItem(models.Model):
    """One product line of a StockDocument.  Name / barcode are snapshotted
    so later product edits never rewrite the document."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        StockDocument, on_delete=models.CASCADE, related_name="items",
    )
    product = models.ForeignKey(
        Product, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="stock_document_items",
    )
    barcode = models.CharField(max_length=64, blank=True, default="")
    product_name = models.CharField(max_length=200, blank=True, default="")
    qty = models.DecimalField(max_digits=12, decimal_places=2, default=0)  # in/out qty OR adjust update-delta
    price = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Reconcile flow (adjust / check): snapshot of on-hand before the count and
    # the counted ("reconcile") target.  ``qty`` carries the resulting delta.
    before_qty = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    reconcile_qty = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Stock in by a buying unit (``ProductStockUnit``): what staff typed —
    # "2" of "KG" at "฿200" with "4" pieces per KG.  ``qty`` and ``price``
    # above stay in the product's own unit (8 pcs at ฿50) so every report,
    # export and stock count reads them unchanged.  Blank = typed in the
    # product's own unit.  Nullable as well as blank: data migrations replayed
    # on older model states (tests of 0104) insert rows without it.
    entry_unit = models.CharField(max_length=64, null=True, blank=True, default="")
    entry_qty = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    entry_factor = models.PositiveIntegerField(null=True, blank=True)
    entry_price = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)


class StockDocumentImage(models.Model):
    """A photo attached to a stock document (the backoffice's Create stock out).

    Stored in the database like product images — this project has no media
    storage, and the database is what gets backed up. Each photo is downscaled
    and re-encoded as JPEG on upload (``images.compress_attachment``), so a row
    is a few hundred KB, not a multi-MB phone original. Lists never load these;
    only the single-document page links to them, and they are served one by one
    by ``backoffice.views.stock_document_image``.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    document = models.ForeignKey(
        StockDocument, on_delete=models.CASCADE, related_name="images",
    )
    data = models.BinaryField()
    content_type = models.CharField(max_length=40, default="image/jpeg")
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    original_name = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]


class PeriodicStockCheck(models.Model):
    """One save of the backoffice Periodic stock check page.

    The stock it moved lives on the Stock In / Stock Out it filed; this row is
    the proof the branch counted at all — a count where everything matched
    files no document, and still counts.  ``periodic_check_alerts`` reads the
    latest one per branch."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(Branch, on_delete=models.CASCADE, related_name="periodic_checks")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.CharField(max_length=120, blank=True, default="")
    counted = models.PositiveIntegerField(default=0)  # products with a count typed
    stock_in = models.ForeignKey(StockDocument, on_delete=models.SET_NULL,
                                 null=True, blank=True, related_name="+")
    stock_out = models.ForeignKey(StockDocument, on_delete=models.SET_NULL,
                                  null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["branch", "-created_at"])]


class PeriodicCheckWatch(models.Model):
    """The overdue-check job's memory of one branch.

    ``since`` is the day the job first saw the branch open — a branch that has
    never counted is measured from then, not from the beginning of time, so
    the first run doesn't report every branch at once.  ``last_alerted_on``
    keeps a second run on the same day from posting again."""
    branch = models.OneToOneField(Branch, on_delete=models.CASCADE,
                                  related_name="periodic_check_watch")
    since = models.DateField()
    last_alerted_on = models.DateField(null=True, blank=True)


# ─── Production requests (branch → central kitchen) ─────────────────────────
class ProductionLeadTime(models.Model):
    """An append-only, effective-dated lead time for one branch.

    The same idea as ``ProductionCutoffPolicy``: a row applies to delivery
    dates from ``effective_from`` until a newer row for the branch takes
    over, and ``effective_from`` is the first date still open when the change
    was made, so shortening a lead time cannot reopen a closed date.  A
    branch with no row has the original lead time of 1 day.
    """
    id = models.BigAutoField(primary_key=True)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="production_lead_times",
    )
    lead_days = models.PositiveSmallIntegerField()
    effective_from = models.DateField()
    activated_at = models.DateTimeField()
    changed_by_name = models.CharField(max_length=120, blank=True, default="")

    class Meta:
        ordering = ["branch", "effective_from", "id"]
        indexes = [
            models.Index(fields=["branch", "effective_from", "id"], name="bravepos_plt_branch_eff_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.branch_id} {self.lead_days}d from {self.effective_from}"


class ProductionDeliveryDate(models.Model):
    """A date the kitchen delivers to a branch, ticked by logistics.  A
    branch's production request can only be made for these dates."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="production_delivery_dates",
    )
    delivery_date = models.DateField()
    created_by_name = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["delivery_date", "branch__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["branch", "delivery_date"],
                name="production_delivery_date_one_per_branch",
            ),
        ]
        indexes = [models.Index(fields=["delivery_date"], name="bravepos_pdd_date_idx")]

    def __str__(self) -> str:
        return f"{self.branch_id} {self.delivery_date}"


class ProductionCutoffPolicy(models.Model):
    """An append-only, effective-dated production request deadline rule.

    A row applies from ``effective_from`` until a newer row takes over.  The
    policy table, rather than request rows, preserves a closed date even when
    nobody has opened its request form yet.
    """
    class Source(models.TextChoices):
        LEGACY_BASELINE = "legacy_baseline", "Legacy baseline"
        ADMIN_CHANGE = "admin_change", "Admin change"

    id = models.BigAutoField(primary_key=True)
    effective_from = models.DateField()
    cutoff = models.TimeField()
    activated_at = models.DateTimeField()
    source = models.CharField(max_length=32, choices=Source.choices)

    class Meta:
        ordering = ["effective_from", "id"]
        indexes = [
            models.Index(fields=["effective_from", "id"], name="bravepos_pc_effective_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.effective_from} {self.cutoff} ({self.source})"


class ProductionRequest(models.Model):
    """What one branch asks the central kitchen to make and send for one
    delivery date.  One per branch per date: opening the same branch and date
    again edits this row rather than adding a second order for the kitchen to
    add up.  Editable until ``production.locks_at(delivery_date)`` — see
    ``Settings.production_cutoff``.

    Deliberately not a StockDocument.  Nothing here moves stock, and the
    branch's stock-in must never be able to read the packed figures: the
    person receiving the delivery is meant to count it, not copy a number.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    branch = models.ForeignKey(
        "Branch", on_delete=models.CASCADE, related_name="production_requests",
    )
    delivery_date = models.DateField()
    created_by = models.ForeignKey(
        Staff, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="production_requests",
    )
    # Name snapshots, so the history still reads right after a rename.
    created_by_name = models.CharField(max_length=120, blank=True, default="")
    updated_by_name = models.CharField(max_length=120, blank=True, default="")
    # Incremented only when requested quantities change.  Packing has its own
    # per-item revisions so an unrelated packed cell does not stale this form.
    revision = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-delivery_date", "branch__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["branch", "delivery_date"],
                name="production_request_one_per_branch_date",
            ),
        ]
        indexes = [models.Index(fields=["delivery_date"])]

    def __str__(self) -> str:
        return f"{self.branch_id} {self.delivery_date}"


class ProductionRequestItem(models.Model):
    """One product on a request: how many the branch asked for, and how many
    the packer says went into the delivery.

    Products are per-branch rows, so the kitchen and packer screens line the
    same cookie up across branches by ``match_key``: its name, which is unique
    per branch and the same at every branch (a rename reaches every copy).
    Name, barcode, category, group and sort position are snapshotted, so a
    later catalogue edit never moves a request that has already been baked
    from; a rename moves only requests still open (``production.follow_rename``).
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    request = models.ForeignKey(
        ProductionRequest, on_delete=models.CASCADE, related_name="items",
    )
    product = models.ForeignKey(
        Product, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="production_request_items",
    )
    product_name = models.CharField(max_length=200)
    barcode = models.CharField(max_length=64, blank=True, default="")
    # "n:<lower-cased name>" — see ``production.match_key``.  Lines saved
    # before names became the key hold "b:<barcode>"; ``production.item_key``
    # reads those as their product's name.
    match_key = models.CharField(max_length=210)
    category_name = models.CharField(max_length=120, blank=True, default="")
    parent_category_name = models.CharField(max_length=120, blank=True, default="")
    category_order = models.IntegerField(default=0)
    product_order = models.IntegerField(default=0)
    requested_qty = models.PositiveIntegerField(default=0)
    # None = the packer has not entered a number; 0 is a real answer (none sent).
    packed_qty = models.PositiveIntegerField(null=True, blank=True)
    packed_by_name = models.CharField(max_length=120, blank=True, default="")
    packed_at = models.DateTimeField(null=True, blank=True)
    # Changes to either requested or packed quantity advance this cell token.
    revision = models.PositiveBigIntegerField(default=0)

    class Meta:
        ordering = ["category_order", "category_name", "product_order", "product_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["request", "match_key"],
                name="production_item_one_per_product",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.product_name} ×{self.requested_qty}"


# ─── Audit log ───────────────────────────────────────────────────────────────
class AuditLog(models.Model):
    """Append-only record of who changed what, when, and from where.

    Written automatically — nothing calls this model by hand in normal flows:

    * ``bravepos.audit`` hooks ``post_save`` / ``post_delete`` / ``m2m_changed``
      on the registered models and stores a field-level before/after diff.
    * ``backoffice.middleware.AuditContextMiddleware`` supplies the actor and
      request metadata (IP, path, user agent) via a thread-local.
    * Django's ``user_logged_in`` / ``user_login_failed`` / ``user_logged_out``
      signals write the auth rows.

    Rows are never updated. Deletion is a manual retention decision.
    """
    ACTION_CHOICES = [
        ("create", "Created"),
        ("update", "Updated"),
        ("delete", "Deleted"),
        ("login", "Signed in"),
        ("login_failed", "Sign-in failed"),
        ("logout", "Signed out"),
        ("export", "Exported"),
        ("reveal", "Viewed PIN"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    at = models.DateTimeField(default=timezone.now, db_index=True)

    # Actor. The FK goes null if the staff row is later deleted, which is why
    # the name/role/login are snapshotted as plain text alongside it.
    actor = models.ForeignKey(
        Staff, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="audit_entries",
    )
    actor_label = models.CharField(max_length=200, blank=True, default="")
    actor_role = models.CharField(max_length=32, blank=True, default="")

    action = models.CharField(max_length=16, choices=ACTION_CHOICES, db_index=True)
    # Target — stored as strings so a deleted object still reads sensibly.
    model = models.CharField(max_length=64, blank=True, default="", db_index=True)
    object_id = models.CharField(max_length=64, blank=True, default="")
    object_label = models.CharField(max_length=250, blank=True, default="")

    branch = models.ForeignKey(
        "Branch", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="audit_entries",
    )

    # {"field": {"from": ..., "to": ...}} for updates; the full field map for
    # creates/deletes. Secrets (passwords, PINs, API keys) are redacted by
    # ``bravepos.audit.REDACTED_FIELDS`` before they ever reach this column.
    changes = models.JSONField(default=dict, blank=True)

    # Request context — blank for shell/management-command writes.
    source = models.CharField(max_length=16, blank=True, default="")  # backoffice | api | shell
    method = models.CharField(max_length=8, blank=True, default="")
    path = models.CharField(max_length=300, blank=True, default="")
    ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True, default="")
    note = models.CharField(max_length=300, blank=True, default="")

    class Meta:
        ordering = ["-at"]
        indexes = [
            models.Index(fields=["-at"]),
            models.Index(fields=["actor", "-at"]),
            models.Index(fields=["model", "-at"]),
            models.Index(fields=["action", "-at"]),
        ]

    def __str__(self) -> str:
        who = self.actor_label or "system"
        target = f"{self.model} {self.object_label}".strip()
        return f"{who} {self.action} {target}".strip()

    @property
    def change_count(self) -> int:
        return len(self.changes or {})


# ─── App distribution (the APK staff install on a till) ─────────────────────
class AppRelease(models.Model):
    """One published Android build, listed on the public ``/app/`` page.

    The APK itself is NOT stored here.  A build is ~160 MB, and this box is
    the same one serving the tills: keeping the binaries would mean a growing
    disk and a pruning job, and streaming one out through gunicorn would hold
    one of three sync workers for the whole download — long enough on a weak
    connection to trip the 120 s worker timeout and kill the transfer
    half-finished.  So Google Drive keeps the bytes and this table keeps the
    pointer.  ``/app/dl/<token>`` is a redirect; the file travels Google →
    tablet and never touches us.

    That trade has one requirement: the Drive file must be shared *anyone with
    the link*.  The device doing the installing is normally a brand-new tablet
    with no Google account signed in, so a private file cannot be fetched at
    all — not by the tablet, and not by us either without a service account.

    There is no ``is_current`` flag.  "Current" is derived — the most recently
    published row (see ``current()``) — because a flag on every row is a thing
    that can end up set on two of them, or on none.  Rolling back is un-ticking
    ``published`` on the bad build.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # ``version`` is what a human reads (expo's ``version``, e.g. "1.4.1").
    version = models.CharField(max_length=32)

    # ``version_code`` is what Android enforces — it refuses to install over a
    # build with a higher one — so it is shown rather than left to be
    # discovered as a failed install.  Optional, and deliberately NOT unique:
    # `preview` in eas.json has no `autoIncrement`, so every build to date is
    # code 1.  Turning that on is what would make this field meaningful; until
    # then it repeats, and 0 means "not recorded".
    version_code = models.PositiveIntegerField(default=0, db_index=True)

    # The EAS build this came from.  With four builds all calling themselves
    # 1.4.1 at code 1, this is currently the only thing that tells two of them
    # apart — and it is already in the artifact's filename
    # (``application-<build_id>.apk``), so it costs nothing to carry.
    build_id = models.CharField(max_length=64, blank=True, default="")

    drive_file_id = models.CharField(max_length=128)
    size_bytes = models.BigIntegerField(default=0)
    notes = models.TextField(blank=True, default="")

    # Unlisting a build hides it from /app/ and, if it was the newest, promotes
    # the one below it back to current.
    published = models.BooleanField(default=True)
    published_at = models.DateTimeField(default=timezone.now, db_index=True)

    # The only secret in the download URL.  Not the row's UUID: that appears in
    # backoffice URLs, and a link handed to a device should stay revocable by
    # re-rolling this alone.
    token = models.CharField(max_length=64, unique=True, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Publish order, not version order: it is what the operator actually
        # controls, and it stays correct whether or not version codes ever
        # start incrementing.
        ordering = ["-published_at", "-version_code"]

    def __str__(self) -> str:
        return f"Brave POS {self.version} ({self.label})"

    @staticmethod
    def new_token() -> str:
        return secrets.token_urlsafe(24)

    def save(self, *args, **kwargs):
        if not self.token:
            self.token = self.new_token()
        super().save(*args, **kwargs)

    @classmethod
    def current(cls):
        """The build /app/ offers by default — the most recently published."""
        return cls.objects.filter(published=True).first()

    @property
    def label(self) -> str:
        """Short tag distinguishing this build from another of the same version."""
        if self.version_code:
            return f"build {self.version_code}"
        if self.build_id:
            return self.build_id[:8]
        return ""

    @property
    def filename(self) -> str:
        """What the file should be called once it lands on the tablet.

        Drive serves whatever the file is named there, so this is what the
        upload should be named too — the name carries the version, which is
        the whole reason there is no rename-the-latest-one ritual.
        """
        suffix = self.version_code or (self.build_id[:8] if self.build_id else "")
        return f"bravepos-{self.version}-{suffix}.apk" if suffix else f"bravepos-{self.version}.apk"

    @property
    def size_mb(self) -> float:
        return round(self.size_bytes / (1024 * 1024), 1) if self.size_bytes else 0.0


# ─── Till devices ───────────────────────────────────────────────────────────
class TillDevice(models.Model):
    """One row per tablet (or phone) that has ever talked to the POS API.

    Answers "which tablet, at which branch, runs which app build and OTA" —
    something nothing else could: Sentry only sees a 1.4.1 till when it throws,
    Play Console has too few devices to report, and ``BranchSession`` rows are
    deleted on logout, taking the tablet with them.

    Written by ``till_devices.touch`` from inside ``views.get_session``, i.e. on
    the authenticated API calls the till already makes, from the ``X-App-*`` /
    ``X-Device-*`` headers ``frontend/lib/deviceHeaders.ts`` adds.  A till whose
    bundle predates those headers is still recorded — keyed by the ``device_id``
    it sent at PIN login — with the version columns left blank.

    Not in ``audit.AUDITED``: it is telemetry, rewritten every minute.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # The random id the app keeps for its lifetime (frontend/lib/deviceId.ts).
    device_id = models.CharField(max_length=64, unique=True)
    branch = models.ForeignKey(
        "Branch", null=True, blank=True, on_delete=models.SET_NULL, related_name="devices",
    )
    staff = models.ForeignKey(
        Staff, null=True, blank=True, on_delete=models.SET_NULL, related_name="devices",
    )
    platform = models.CharField(max_length=16, blank=True, default="")      # android / ios
    manufacturer = models.CharField(max_length=64, blank=True, default="")  # samsung
    model = models.CharField(max_length=64, blank=True, default="")         # SM-X230
    os_version = models.CharField(max_length=32, blank=True, default="")    # 16
    app_version = models.CharField(max_length=32, blank=True, default="")   # 1.4.1
    runtime_version = models.CharField(max_length=32, blank=True, default="")
    channel = models.CharField(max_length=32, blank=True, default="")       # production / preview
    # Blank on a till running the bundle shipped inside the APK (no OTA yet).
    update_id = models.CharField(max_length=64, blank=True, default="")
    update_published_at = models.DateTimeField(null=True, blank=True)
    is_embedded = models.BooleanField(null=True, blank=True)
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-last_seen_at"]

    def __str__(self) -> str:
        return f"{self.manufacturer} {self.model} ({self.device_id[:6]})".strip()

    @property
    def reports_version(self) -> bool:
        """False for a till whose bundle predates the version headers."""
        return bool(self.app_version or self.runtime_version)

    @property
    def short_update(self) -> str:
        """Last 6 characters of the OTA id — what the till's nav rail and
        Settings → About show (``OTA …b32167``), so the two can be matched."""
        return self.update_id[-6:] if self.update_id else ""


# ─── Inventory history ──────────────────────────────────────────────────────
class InventorySnapshot(models.Model):
    """One product's stock at one branch at the end of one past day.

    Written once, by the ``save_inventory_snapshots`` cron, when the day is
    more than ``inventory_history.OPEN_DAYS`` days old, and never changed.
    Backoffice › Inventory reads these for such a day instead of working it out.

    The branch and product are plain ids with their names beside them, not
    foreign keys: deleting either must not take its history along.
    """
    date = models.DateField()
    branch_id = models.UUIDField()
    branch_name = models.CharField(max_length=120)
    product_id = models.UUIDField()
    name = models.CharField(max_length=200)
    name_th = models.CharField(max_length=200, blank=True, default="")
    sku = models.CharField(max_length=64, blank=True, default="")
    barcode = models.CharField(max_length=64, blank=True, default="")
    category_name = models.CharField(max_length=120, blank=True, default="")
    stock = models.IntegerField()
    cost = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    par_level = models.IntegerField(default=0)
    # Units sold in the seven days ending that day, cancelled bills left out.
    sold_7d = models.IntegerField(default=0)
    last_received = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date", "branch_name", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["date", "product_id"], name="inventory_snapshot_once_a_day"),
        ]
        indexes = [
            models.Index(fields=["date", "branch_id"], name="inv_snapshot_date_branch_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.date} {self.branch_name}: {self.name}"


# ─── Customer-service orders ─────────────────────────────────────────────────
class Driver(models.Model):
    """Who takes a CS order out: an in-house rider or a carrier ("Inter
    Express", "Lalamove Bulk").  Managed in the backoffice; a driver who no
    longer works is switched off, never deleted, so old orders keep the name."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=120, unique=True)
    phone = models.CharField(max_length=32, blank=True, default="")
    active = models.BooleanField(default=True)
    sort_order = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["sort_order", "name"]

    def __str__(self) -> str:
        return self.name


class CsOrder(models.Model):
    """An order keyed by the customer-service team (take-order page).

    It is a draft — holding no stock and counted nowhere — until it is paid:
    Beam (QR or card) when Beam confirms, transfer or cash when it is saved,
    since neither can be verified.  Paying it rings up a normal ``Order`` at
    the CS team branch (``order``), exactly like a till sale; everything a till
    sale has no room for — address, delivery time, recipient, source, chat
    link, driver — stays here.  Editing a paid order voids its sale and rings
    up a corrected one (``sale_history`` keeps the old numbers), the way a
    cashier corrects a bill.  See ``bravepos.cs_orders``.
    """
    STATUS_CHOICES = [
        ("draft", "Draft"),          # not paid; holds nothing
        ("placed", "Placed"),        # paid; a sale exists
        ("fulfilled", "Fulfilled"),  # delivered or collected
        ("cancelled", "Cancelled"),
    ]
    PAYMENT_CHOICES = [
        ("beam_qr", "Beam QR"),
        ("beam_card", "Beam card"),
        ("transfer", "Transfer"),
        ("cash", "Cash"),
    ]
    # "temp": Shopster's manual delivery, "Temperature Controlled Delivery" —
    # a fixed fee (TEMP_CONTROLLED_FEE), no Lalamove quote (owner, 2026-12-15).
    VEHICLE_CHOICES = [("bike", "Bike"), ("car", "Car"), ("temp", "Temperature Controlled")]
    TEMP_CONTROLLED_FEE = Decimal("250")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # "CS000123": what the customer is told before anything is paid.  The
    # sale's own order number only exists once it is.
    reference = models.CharField(max_length=16, unique=True)
    # The marketplace's own order number for an order imported from it (TikTok
    # Shop: bravepos.cs_imports).  Blank for an order CS took by hand.
    channel_order_id = models.CharField(max_length=40, blank=True, default="")
    # The Shopster (instamator) order this was imported from at go-live.  Such
    # an order was paid, receipted at PEAK and given CRM points by Shopster, so
    # it has no BravePOS sale and its items and price cannot change here
    # (bravepos.shopster_import, decided 2026-12-04).
    shopster_order_id = models.PositiveIntegerField(null=True, blank=True, unique=True)
    # What Shopster billed it with: {"peak_receipt_code", "crm_order_id",
    # "unknown"}.  The first change to its bill (or a cancel) voids these and
    # bills it here instead ("voided_at" is then set) — cs_orders.take_over.
    shopster_billing = models.JSONField(default=dict, blank=True)
    branch = models.ForeignKey(Branch, on_delete=models.PROTECT, related_name="cs_orders")
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="draft")
    order = models.OneToOneField(
        Order, on_delete=models.SET_NULL, null=True, blank=True, related_name="cs_order")
    # Order numbers of sales this order had before an edit re-rang it.
    sale_history = models.JSONField(default=list, blank=True)

    # Customer.  ``customer`` is the shared customer book entry (by phone).
    customer = models.ForeignKey(
        Customer, on_delete=models.SET_NULL, null=True, blank=True, related_name="cs_orders")
    customer_name = models.CharField(max_length=200, blank=True, default="")
    phone = models.CharField(max_length=32, blank=True, default="")
    source = models.CharField(max_length=24, blank=True, default="")      # cs_orders.SOURCES
    source_name = models.CharField(max_length=200, blank=True, default="")
    chat_url = models.URLField(max_length=500, blank=True, default="")
    tags = models.JSONField(default=list, blank=True)                    # cs_orders.TAGS

    # The cart: [{product_id, name, price, qty, add_ons: [{add_on_id, name, price, qty}]}].
    # Prices are the CS branch's own, re-read on every save.
    items = models.JSONField(default=list, blank=True)

    # Fulfilment.  Deliveries leave from ``pickup_branch`` too (BIO HOUSE).
    is_delivery = models.BooleanField(default=False)
    pickup_branch = models.ForeignKey(
        Branch, on_delete=models.SET_NULL, null=True, blank=True, related_name="cs_pickups")
    delivery_at = models.DateTimeField(null=True, blank=True)
    address = models.TextField(blank=True, default="")
    address_info = models.CharField(max_length=300, blank=True, default="")
    lat = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    lng = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    recipient_name = models.CharField(max_length=200, blank=True, default="")
    recipient_phone = models.CharField(max_length=32, blank=True, default="")
    vehicle = models.CharField(max_length=8, choices=VEHICLE_CHOICES, default="bike")
    # What Lalamove quoted, and the fee charged (quote + markup, or as CS set it).
    delivery_quote = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    delivery_fee = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    driver = models.ForeignKey(
        Driver, on_delete=models.SET_NULL, null=True, blank=True, related_name="cs_orders")

    # Money.  Totals are worked out on the server (``cs_orders.price``) and
    # stored so the list and the summary never re-derive them.
    extra_discount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    extra_discount_reason = models.CharField(max_length=150, blank=True, default="")
    extra_charge = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    extra_charge_reason = models.CharField(max_length=150, blank=True, default="")
    # The one CRM reward on the order: {id, title, kind, value} as the CRM gave it.
    crm_reward = models.JSONField(null=True, blank=True)
    reward_discount = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    goods_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    payment_method = models.CharField(max_length=12, choices=PAYMENT_CHOICES, default="beam_qr")
    # Beam payment links made for this order, newest last: {id, url, amount, status}.
    beam_links = models.JSONField(default=list, blank=True)
    paid_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    customer_note = models.TextField(blank=True, default="")
    internal_note = models.TextField(blank=True, default="")
    # Buyer details for a tax invoice, when the customer asks for one (PDF).
    tax_invoice = models.JSONField(null=True, blank=True)
    # Where a delivery is on the road, as Shopster's in-house driver status
    # (owner, 2026-12-15).  Set by logistics only, from the orders list; empty
    # until then, never set on a pickup, and separate from ``status`` — it
    # never places, fulfils or cancels anything.
    DELIVERY_STATUS_CHOICES = [("on_going", "On going"), ("picked_up", "Picked up"), ("completed", "Completed")]
    delivery_status = models.CharField(max_length=12, choices=DELIVERY_STATUS_CHOICES, blank=True, default="")
    delivery_status_at = models.DateTimeField(null=True, blank=True)
    delivery_status_by = models.CharField(max_length=120, blank=True, default="")
    # Road distance (metres) and travel time (minutes: driving plus the
    # vehicle's buffer) from the dispatch point to the pin, as Shopster kept
    # them (bravepos.distance).  Empty for a pickup or when Google could not say.
    shipping_distance = models.PositiveIntegerField(null=True, blank=True)
    shipping_duration = models.PositiveIntegerField(null=True, blank=True)

    # Kitchen slip: printed once it is due; an edit or cancel asks for a reprint.
    printed_at = models.DateTimeField(null=True, blank=True)
    print_claimed_at = models.DateTimeField(null=True, blank=True)
    print_claimed_by = models.CharField(max_length=64, blank=True, default="")
    needs_reprint = models.BooleanField(default=False)

    created_by = models.ForeignKey(
        Staff, on_delete=models.SET_NULL, null=True, blank=True, related_name="cs_orders_created")
    created_by_name = models.CharField(max_length=120, blank=True, default="")
    updated_by_name = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    placed_at = models.DateTimeField(null=True, blank=True)
    fulfilled_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.CharField(max_length=120, blank=True, default="")

    class Meta:
        ordering = ["delivery_at", "created_at"]
        indexes = [
            models.Index(fields=["status", "delivery_at"]),
            models.Index(fields=["phone"]),
        ]
        constraints = [
            # One CS order per marketplace order: an import sent twice finds
            # the first instead of making a second.
            models.UniqueConstraint(fields=["channel_order_id"], condition=~models.Q(channel_order_id=""),
                                    name="cs_order_channel_order_once"),
        ]

    def __str__(self) -> str:
        return self.reference

    @property
    def ordered_at(self):
        """When the customer ordered.  ``created_at`` is when the row was
        saved here — for an order imported from Shopster that is the import
        day, so it is Shopster's own time (``placed_at``: its payment, else
        its creation) instead."""
        if self.shopster_order_id and self.placed_at:
            return self.placed_at
        return self.created_at

    @property
    def outstanding(self):
        """What is still owed: the whole total (less any part payment) on a
        draft, or what an edit that raised the price added on a placed order."""
        return max(self.total - self.paid_amount, 0)


class CsSlip(models.Model):
    """A photo kept with a CS order.  ``payment``: the transfer slip CS uploads
    as proof of a bank transfer.  ``reference``: a photo for the kitchen (the
    cake to copy, the logo to print), Shopster's "Reference File".  Stored like
    a stock document's photos — JPEG bytes, downscaled and stripped of EXIF by
    ``images.compress_attachment`` — or, for one carried over from Shopster,
    only its ``url``."""
    KIND_CHOICES = [("payment", "Transfer slip"), ("reference", "Reference photo")]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    cs_order = models.ForeignKey(CsOrder, on_delete=models.CASCADE, related_name="slips")
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default="payment")
    url = models.URLField(max_length=500, blank=True, default="")
    data = models.BinaryField(blank=True, default=b"")
    width = models.PositiveIntegerField(default=0)
    height = models.PositiveIntegerField(default=0)
    uploaded_by_name = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]


class ChannelListing(models.Model):
    """A BravePOS product created on Grab (at one outlet) or TikTok Shop.

    Ticking a channel on the product form makes a ``pending`` row; the
    ``push_channel_listings`` cron creates the item there and records what
    came back: ``done`` with the channel's own ids, or ``failed`` with the
    channel's reason, shown on the product and retried from there.  Create
    only: nothing is ever updated on the channel afterwards.

    The row is also the channel → product mapping the TikTok importer reads
    (decided 2026-12-03, P2): a TikTok SKU id names this product, and because
    it points at the product row a rename carries over by itself.  Rows for
    items instamator created are imported at cutover with ``source="imported"``.
    """
    CHANNEL_CHOICES = [("grab", "Grab"), ("tiktok", "TikTok Shop")]
    STATUS_CHOICES = [
        ("pending", "Waiting"), ("running", "Sending"),
        ("done", "Created"), ("failed", "Failed"),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    channel = models.CharField(max_length=8, choices=CHANNEL_CHOICES)
    # The product the item sells: the Grab outlet's branch copy, or for TikTok
    # the CS branch's copy (TikTok orders become CS orders).
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name="channel_listings")
    status = models.CharField(max_length=8, choices=STATUS_CHOICES, default="pending")
    external_id = models.CharField(max_length=64, blank=True, default="")      # Grab item / TikTok product
    external_sku_id = models.CharField(max_length=64, blank=True, default="")  # TikTok SKU
    # Add-on names an imported SKU stands for on top of the product (an
    # instamator variant, now an add-on: "1lb").  Empty for most.
    add_ons = models.JSONField(default=list, blank=True)
    error = models.TextField(blank=True, default="")
    notes = models.TextField(blank=True, default="")
    attempts = models.PositiveIntegerField(default=0)
    source = models.CharField(max_length=8, default="pushed")                   # pushed | imported
    requested_by = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["channel", "created_at"]
        constraints = [
            # A product is created once per channel from BravePOS.  Imported
            # rows may repeat it: each of its instamator variants had a SKU.
            models.UniqueConstraint(fields=["channel", "product"], condition=models.Q(source="pushed"),
                                    name="channel_listing_once_per_product"),
            models.UniqueConstraint(fields=["channel", "external_sku_id"], condition=~models.Q(external_sku_id=""),
                                    name="channel_listing_sku_once"),
        ]
        indexes = [models.Index(fields=["status"]), models.Index(fields=["channel", "external_sku_id"])]

    def __str__(self) -> str:
        return f"{self.get_channel_display()} {self.product_id} ({self.status})"
