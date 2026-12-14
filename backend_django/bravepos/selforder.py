"""Self-ordering service layer.

The rules that matter, in one place, so the HTTP views stay dumb:

  * **The customer's browser is not trusted.**  Prices are read from the
    Product table, never from the request.  ``price_cart`` is the only way a
    SelfOrder gets its money.
  * **One gateway object per draft, ever.**  ``start_payment`` is idempotent on
    the token.  Without that a customer could ask for a PromptPay QR *and* a
    card link — two live, payable charges for different amounts (card adds the
    fee) — and we'd have no idea which one they actually paid.
  * **Promotion is idempotent and gateway-verified.**  Several things poll the
    same draft (the customer's phone, the POS, the sweeper).  Exactly one Order
    may result.  The gateway is asked; the client is never believed.
  * **A hold is a time on the draft, not a stock move.**  ``Product.stock``
    stays what is on the shelf until the sale is real.  What self-order may
    still sell is stock minus ``held_quantities``, and a hold ends by itself.
    It stops self-order customers racing each other; the till ignores it.
    ``promote`` is not stock-checked: money that arrives while the hold is live
    is always a sale, even if that sends stock negative.
  * **A payment ends once, and never reopens.**  QR and card payments expire at
    Beam after ``HOLD_MINUTES`` (3), which is also when the hold ends and what
    the customer's countdown shows.  Closing a tab does nothing: on a phone it
    looks the same as leaving for a bank app.  Cancelling ends the hold now but
    leaves the draft ``pending``, because a charge cannot be cancelled at Beam
    and the pollers must still see a late payment.  Money that lands after the
    hold ended is not a sale: the stock may be gone, so the draft is marked
    ``late_paid`` and the customer gets a refund at the counter.
  * **The last units belong to the counter.**  Each product's
    ``counter_stock`` is taken off what self-order may sell.  A product at or
    below it stays on the menu but is counter-only; at zero it leaves the
    menu.  The till, again, ignores this.

Nothing here imports DRF or touches ``request``.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone as djtz
from django.utils.dateparse import parse_datetime

from . import discount_rules, discounts, gateways, images
from .gateways import BEAM_CARD_METHOD, BEAM_QR_METHOD, compute_order_charges
from .models import Branch, Order, Product, SelfOrder, Shift
from .orders import create_order_from_items

logger = logging.getLogger("bravepos")


def _placed_in_shift(draft: SelfOrder):
    """The shift open at the branch when this draft was created.

    A self-order is confirmed by a poll that can land minutes after payment —
    possibly after the cashier has closed the round.  Attributing it to the
    round it was *placed* in (rather than whatever is open at confirmation, or
    nothing) keeps it on exactly one shift summary.
    """
    when = draft.created_at
    return (
        Shift.objects.filter(branch=draft.branch, opened_at__lte=when)
        .filter(Q(closed_at__isnull=True) | Q(closed_at__gte=when))
        .order_by('-opened_at')
        .first()
    )

# Abuse limits.  There is no Redis and no CACHES block in settings, so a real
# token-bucket throttle would silently degrade to per-worker LocMemCache and be
# useless.  For a coffee-shop's volume, hard caps on the shape of a draft are
# the effective defence — they bound both gateway spam and absurd stock moves.
MAX_LINES_PER_ORDER = 40
MAX_QTY_PER_LINE = 50

# How long a customer has to pay before the sweeper gives up on the draft.
DRAFT_TTL_MINUTES = 120

# How long a customer's items stay reserved once they tap Pay: 3 minutes, and
# that is the countdown the payment page shows.  No grace on top any more: a
# payment made inside the hold is still a sale however late a poller or the
# sweeper (every 2 minutes) gets to it, because ``_paid_too_late`` goes by
# Beam's transaction time.  The cost is that the stock may be offered to the
# next customer for those few seconds, which ``promote`` already tolerates.
HOLD_MINUTES = 3
HOLD_GRACE_MINUTES = 0

# A payment may not start on a draft older than this.  DRAFT_TTL_MINUTES is also
# how far back the sweeper looks, so a late start could be paid after it has
# stopped looking.
DRAFT_PAYABLE_MINUTES = 60


class SelfOrderError(Exception):
    """Bad request from the customer's browser (surfaced as a 400)."""


def self_order_enabled(branch) -> bool:
    """The per-branch feature flag.  Deploying the code enables NO branch; each
    is turned on explicitly.  This — not the UUID in the URL — is what keeps a
    branch (e.g. biohouse) closed, because /api/branches leaks branch ids."""
    return bool(getattr(branch, 'self_order_enabled', False))


def branch_is_open(branch) -> bool:
    """Whether a customer can order from this branch right now.

    Two gates: the branch must be (1) opted into self-ordering, and (2) have an
    open shift — no open shift means nobody is at the till to see the order or
    the printed slip, so a customer could otherwise scan a leftover QR at 2am
    and pay into the void.
    """
    return self_order_enabled(branch) and Shift.objects.filter(
        branch=branch, status='open',
    ).exists()


def menu_image_ref(branch, product) -> str:
    """What the menu should put in ``image_url`` for one product.

    A hosted ``https://`` image is already small and already cacheable, so it
    passes straight through. A base64 ``data:`` URI does not: inlining those
    into the menu HTML is what made this page 648 KB, of which 583 KB was three
    products. Those become a URL to ``public_views.product_image``, carrying a
    content hash so the response can be cached hard and still never go stale.
    """
    raw = product.image_url or product.image_base64 or ''
    if not images.is_data_uri(raw):
        return raw
    return f'/order/{branch.id}/img/{product.id}/?v={images.digest(raw)}'


def held_quantities(branch, exclude_pk=None) -> dict[str, int]:
    """Units per product id under a live hold at this branch.

    Free lines count: they leave the shelf like any other.  A draft stops
    counting the moment its hold lapses, it fails, or it is paid, and paying
    moves the stock in the same transaction, so a unit is never counted twice.
    """
    drafts = SelfOrder.objects.filter(
        branch=branch, status='pending', hold_expires_at__gt=djtz.now(),
    )
    if exclude_pk is not None:
        drafts = drafts.exclude(pk=exclude_pk)
    held: dict[str, int] = {}
    for items in drafts.values_list('items', flat=True):
        for pid, qty in _line_quantities(items).items():
            held[pid] = held.get(pid, 0) + qty
    return held


def _line_quantities(items: list[dict]) -> dict[str, int]:
    """Units per product id in one draft.  A product can sit on two lines, once
    paid and once free."""
    out: dict[str, int] = {}
    for it in items:
        pid = str(it.get('product_id') or '')
        if pid:
            out[pid] = out.get(pid, 0) + int(it.get('qty') or 0)
    return out


def is_sold_out(product, held: int = 0) -> bool:
    """A product with none left to sell."""
    return int(product.stock or 0) - held <= 0


def counter_floor(product) -> int:
    """Units of this product self-order must leave for the counter."""
    return int(product.counter_stock or 0)


def is_counter_only(product, held: int = 0) -> bool:
    """Still on the shelf, but down to what is kept for the counter."""
    return 0 < int(product.stock or 0) - held <= counter_floor(product)


def menu_for(branch) -> list[dict]:
    """The public menu for one branch — every active product it has left.

    Hand-rolled rather than reusing ProductSerializer so we control exactly what
    reaches a customer's phone: sold-out products are left out, ``counter_only``
    blocks the ones held back for the counter, and ``stock`` caps the + button
    (the page never prints the number), but ``cost`` — the margin — is
    deliberately never included.
    """
    products = (
        Product.objects
        .filter(branch=branch, active=True)
        .select_related('category')
        # The till's order — the branch's one list, dragged in the backoffice
        # catalogue's "Till order" view.  The page's "All" shows it as is; a
        # category pill shows that category's part of it.
        .order_by('sort_order', 'name')
    )
    held = held_quantities(branch)
    out = []
    for p in products:
        on_hold = held.get(str(p.id), 0)
        if is_sold_out(p, on_hold):
            continue
        shelf = int(p.stock or 0) - on_hold
        stock = shelf - counter_floor(p)
        out.append({
            'id': str(p.id),
            'name': p.name,
            'name_th': p.name_th or '',
            'price': float(p.price),
            'category_id': str(p.category_id) if p.category_id else '',
            'category_name': p.category.name if p.category else 'Other',
            # Orders the pills like the till's category column.
            'category_order': p.category.order if p.category else 1_000_000,
            'image_url': menu_image_ref(branch, p),
            # Neither number is shown.  ``shelf`` caps the + button; past
            # ``stock`` the cart sends the customer to the counter instead.
            'stock': stock,
            'shelf': shelf,
            'counter_only': is_counter_only(p, on_hold),
        })
    return out


def discount_presets(branch) -> list[dict]:
    """The promotions a customer can pick on the menu: the till's list, cut
    down to those ticked "Offer on self-order" in the backoffice.

    Version "2" of the till's feed, which leaves out a free item the cashier
    picks from a category (the website has no picker for it).  "Other", the
    hand-typed discount, is not a preset and is never in it.  At a dry-ice
    branch it also carries the "Apply automatically" free items ticked for
    self-order: never offered, ``price_cart`` adds them by itself.
    """
    if not branch.discount_types_enabled:
        return []
    return discounts.preset_feed(branch, '2', self_order=True)


def _round_baht(n: float) -> Decimal:
    return Decimal(str(int(discount_rules.js_round(n))))


def price_cart(branch, raw_items: list[dict], presets: list[dict] | None = None,
               ) -> tuple[list[dict], Decimal]:
    """Re-price a customer's cart from the DB.

    Takes only ``product_id``, ``qty``, the picked ``discount_type_id`` and
    the ``suggested`` attribution from the client — everything else (name, price, category) is read from the
    Product row.  A tampered ``price: 0`` in the request body is therefore not
    just rejected, it is never looked at.

    A picked discount is kept only if the till's dropdown would have offered it
    for that line, and its amount is computed here (``discount_rules``), never
    read from the request.  Free items come back as ``is_free`` lines; an
    "Apply automatically" one (dry ice) is added with no pick, cannot be
    declined, and is marked ``auto``.
    """
    if not raw_items:
        raise SelfOrderError('Your cart is empty.')
    if len(raw_items) > MAX_LINES_PER_ORDER:
        raise SelfOrderError(f'Too many items (max {MAX_LINES_PER_ORDER}).')

    # Collapse duplicate lines for the same product before we look anything up.
    qty_by_pid: dict[str, int] = {}
    pick_by_pid: dict[str, str] = {}
    suggested_pids: set[str] = set()   # added from "frequently bought together"
    for it in raw_items:
        pid = str(it.get('product_id') or '').strip()
        if not pid:
            continue
        try:
            qty = int(it.get('qty', 1))
        except (TypeError, ValueError):
            raise SelfOrderError('Invalid quantity.')
        if qty <= 0:
            continue
        if qty > MAX_QTY_PER_LINE:
            raise SelfOrderError(f'Quantity too high (max {MAX_QTY_PER_LINE} per item).')
        qty_by_pid[pid] = qty_by_pid.get(pid, 0) + qty
        if it.get('discount_type_id'):
            pick_by_pid[pid] = str(it['discount_type_id'])
        if it.get('suggested'):
            suggested_pids.add(pid)

    if not qty_by_pid:
        raise SelfOrderError('Your cart is empty.')

    products = {
        str(p.id): p
        for p in Product.objects
        .filter(id__in=list(qty_by_pid), branch=branch, active=True)
        .select_related('category')
    }
    missing = set(qty_by_pid) - set(products)
    if missing:
        # A product was deactivated or deleted while they were browsing.
        raise SelfOrderError('An item in your cart is no longer available. Please review it.')

    lines = [
        {'product_id': pid, 'name': products[pid].name,
         'price': float(products[pid].price), 'qty': qty}
        for pid, qty in qty_by_pid.items()
    ]
    if presets is None:
        presets = discount_presets(branch)
    if presets:
        # One pick at a time, each checked against the cart as the previous
        # picks left it — the order a cashier would have applied them in.
        for pid in qty_by_pid:
            pick = pick_by_pid.get(pid)
            if not pick or not any(p['id'] == pick for p in
                                   discount_rules.offered(lines, presets, pid)):
                continue
            lines = discount_rules.reconcile([
                {**l, 'discount': None, 'discount_type_id': pick}
                if l['product_id'] == pid else l
                for l in lines
            ], presets)
        lines = discount_rules.reconcile(lines, presets)

    items: list[dict] = []
    for l in lines:
        if l.get('is_free'):
            items.append({
                'product_id': l['real_product_id'],
                'name': l['name'],
                'price': l['price'],
                'qty': l['qty'],
                'discount': l['discount'],
                'discount_type_id': l['discount_type_id'],
                'discount_label': l['discount_label'],
                'discount_logic': l.get('discount_logic') or '',
                'is_free': True,
                'free_of': l['free_of'],
                **({'auto': True} if l.get('auto') else {}),
            })
            continue
        p = products[l['product_id']]
        items.append({
            'product_id': l['product_id'],
            'name': p.name,
            'price': float(p.price),
            'qty': l['qty'],
            'discount': l.get('discount') or 0,
            'discount_type_id': l.get('discount_type_id') or '',
            'discount_label': l.get('discount_label') or '',
            'discount_logic': l.get('discount_logic') or '',
            'category_id': str(p.category_id) if p.category_id else None,
            'category_name': p.category.name if p.category else 'Other',
            'suggested': l['product_id'] in suggested_pids,
        })

    subtotal, discount = bill_figures(items)
    if discount > 0:
        # As at the till: only a discounted bill rounds to the whole baht.
        goods_total = _round_baht(max(0.0, float(subtotal) - float(discount)))
    else:
        goods_total = sum(
            (Decimal(str(products[it['product_id']].price)) * it['qty']
             for it in items if not it.get('is_free')),
            Decimal('0'),
        )
    return items, goods_total


def bill_figures(items: list[dict]) -> tuple[Decimal, Decimal]:
    """(subtotal, discount) of a priced cart, as the till sends them: the gross
    of the billed lines, and their discounts.  Free items are on neither."""
    subtotal = 0.0
    discount = 0.0
    for it in items:
        if it.get('is_free'):
            continue
        gross = it['price'] * it['qty']
        subtotal += gross
        discount += min(float(it.get('discount') or 0), gross)
    return Decimal(str(discount_rules.round2(subtotal))), Decimal(str(discount_rules.round2(discount)))


def preview(branch, raw_items: list[dict]) -> dict:
    """The cart as the menu page shows it: each line's price, the discount it
    carries, the discounts it could pick, and the bill.  Same rules as
    ``price_cart`` — the page never computes money itself."""
    presets = discount_presets(branch)
    items, goods_total = price_cart(branch, raw_items, presets)
    # Offered against the cart as priced, as the till's dropdown is.
    rule_lines = [
        {'product_id': it['product_id'], 'name': it['name'], 'price': it['price'],
         'qty': it['qty'], 'discount': it['discount'] or None,
         'discount_type_id': it['discount_type_id'] or None}
        for it in items if not it.get('is_free')
    ]
    subtotal, discount = bill_figures(items)

    def option(p):
        if discount_rules.is_free(p):
            fp = p['free_product']
            value = f"Free {fp['name']} ×{p.get('free_qty') or 1} each"
        else:
            v = (f"{discount_rules._num(p['value'])}%" if p['kind'] == 'percent'
                 else discount_rules._baht(p['value']))
            value = f"{v} off the set" if discount_rules.is_combo(p) else f"{v} off"
        return {'id': p['id'], 'name': p['name'], 'value': value,
                'detail': discount_rules.preset_details(p)}

    free_stock = free_item_stock(branch, items)
    lines = []
    for it in items:
        if it.get('is_free'):
            continue
        lines.append({
            'product_id': it['product_id'],
            'qty': it['qty'],
            'gross': discount_rules.round2(it['price'] * it['qty']),
            'discount': it['discount'],
            'discount_type_id': it['discount_type_id'],
            'discount_label': it['discount_label'],
            'free': [{'name': f['name'], 'qty': f['qty'],
                      'stock': ('ok' if f.get('auto')
                                else free_stock.get(f['product_id'], 'ok'))}
                     for f in items
                     if f.get('is_free') and f['free_of'] == it['product_id']],
            'options': [option(p) for p in
                        discount_rules.offered(rule_lines, presets, it['product_id'])],
        })
    net = max(Decimal('0'), subtotal - discount)
    return {
        'lines': lines,
        'subtotal': float(subtotal),
        'discount': float(discount),
        'rounding': float(goods_total - net),
        'total': float(goods_total),
    }


def free_item_stock(branch, items: list[dict], exclude_pk=None) -> dict[str, str]:
    """Whether each free item in a priced cart can be given online.

    ``'ok'``; ``'counter'`` when the shelf is down to the units kept for the
    counter (the customer can still get it there); ``'sold_out'`` when there is
    none at all.  The same product on a paid line of the cart counts too, as it
    does when the payment holds the stock.  An automatic free item (dry ice)
    is left out: the customer can't decline it, so it never holds up the
    order — it is handed over from what the shop has, as at the till.
    """
    free_pids = {it['product_id'] for it in items
                 if it.get('is_free') and not it.get('auto')}
    if not free_pids:
        return {}
    wanted = _line_quantities(items)
    held = held_quantities(branch, exclude_pk=exclude_pk)
    out: dict[str, str] = {}
    for p in Product.objects.filter(pk__in=free_pids, branch=branch):
        out[str(p.id)] = _free_status(p, wanted[str(p.id)], held.get(str(p.id), 0))
    return out


def _free_status(product, wanted: int, held: int) -> str:
    on_shelf = int(product.stock or 0) - held
    if on_shelf <= 0:
        return 'sold_out'
    if wanted > on_shelf - counter_floor(product):
        return 'counter'
    return 'ok'


def create_draft(branch, raw_items: list[dict]) -> SelfOrder:
    """Price the cart and persist it as a pending draft."""
    items, goods_total = price_cart(branch, raw_items)

    # Only the goods side can be fixed now — the fee (and therefore the grand
    # total) depends on a payment method the customer hasn't picked yet.  VAT
    # is shop-wide, so the branch config vs shop makes no difference here, but
    # use the branch config for consistency with quote()/start_payment().
    cfg = gateways.resolve_payment_config(branch)
    charges = compute_order_charges(goods_total, is_card=False, settings=cfg)

    return SelfOrder.objects.create(
        token=SelfOrder.new_token(),
        branch=branch,
        items=items,
        goods_total=goods_total,
        vat_amount=charges['vat_amount'],
        total=charges['total'],
    )


def quote(draft: SelfOrder, method: str) -> dict:
    """What this draft costs by each method, without committing to one.

    PromptPay is the goods total. Card adds the processing fee + VAT on the fee.
    """
    cfg = gateways.resolve_payment_config(draft.branch)
    is_card = method == 'card'
    return compute_order_charges(
        draft.goods_total,
        is_card=is_card,
        settings=cfg,
        fee_percent=cfg.beam_card_fee_percent if is_card else None,
    )


def payment_closed(draft: SelfOrder) -> bool:
    """This draft's payment timed out or was cancelled, so it stays shut."""
    return (draft.hold_expires_at is not None
            and draft.hold_expires_at <= djtz.now())


def payment_seconds_left(draft: SelfOrder) -> int | None:
    """Seconds the customer has left to pay, for the countdown on the page.

    Counted on the server so a phone with a wrong clock still shows the truth.
    ``None`` when no payment has started.
    """
    if draft.hold_expires_at is None:
        return None
    deadline = draft.hold_expires_at - timedelta(minutes=HOLD_GRACE_MINUTES)
    return max(0, int((deadline - djtz.now()).total_seconds()))


def cancel_payment(draft: SelfOrder) -> None:
    """End the payment now and give the stock back.

    The status stays ``pending`` on purpose: ``promote`` and the sweeper only
    look at pending drafts, and a QR already saved to a banking app can still be
    paid.  They must see that money to record it as ``late_paid``.
    """
    if not (draft.beam_charge_id or draft.beam_link_id):
        return
    now = djtz.now()
    SelfOrder.objects.filter(pk=draft.pk, status='pending').update(hold_expires_at=now)
    draft.hold_expires_at = now
    if draft.beam_link_id:
        try:
            gateways.beam_disable_link(draft.beam_link_id, branch=draft.branch)
        except Exception:
            # The stock is released either way, and the link expires by itself.
            logger.warning('could not disable link for draft %s', draft.token[:8],
                           exc_info=True)


def start_payment(draft: SelfOrder, method: str, redirect_url: str,
                  device_type: str = 'WEB') -> dict:
    """Create (or return) the gateway object for this draft.

    **Idempotent on the draft.**  The first call wins the method and creates the
    charge/link; later calls hand back what already exists.  If it weren't, a
    customer could open a PromptPay QR for the goods total and a card link for
    goods+fee, leave both live, pay one, and we would have two payable objects
    and no way to know which reflects reality.
    """
    if method not in ('qr', 'card') and method not in gateways.BEAM_APP_METHODS:
        raise SelfOrderError('Unknown payment method.')

    if payment_closed(draft):
        raise SelfOrderError(
            'การชำระเงินนี้สิ้นสุดแล้ว กรุณากลับไปที่เมนูแล้วสั่งใหม่ / '
            'This payment has ended. Please go back to the menu and order again.'
        )

    # Already started → replay the cached artefact, ignoring the requested
    # method.  Beam only returns the QR image / checkout URL when the charge is
    # created, so a replay has to come from our cache; re-calling the gateway
    # would mint a *second* payable object for the same cart.
    if draft.beam_charge_id:
        return {
            # An e-wallet / banking app is a charge too, told apart by its URL.
            'method': 'app' if draft.payment_uri_cache else 'qr',
            'qr_image': draft.qr_image_cache,
            'payment_uri': draft.payment_uri_cache,
            'total': float(draft.total),
        }
    if draft.beam_link_id:
        return {
            'method': 'card',
            'qr_image': '',
            'payment_uri': draft.payment_uri_cache,
            'total': float(draft.total),
        }

    _hold_stock(draft)
    try:
        return _create_gateway_object(draft, method, redirect_url, device_type)
    except Exception:
        # Nothing payable exists, so nothing should stay reserved.
        SelfOrder.objects.filter(pk=draft.pk).update(hold_expires_at=None)
        draft.hold_expires_at = None
        raise


def _hold_stock(draft: SelfOrder) -> None:
    """Reserve the draft's items, or refuse with what ran out.

    Locks the draft and then the branch, the same order as ``promote`` into
    ``create_order_from_items``; the reverse could deadlock against it.  Every
    self-order sale moves stock under that branch lock, so stock is read after
    taking it.  The lock is released before the gateway is called.
    """
    if draft.created_at < djtz.now() - timedelta(minutes=DRAFT_PAYABLE_MINUTES):
        raise SelfOrderError(
            'รายการนี้หมดเวลาแล้ว กรุณากลับไปที่เมนูแล้วสั่งใหม่ / '
            'This order has timed out. Please go back to the menu and order again.'
        )

    # An automatic free item (dry ice) is not checked: the customer can't
    # decline it, so it must never stop the order.  It still holds its units
    # (``held_quantities``) and leaves stock when the order is paid.
    checked = [it for it in draft.items if not it.get('auto')]
    wanted = _line_quantities(checked)
    free_pids = {str(it.get('product_id')) for it in checked if it.get('is_free')}
    with transaction.atomic():
        locked = SelfOrder.objects.select_for_update().get(pk=draft.pk)
        if locked.status != 'pending':
            raise SelfOrderError('This order is no longer awaiting payment.')
        Branch.objects.select_for_update().filter(pk=draft.branch_id).first()

        held = held_quantities(draft.branch, exclude_pk=draft.pk)
        tracked = Product.objects.filter(
            pk__in=wanted, branch=draft.branch,
        )
        for p in tracked:
            on_shelf = int(p.stock or 0) - held.get(str(p.id), 0)
            floor = counter_floor(p)
            left = on_shelf - floor
            if wanted[str(p.id)] > left:
                if str(p.id) in free_pids:
                    raise SelfOrderError(_free_short_message(
                        p.name, _free_status(p, wanted[str(p.id)], held.get(str(p.id), 0))))
                raise SelfOrderError(_short_message(
                    p.name, max(left, 0), floor > 0 and on_shelf > 0))

        locked.hold_expires_at = djtz.now() + timedelta(
            minutes=HOLD_MINUTES + HOLD_GRACE_MINUTES,
        )
        locked.save(update_fields=['hold_expires_at'])
    draft.hold_expires_at = locked.hold_expires_at


def _free_short_message(name: str, status: str) -> str:
    """A free item that can't be given online: sold out, or counter-only."""
    if status == 'sold_out':
        return (f'ขออภัย ของแถม {name} หมดแล้ว '
                f'กรุณากลับไปเลือกโปรโมชันอื่น หรือ "ไม่มีส่วนลด" / '
                f'Sorry, the free {name} is out of stock. '
                f'Please go back and pick another promotion, or No discount.')
    return (f'ขออภัย ของแถม {name} รับออนไลน์ไม่ได้ในขณะนี้ '
            f'กรุณาสั่งที่เคาน์เตอร์ หรือกลับไปเลือก "ไม่มีส่วนลด" / '
            f"Sorry, the free {name} can't be claimed online right now. "
            f'Please order at the counter, or go back and pick No discount.')


def _short_message(name: str, left: int, at_counter: bool = False) -> str:
    if at_counter:
        return (f'ขออภัย {name} จำนวนนี้สั่งออนไลน์ไม่ได้ '
                f'กรุณากลับไปแก้ไขรายการ หรือซื้อที่เคาน์เตอร์ / '
                f"Sorry, this many {name} can't be ordered online. "
                f'Please go back and change your order, or buy at the counter.')
    if left:
        return (f'ขออภัย {name} เหลือเพียง {left} ชิ้น กรุณากลับไปแก้ไขรายการ / '
                f'Sorry, only {left} {name} left. Please go back and change your order.')
    return (f'ขออภัย {name} หมดแล้ว กรุณากลับไปแก้ไขรายการ / '
            f'Sorry, {name} has just sold out. Please go back and change your order.')


def _create_gateway_object(draft: SelfOrder, method: str, redirect_url: str,
                           device_type: str) -> dict:
    """Mint the one charge or link this draft will ever have."""
    reference_id = f'SELF-{draft.token[:12]}'
    description = f'{draft.branch.name} self-order'
    expires_at = draft.hold_expires_at - timedelta(minutes=HOLD_GRACE_MINUTES)

    if method == 'qr':
        res = gateways.beam_create_promptpay_charge(
            amount=draft.goods_total,
            reference_id=reference_id,
            description=description,
            branch=draft.branch,
            expires_at=expires_at,
        )
        charges = quote(draft, 'qr')
        with transaction.atomic():
            draft.payment_method = BEAM_QR_METHOD
            draft.beam_charge_id = res['charge_id']
            draft.qr_image_cache = res['qr_image'] or ''
            draft.processing_fee = charges['processing_fee']
            draft.processing_fee_vat = charges['processing_fee_vat']
            draft.vat_amount = charges['vat_amount']
            draft.total = charges['total']
            draft.save(update_fields=[
                'payment_method', 'beam_charge_id', 'qr_image_cache',
                'processing_fee', 'processing_fee_vat', 'vat_amount', 'total',
            ])
        return {
            'method': 'qr',
            'qr_image': draft.qr_image_cache,
            'payment_uri': '',
            'total': float(draft.total),
        }

    if method in gateways.BEAM_APP_METHODS:
        # Opens the wallet or bank app, which sends the customer back to
        # redirect_url.  No fee, so the quote is PromptPay's.
        res = gateways.beam_create_app_charge(
            amount=draft.goods_total,
            reference_id=reference_id,
            method_type=method,
            return_url=redirect_url,
            device_type=device_type,
            description=description,
            branch=draft.branch,
        )
        charges = quote(draft, 'qr')
        with transaction.atomic():
            draft.payment_method = gateways.BEAM_APP_METHODS[method][1]
            draft.beam_charge_id = res['charge_id']
            draft.payment_uri_cache = res['payment_uri'] or ''
            draft.qr_image_cache = res['qr_image'] or ''
            draft.processing_fee = charges['processing_fee']
            draft.processing_fee_vat = charges['processing_fee_vat']
            draft.vat_amount = charges['vat_amount']
            draft.total = charges['total']
            draft.save(update_fields=[
                'payment_method', 'beam_charge_id', 'payment_uri_cache', 'qr_image_cache',
                'processing_fee', 'processing_fee_vat', 'vat_amount', 'total',
            ])
        return {
            'method': 'app',
            'qr_image': draft.qr_image_cache,
            'payment_uri': draft.payment_uri_cache,
            'total': float(draft.total),
        }

    # Card — hosted checkout.  redirect_url must be the customer's own status
    # page; the default in gateways points at the POS host, which is right for a
    # cashier and wrong here.
    res = gateways.beam_create_card_link(
        goods_total=draft.goods_total,
        reference_id=reference_id,
        description=description,
        redirect_url=redirect_url,
        branch=draft.branch,
        expires_at=expires_at,
    )
    with transaction.atomic():
        draft.payment_method = BEAM_CARD_METHOD
        draft.beam_link_id = res['link_id']
        draft.payment_uri_cache = res['payment_uri']
        draft.vat_amount = res['vat_amount']
        draft.processing_fee = res['processing_fee']
        draft.processing_fee_vat = res['processing_fee_vat']
        draft.total = res['amount_total']
        draft.save(update_fields=[
            'payment_method', 'beam_link_id', 'payment_uri_cache', 'vat_amount',
            'processing_fee', 'processing_fee_vat', 'total',
        ])
    return {
        'method': 'card',
        'qr_image': '',
        'payment_uri': res['payment_uri'],
        'total': float(draft.total),
    }


def gateway_status(draft: SelfOrder) -> str:
    """Ask the gateway what happened.  Returns pending | successful | failed.

    Never trusts the caller — this is the only thing that can move a draft to
    'paid', and it always costs an outbound HTTP call.
    """
    if draft.beam_charge_id:
        res = gateways.beam_get_charge(draft.beam_charge_id, branch=draft.branch)
        raw = (res['status'] or '').upper()
        if raw in gateways.BEAM_CHARGE_SUCCESS:
            return 'successful'
        if raw in gateways.BEAM_CHARGE_FAILED:
            return 'failed'
        return 'pending'
    if draft.beam_link_id:
        return gateways.beam_get_link(draft.beam_link_id, branch=draft.branch)['status']
    return 'pending'


def _paid_too_late(draft: SelfOrder) -> bool:
    """Did the money land after the hold ended?  Beam's time decides, not ours:
    a sweep can run after the hold on a payment made inside it.  Card links are
    not checked, because Beam itself stops them being paid."""
    if not draft.beam_charge_id or not payment_closed(draft):
        return False
    raw = gateways.beam_get_charge(draft.beam_charge_id, branch=draft.branch)['raw']
    paid_at = parse_datetime(raw.get('transactionTime') or '')
    return paid_at is None or paid_at > draft.hold_expires_at


def _note_late_payment(draft: SelfOrder) -> None:
    """Log a payment that landed after its hold.  Staff find it under "Refund
    due" on the till's Orders screen and on Backoffice › Transactions, so there
    is no chat alert any more."""
    logger.warning('self-order paid after its hold ended, refund due: SELF-%s %s',
                   draft.token[:12], draft.beam_charge_id)


def _record_sale(locked: SelfOrder) -> Order:
    """The Order for a paid draft.  The caller holds the draft's row lock and
    moves it to ``paid`` in the same transaction."""
    subtotal, discount = bill_figures(locked.items)
    order = create_order_from_items(
        branch=locked.branch,
        items=[it for it in locked.items if not it.get('is_free')],
        free_items=[it for it in locked.items if it.get('is_free')],
        payment_method=locked.payment_method,
        # Attribute the sale to the round it was PLACED in, not the one open
        # when the payment confirmation lands — those differ when a customer
        # pays just before the cashier closes the round and the sweeper
        # confirms just after.  Falls back to the time window in
        # ``shift_orders`` if the draft predated any shift.
        shift=_placed_in_shift(locked),
        # Frozen — the customer was quoted this and the gateway already
        # captured it. Recomputing could disagree if an admin edited the fee
        # or VAT rate while the customer was paying.
        charges={
            'vat_amount': locked.vat_amount,
            'processing_fee': locked.processing_fee,
            'processing_fee_vat': locked.processing_fee_vat,
            'total': locked.total,
        },
        goods_total=locked.goods_total,
        subtotal=subtotal,
        discount_type='item' if discount > 0 else 'none',
        discount_amount=discount,
        paid_amount=locked.total,
        status='completed',     # paid is done; the kanban is switched off
        source='self_order',
        # No session here, so no cashier name. The void/reprint copy reads
        # this back from the DB, so it must not be empty.
        staff='Self Order',
        gateway_ids={
            'beam_charge_id': locked.beam_charge_id,
            'beam_link_id': locked.beam_link_id,
        },
        trust_item_prices=False,   # re-price from the DB even now
    )
    return order


def promote(draft: SelfOrder) -> Order | None:
    """Turn a paid draft into a real sale.  Idempotent.

    Called from three places that can race each other: the customer's status
    page, the POS print poller, and the sweeper.  Exactly one Order may result.

    The gateway call happens *outside* the lock on purpose — holding a row lock
    across a 10-15s httpx call would pin a gunicorn worker per concurrent poller.
    """
    if draft.status == 'paid':
        return draft.order
    if draft.status in ('failed', 'expired', 'late_paid'):
        return None

    status = gateway_status(draft)          # network — no lock held

    if status == 'failed':
        SelfOrder.objects.filter(pk=draft.pk, status='pending').update(status='failed')
        return None
    if status != 'successful':
        return None
    if _paid_too_late(draft):
        marked = SelfOrder.objects.filter(
            pk=draft.pk, status='pending').update(status='late_paid')
        if marked:      # exactly one poller wins, so it is logged once
            _note_late_payment(draft)
        return None

    with transaction.atomic():
        # Re-read under the lock. Another poller may have promoted this draft
        # while we were talking to the gateway.
        locked = SelfOrder.objects.select_for_update().get(pk=draft.pk)
        if locked.status == 'paid':
            return locked.order
        if locked.status != 'pending':
            return None

        order = _record_sale(locked)

        locked.status = 'paid'
        locked.paid_at = djtz.now()
        locked.order = order
        locked.save(update_fields=['status', 'paid_at', 'order'])

    logger.info(
        'self-order promoted token=%s order=%s total=%s',
        draft.token[:8], order.order_number, order.total,
    )
    return order


# ── Late payments ("Refund due") ─────────────────────────────────────────────
class LatePaymentError(SelfOrderError):
    """This late payment was already settled, or is not one."""


class LatePaymentNotFound(LatePaymentError):
    """No such late payment (at this branch)."""


class RefundFailed(LatePaymentError):
    """Beam would not refund it (often: the charge was already paid out and
    the Beam balance is short).  Nothing was recorded; staff can refund by hand
    and then mark it refunded with ``by_hand``."""


def refund_due(branch=None):
    """Late payments nobody has settled yet, newest first."""
    qs = SelfOrder.objects.filter(status='late_paid').select_related('branch')
    if branch is not None:
        qs = qs.filter(branch=branch)
    return qs.order_by('-created_at')


def late_payment_row(d: SelfOrder) -> dict:
    """One late payment as the till and backoffice show it."""
    return {
        'id': str(d.id),
        'reference': f'SELF-{d.token[:12]}',
        'branch_name': d.branch.name,
        'total': float(d.total),
        'payment_method': d.payment_method,
        'beam_charge_id': d.beam_charge_id,
        'created_at': d.created_at.isoformat(),
        # When the customer's time ran out; the money landed after this.
        'ended_at': d.hold_expires_at.isoformat() if d.hold_expires_at else None,
        'items': [
            {'name': it.get('name') or '', 'qty': int(it.get('qty') or 0),
             'is_free': bool(it.get('is_free'))}
            for it in (d.items or [])
        ],
        'status': d.status,
        'resolution': d.resolution,
        'resolved_by': d.resolved_by,
        'resolved_at': d.resolved_at.isoformat() if d.resolved_at else None,
        'beam_refund_id': d.beam_refund_id,
        'order_number': d.order.order_number if d.order_id else None,
    }


def _settle(draft_id, by: str, resolution: str, branch=None) -> SelfOrder:
    """Lock a late payment and stamp who settled it.  Saved through the model
    (not ``update``) so the audit log records the change."""
    qs = SelfOrder.objects.select_for_update()
    if branch is not None:
        qs = qs.filter(branch=branch)
    locked = qs.filter(pk=draft_id).first()
    if locked is None:
        raise LatePaymentNotFound('Not found.')
    if locked.status != 'late_paid':
        raise LatePaymentError('This payment has already been settled.')
    locked.resolution = resolution
    locked.resolved_by = (by or '')[:120]
    locked.resolved_at = djtz.now()
    return locked


def mark_refunded(draft_id, by: str, branch=None, by_hand: bool = False) -> SelfOrder:
    """Give a late payment back.

    Refunds the full Beam charge, then records it.  The row stays locked
    across the Beam call, so two taps cannot refund twice.  If Beam refuses,
    nothing is recorded and ``RefundFailed`` carries Beam's reason.

    ``by_hand`` records a refund staff made some other way (Beam dashboard,
    cash) without calling Beam.
    """
    with transaction.atomic():
        locked = _settle(draft_id, by, 'refunded', branch)
        fields = ['status', 'resolution', 'resolved_by', 'resolved_at']
        if not by_hand:
            try:
                locked.beam_refund_id = gateways.beam_refund_order(
                    locked,
                    reason=f'Self-order SELF-{locked.token[:12]} paid late, refunded by {by}',
                )
            except gateways.GatewayConfigError as e:
                raise RefundFailed(str(e)) from e
            except gateways.GatewayError as e:
                raise RefundFailed(e.detail) from e
            fields.append('beam_refund_id')
        locked.status = 'refunded'
        locked.save(update_fields=fields)
    logger.info('late self-order refunded token=%s by=%s beam_refund=%s',
                locked.token[:8], by, locked.beam_refund_id or 'by hand')
    return locked


def make_order(draft_id, by: str, branch=None) -> Order:
    """Turn a late payment into the sale after all, as if it had been on time.

    Not stock-checked, like any till sale: the staff member is standing at the
    shelf.  The slip prints on the till like every other self-order, because
    the draft becomes ``paid`` with nothing printed yet.
    """
    with transaction.atomic():
        locked = _settle(draft_id, by, 'ordered', branch)
        order = _record_sale(locked)
        locked.status = 'paid'
        locked.paid_at = djtz.now()
        locked.order = order
        locked.save(update_fields=[
            'status', 'paid_at', 'order', 'resolution', 'resolved_by', 'resolved_at',
        ])
    logger.info('late self-order made into order token=%s order=%s by=%s',
                locked.token[:8], order.order_number, by)
    return order


def expire_stale() -> int:
    """Mark drafts nobody ever paid as expired.  Returns how many."""
    cutoff = djtz.now() - timedelta(minutes=DRAFT_TTL_MINUTES)
    return (
        SelfOrder.objects
        .filter(status='pending', created_at__lt=cutoff)
        .update(status='expired')
    )
