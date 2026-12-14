"""Self-ordering: money, promotion races, print claims, orphan recovery.

The race tests use TransactionTestCase + real threads on purpose. TestCase wraps
each test in a transaction that never commits, which hides exactly the
concurrency bugs these are here to catch.
"""
from __future__ import annotations

import threading
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase
from datetime import timedelta as timezone_timedelta

from django.utils import timezone as djtz

# The race tests rely on real SELECT ... FOR UPDATE row locking, which SQLite
# does not implement (it silently ignores it).  Skip them on non-Postgres
# backends so a SQLite run reports them as skipped rather than passing without
# actually exercising the lock — run them against Postgres to verify Phase 0.
REQUIRES_ROW_LOCKS = skipUnless(
    connection.vendor == 'postgresql',
    'concurrency tests require PostgreSQL row locking (SELECT ... FOR UPDATE)',
)

from bravepos import gateways, selforder
from bravepos.gateways import compute_order_charges
from bravepos.models import (
    Branch, Category, DiscountType, Order, Product, SelfOrder, Settings, StockDocument,
    StockMovement, SuggestionRule,
)
from bravepos.orders import create_order_from_items

from .factories import (
    StubGateway, make_branch, make_product, make_shop, open_shift,
)


def run_concurrently(fns):
    """Run each callable in its own thread, closing its DB connection after.

    Django gives every thread its own connection; leaking them wedges the test
    database teardown.
    """
    errors = []

    def wrap(fn):
        def inner():
            try:
                fn()
            except Exception as e:          # noqa: BLE001 — surfaced below
                errors.append(e)
            finally:
                connections.close_all()
        return inner

    threads = [threading.Thread(target=wrap(f)) for f in fns]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return errors


# ─── Money ───────────────────────────────────────────────────────────────────
class ChargeMathTests(TestCase):
    def setUp(self):
        self.s = make_shop()

    def test_promptpay_adds_nothing(self):
        """PromptPay carries no processing fee — the customer pays the menu price."""
        c = compute_order_charges(Decimal('107.00'), is_card=False, settings=self.s)
        self.assertEqual(c['total'], Decimal('107.00'))
        self.assertEqual(c['processing_fee'], Decimal('0.00'))
        # VAT is *inclusive*: 7/107 of the goods total, extracted not added.
        self.assertEqual(c['vat_amount'], Decimal('7.00'))

    def test_card_adds_fee_and_vat_on_the_fee(self):
        c = compute_order_charges(
            Decimal('100.00'), is_card=True, settings=self.s,
            fee_percent=self.s.beam_card_fee_percent,
        )
        self.assertEqual(c['processing_fee'], Decimal('3.65'))       # 3.65%
        self.assertEqual(c['processing_fee_vat'], Decimal('0.26'))   # 7% of the fee
        self.assertEqual(c['total'], Decimal('103.91'))

    def test_frozen_charges_survive_a_settings_edit_mid_payment(self):
        """The gateway has already captured a specific number of satang.

        If an admin edits the fee while a customer is on the checkout page,
        promoting must still record what was actually charged — not a fresh
        recomputation that disagrees with the money taken.
        """
        branch = make_branch()
        open_shift(branch)
        p = make_product(branch, price='100.00')

        with StubGateway() as gw:
            draft = selforder.create_draft(branch, [{'product_id': str(p.id), 'qty': 1}])
            selforder.start_payment(draft, 'card', redirect_url='https://x/')
            draft.refresh_from_db()
            quoted_total = draft.total
            self.assertEqual(quoted_total, Decimal('103.91'))

            # Admin changes the fee AFTER the customer was quoted and charged.
            Settings.objects.filter(id='shop').update(beam_card_fee_percent=Decimal('10.00'))

            gw.paid = True
            order = selforder.promote(draft)

        self.assertEqual(order.total, quoted_total, 'promotion must not re-price')
        self.assertEqual(order.processing_fee, Decimal('3.65'))


# ─── Public endpoint hardening ───────────────────────────────────────────────
class PublicEndpointTests(TestCase):
    def setUp(self):
        make_shop()
        self.branch = make_branch()
        open_shift(self.branch)
        self.p = make_product(self.branch, price='100.00')
        self.c = Client()

    def test_client_supplied_price_is_ignored(self):
        """A tampered price must not be read at all — the DB is the only source."""
        res = self.c.post(
            f'/order/{self.branch.id}/start/',
            data={'items': [{'product_id': str(self.p.id), 'qty': 2, 'price': 0}]},
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 200)
        draft = SelfOrder.objects.get(token=res.json()['token'])
        self.assertEqual(draft.goods_total, Decimal('200.00'))
        self.assertEqual(Decimal(str(draft.items[0]['price'])), Decimal('100.00'))

    def test_menu_never_leaks_cost(self):
        """Stock only caps the + button and is never printed.  Cost — the margin
        — must never reach a customer's phone."""
        menu = selforder.menu_for(self.branch)
        self.assertTrue(menu)
        for item in menu:
            self.assertNotIn('cost', item)
            self.assertNotIn('low_stock', item)
            self.assertIn('counter_only', item)

    def test_menu_page_does_not_print_stock(self):
        res = self.c.get(f'/order/{self.branch.id}/')
        self.assertEqual(res.status_code, 200)
        self.assertNotContains(res, 'เหลือ')

    def test_closed_branch_refuses_orders(self):
        """No open shift means nobody is at the till to see the order or the slip."""
        self.branch.shifts.update(status='closed', closed_at=djtz.now())
        res = self.c.post(
            f'/order/{self.branch.id}/start/',
            data={'items': [{'product_id': str(self.p.id), 'qty': 1}]},
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 409)
        self.assertEqual(SelfOrder.objects.count(), 0)

    def test_qty_and_line_caps(self):
        res = self.c.post(
            f'/order/{self.branch.id}/start/',
            data={'items': [{'product_id': str(self.p.id), 'qty': 9999}]},
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 400)

    def test_disabled_branch_is_closed_even_with_open_shift(self):
        """The feature flag — not the URL — is what keeps a branch closed.
        A branch with self_order_enabled=False must refuse orders even though it
        has an open shift and a valid (public) UUID."""
        self.branch.self_order_enabled = False
        self.branch.save()
        # Menu page still resolves (200) but must not accept an order.
        res = self.c.post(
            f'/order/{self.branch.id}/start/',
            data={'items': [{'product_id': str(self.p.id), 'qty': 1}]},
            content_type='application/json',
        )
        self.assertEqual(res.status_code, 409)
        self.assertEqual(SelfOrder.objects.count(), 0)

    def test_qr_png_downloads_the_branch_menu_link(self):
        res = self.c.get(f'/order/{self.branch.id}/qr.png')
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res['Content-Type'], 'image/png')
        self.assertTrue(res.content.startswith(b'\x89PNG'))
        self.assertEqual(
            res['Content-Disposition'], 'attachment; filename="self-order-qr-silom.png"',
        )

    def test_qr_png_is_404_on_a_disabled_branch(self):
        self.branch.self_order_enabled = False
        self.branch.save()
        res = self.c.get(f'/order/{self.branch.id}/qr.png')
        self.assertEqual(res.status_code, 404)

    def test_beam_refusal_is_a_readable_4xx_not_a_502(self):
        """Cloudflare replaces a 502's JSON body with plain text, which Safari
        reports as "The string did not match the expected pattern"."""
        draft = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
        refusal = gateways.GatewayError(
            'Beam API error 400: {"message":"inputs are failing validation; '
            'payment method is not supported"}', 502,
        )
        with patch.object(selforder, 'start_payment', side_effect=refusal):
            res = self.c.post(
                f'/order/s/{draft.token}/pay/', data={'method': 'LINE_PAY'},
                content_type='application/json',
            )
        self.assertEqual(res.status_code, 400)
        self.assertIn('choose another', res.json()['error'])
        self.assertNotIn('Beam API', res.json()['error'])


# ─── Frequently bought together ──────────────────────────────────────────────
class SelfOrderSuggestionTests(TestCase):
    """The till's upsell strip on the menu: same rules, at every branch."""

    def setUp(self):
        make_shop()
        self.branch = make_branch()
        open_shift(self.branch)
        self.latte = make_product(self.branch, name='Latte')
        self.croissant = make_product(self.branch, name='Croissant', price='60.00')
        SuggestionRule.objects.create(
            branch=None, kind='pair', antecedent_key='latte', antecedent_size=1,
            consequent_name='croissant', lift=3, score=3, basket_count=20,
        )
        self.c = Client()

    def _suggest(self, *products):
        return self.c.post(
            f'/order/{self.branch.id}/suggest/',
            data={'product_ids': [str(p.id) for p in products]},
            content_type='application/json',
        )

    def test_offers_what_is_bought_together(self):
        res = self._suggest(self.latte)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()['suggestions'], [
            {'id': str(self.croissant.id), 'reason': 'often_together',
             'because_id': str(self.latte.id)},
        ])

    def test_offered_where_the_tills_strip_is_switched_off(self):
        """The branch switch is the till's; self-order suggests everywhere."""
        self.branch.suggestions_enabled = False
        self.branch.save()
        self.assertEqual(len(self._suggest(self.latte).json()['suggestions']), 1)

    def test_sold_out_pairing_gives_its_slot_to_the_next(self):
        """The menu hides sold-out items, so suggesting one wastes a tile."""
        cookie = make_product(self.branch, name='Cookie', price='40.00')
        SuggestionRule.objects.create(
            branch=None, kind='pair', antecedent_key='latte', antecedent_size=1,
            consequent_name='cookie', lift=2, score=2, basket_count=20,
        )
        self.croissant.stock = 0
        self.croissant.save()
        ids = [s['id'] for s in self._suggest(self.latte).json()['suggestions']]
        self.assertEqual(ids, [str(cookie.id)])

    def test_closed_branch_offers_nothing(self):
        self.branch.shifts.update(status='closed', closed_at=djtz.now())
        self.assertEqual(self._suggest(self.latte).json()['suggestions'], [])

    def test_suggested_line_is_attributed_on_the_order(self):
        """A line added from the strip lands as ``suggested`` on the Order, as
        a till's does, so the uplift report counts self-orders too."""
        with StubGateway():
            d = selforder.create_draft(self.branch, [
                {'product_id': str(self.latte.id), 'qty': 1},
                {'product_id': str(self.croissant.id), 'qty': 1, 'suggested': True},
            ])
            selforder.start_payment(d, 'qr', redirect_url='https://x/')
        with StubGateway(paid=True):
            order = selforder.promote(SelfOrder.objects.get(pk=d.pk))
        by_name = {i.name: i.suggested for i in order.items.all()}
        self.assertEqual(by_name, {'Latte': False, 'Croissant': True})


# ─── Discounts the customer picks ────────────────────────────────────────────
class SelfOrderDiscountTests(TestCase):
    """The till's preset dropdown, on the menu: picked by the customer, checked
    and computed by the server (bravepos/discount_rules.py)."""

    def setUp(self):
        make_shop()
        self.branch = make_branch()
        self.branch.discount_types_enabled = True
        self.branch.save()
        open_shift(self.branch)
        self.latte = make_product(self.branch, name='Latte', price='90.00', stock=10)
        self.cake = make_product(self.branch, name='Cake', price='125.00', stock=10)
        self.cookie = make_product(self.branch, name='Cookie', price='25.00', stock=10)
        self.c = Client()

    def _preset(self, products=(), **kw):
        kw.setdefault('self_order', True)
        d = DiscountType.objects.create(branch=self.branch, **kw)
        if products:
            d.products.set(products)
        return d

    def _items(self, *lines):
        return [{'product_id': str(p.id), 'qty': q, **({'discount_type_id': str(d.id)} if d else {})}
                for p, q, d in lines]

    def test_picked_percent_discount_is_computed_here_and_rounds_the_bill(self):
        d = self._preset([self.cake], name='Cake 15%', kind='percent', value=15,
                         applies_to=DiscountType.APPLIES_PRODUCTS)
        items, goods = selforder.price_cart(self.branch, self._items((self.cake, 1, d)))
        # 15% of 125 = 18.75 off → 106.25, and a discounted bill rounds to the baht.
        self.assertEqual(items[0]['discount'], 18.75)
        self.assertEqual(items[0]['discount_label'], 'Cake 15%')
        self.assertEqual(goods, Decimal('106'))

    def test_a_discount_the_line_is_not_offered_is_ignored(self):
        cake_only = self._preset([self.cake], name='Cake 50%', kind='percent', value=50,
                                 applies_to=DiscountType.APPLIES_PRODUCTS)
        items, goods = selforder.price_cart(self.branch, self._items((self.latte, 1, cake_only)))
        self.assertEqual(items[0]['discount'], 0)
        self.assertEqual(goods, Decimal('90.00'))

    def test_an_unknown_or_other_branch_preset_is_ignored(self):
        other = make_branch(name='Elsewhere')
        foreign = DiscountType.objects.create(branch=other, name='All 90%', kind='percent', value=90)
        items, goods = selforder.price_cart(self.branch, self._items((self.latte, 1, foreign)))
        self.assertEqual(items[0]['discount'], 0)
        items, _ = selforder.price_cart(self.branch, [
            {'product_id': str(self.latte.id), 'qty': 1, 'discount_type_id': 'other'},
        ])
        self.assertEqual(items[0]['discount'], 0)

    def test_a_promotion_not_ticked_for_self_order_is_till_only(self):
        """Staff and near-expiry discounts need a cashier's judgement: unless a
        promotion is ticked for self-order, the website neither lists it nor
        accepts it."""
        staff = self._preset(name='TRP STAFF', kind='percent', value=25, self_order=False)
        res = selforder.preview(self.branch, self._items((self.latte, 1, staff)))
        self.assertEqual(res['lines'][0]['options'], [])
        self.assertEqual(res['discount'], 0)
        # The till still offers it.
        self.assertIn(str(staff.id), [p['id'] for p in
                                      selforder.discounts.preset_feed(self.branch, '3')])

    def test_branch_without_discount_types_offers_none(self):
        self.branch.discount_types_enabled = False
        self.branch.save()
        d = self._preset(name='All 10%', kind='percent', value=10)
        items, goods = selforder.price_cart(self.branch, self._items((self.latte, 1, d)))
        self.assertEqual(items[0]['discount'], 0)
        self.assertEqual(selforder.preview(self.branch, self._items((self.latte, 1, None)))
                         ['lines'][0]['options'], [])

    def test_expired_promotion_is_not_offered(self):
        d = self._preset(name='Ended', kind='percent', value=10,
                         end_date=djtz.localdate() - timezone_timedelta(days=1))
        items, _ = selforder.price_cart(self.branch, self._items((self.latte, 1, d)))
        self.assertEqual(items[0]['discount'], 0)

    def test_free_item_picked_from_a_category_is_not_offered_online(self):
        d = self._preset(name='Free drink', kind='free', value=0,
                         free_category=self.latte.category)
        lines = selforder.preview(self.branch, self._items((self.cake, 1, None)))['lines']
        self.assertNotIn(str(d.id), [o['id'] for o in lines[0]['options']])

    def test_preview_lists_options_and_the_bill(self):
        d = self._preset([self.latte], name='Latte ฿10', kind='fixed', value=10,
                         applies_to=DiscountType.APPLIES_PRODUCTS)
        res = self.c.post(f'/order/{self.branch.id}/price/',
                          data={'items': self._items((self.latte, 2, d), (self.cake, 1, None))},
                          content_type='application/json')
        self.assertEqual(res.status_code, 200)
        body = res.json()
        latte, cake = body['lines']
        self.assertEqual([o['id'] for o in latte['options']], [str(d.id)])
        self.assertEqual(latte['options'][0]['value'], '฿10 off')
        self.assertEqual(latte['discount'], 10)
        self.assertEqual(cake['options'], [])
        self.assertEqual(body['subtotal'], 305.0)
        self.assertEqual(body['discount'], 10.0)
        self.assertEqual(body['total'], 295.0)

    def test_paid_order_records_the_discount_and_gives_the_free_item(self):
        pct = self._preset([self.cake], name='Cake 15%', kind='percent', value=15,
                           applies_to=DiscountType.APPLIES_PRODUCTS, code='PR-0001')
        free = self._preset([self.latte], name='Free cookie', kind='free', value=0,
                            applies_to=DiscountType.APPLIES_PRODUCTS, free_product=self.cookie)
        with StubGateway() as gw:
            d = selforder.create_draft(self.branch, self._items((self.cake, 1, pct), (self.latte, 1, free)))
            selforder.start_payment(d, 'qr', redirect_url='https://x/')
        # 125 + 90 = 215, less 18.75 = 196.25 → rounds to 196; that is what Beam charges.
        self.assertEqual(d.goods_total, Decimal('196'))
        self.assertEqual(gw.created_charges[0]['amount'], Decimal('196'))
        with StubGateway(paid=True):
            order = selforder.promote(SelfOrder.objects.get(pk=d.pk))

        self.assertEqual(order.subtotal, Decimal('215.00'))
        self.assertEqual(order.discount_amount, Decimal('18.75'))
        self.assertEqual(order.discount_type, 'item')
        self.assertEqual(order.total, Decimal('196.00'))
        cake_line = order.items.get(product_id=self.cake.id)
        self.assertEqual(cake_line.discount, Decimal('18.75'))
        self.assertEqual(cake_line.discount_code, 'PR-0001')
        # The cookie is not on the bill; it leaves stock on a "Free item" history line.
        self.assertFalse(order.items.filter(product_id=self.cookie.id).exists())
        self.cookie.refresh_from_db()
        self.assertEqual(self.cookie.stock, 9)
        self.assertFalse(StockDocument.objects.filter(ref_no=order.order_number).exists())
        self.assertTrue(StockMovement.objects.filter(
            product=self.cookie, type='out', document_no=order.order_number,
            note__startswith='Free item').exists())

    def _free_cookie(self):
        return self._preset([self.latte], name='Free cookie', kind='free', value=0,
                            applies_to=DiscountType.APPLIES_PRODUCTS, free_product=self.cookie)

    def _free_stock(self, free):
        line = selforder.preview(self.branch, self._items((self.latte, 1, free)))['lines'][0]
        return line['free'][0]['stock']

    def test_free_item_in_stock_is_ok(self):
        Product.objects.filter(pk=self.cookie.pk).update(stock=4, counter_stock=3)
        self.assertEqual(self._free_stock(self._free_cookie()), 'ok')

    def test_free_item_down_to_the_counter_stock_points_to_the_counter(self):
        Product.objects.filter(pk=self.cookie.pk).update(stock=3, counter_stock=3)
        free = self._free_cookie()
        self.assertEqual(self._free_stock(free), 'counter')
        with StubGateway() as gw:
            d = selforder.create_draft(self.branch, self._items((self.latte, 1, free)))
            with self.assertRaisesRegex(selforder.SelfOrderError, 'free Cookie .*at the counter'):
                selforder.start_payment(d, 'qr', redirect_url='https://x/')
        self.assertEqual(gw.created_charges, [])

    def test_free_item_with_no_stock_is_out_of_stock(self):
        for stock in (0, -2):
            with self.subTest(stock=stock):
                Product.objects.filter(pk=self.cookie.pk).update(stock=stock, counter_stock=3)
                free = self._free_cookie()
                self.assertEqual(self._free_stock(free), 'sold_out')
                with StubGateway():
                    d = selforder.create_draft(self.branch, self._items((self.latte, 1, free)))
                    with self.assertRaisesRegex(selforder.SelfOrderError,
                                                'free Cookie is out of stock'):
                        selforder.start_payment(d, 'qr', redirect_url='https://x/')

    def test_free_item_counts_the_same_product_bought_in_the_cart(self):
        Product.objects.filter(pk=self.cookie.pk).update(stock=4, counter_stock=3)
        free = self._free_cookie()
        line = selforder.preview(self.branch, self._items(
            (self.latte, 1, free), (self.cookie, 1, None)))['lines'][0]
        self.assertEqual(line['free'][0]['stock'], 'counter')

    def test_pay_page_shows_the_discount(self):
        d = self._preset([self.cake], name='Cake 15%', kind='percent', value=15,
                         applies_to=DiscountType.APPLIES_PRODUCTS)
        draft = selforder.create_draft(self.branch, self._items((self.cake, 1, d)))
        res = self.c.get(f'/order/s/{draft.token}/')
        self.assertContains(res, 'Cake 15%')
        self.assertContains(res, '−฿18.75')
        self.assertContains(res, '฿106.00')
        self.assertContains(res, '−฿0.25')


class SelfOrderAutoFreeItemTests(TestCase):
    """An "Apply automatically" free item (dry ice) ticked for self-order: the
    menu adds it by itself for every unit, the customer can't decline it, and
    it leaves stock with the order — at dry-ice (test) branches only."""

    def setUp(self):
        make_shop()
        self.branch = make_branch()
        self.branch.discount_types_enabled = True
        self.branch.is_test = True
        self.branch.save()
        open_shift(self.branch)
        self.cake = make_product(self.branch, name='Cake', price='125.00', stock=10)
        self.latte = make_product(self.branch, name='Latte', price='90.00', stock=10)
        self.ice = make_product(self.branch, name='Dry-Ice', price='5.00', stock=10)
        self.auto = DiscountType.objects.create(
            branch=self.branch, name='Dry ice', kind='free', value=0, free_product=self.ice,
            free_qty=1, applies_to=DiscountType.APPLIES_PRODUCTS, auto_apply=True,
            self_order=True)
        self.auto.products.set([self.cake])
        self.c = Client()

    def _cart(self, cake=2, **extra):
        return [{'product_id': str(self.cake.id), 'qty': cake, **extra},
                {'product_id': str(self.latte.id), 'qty': 1}]

    def _free(self, items):
        return [it for it in items if it.get('is_free')]

    def test_price_cart_adds_the_free_line_per_unit(self):
        items, goods = selforder.price_cart(self.branch, self._cart(3))
        free = self._free(items)
        self.assertEqual(len(free), 1)
        self.assertEqual(free[0]['product_id'], str(self.ice.id))
        self.assertEqual(free[0]['name'], 'Dry-Ice')
        self.assertEqual(free[0]['qty'], 3)
        self.assertEqual(free[0]['free_of'], str(self.cake.id))
        self.assertTrue(free[0]['auto'])
        # Right after the cake that earns it; not on the bill.
        self.assertEqual([it['name'] for it in items], ['Cake', 'Dry-Ice', 'Latte'])
        self.assertEqual(goods, Decimal('465.00'))
        self.assertEqual(selforder.bill_figures(items), (Decimal('465.0'), Decimal('0.0')))

    def test_the_customer_cannot_pick_or_decline_it(self):
        # Never offered as a pick; naming it on the line changes nothing.
        preview = selforder.preview(self.branch, self._cart(2))
        self.assertEqual(preview['lines'][0]['options'], [])
        self.assertEqual(preview['lines'][0]['free'],
                         [{'name': 'Dry-Ice', 'qty': 2, 'stock': 'ok'}])
        for extra in ({'discount_type_id': str(self.auto.id)}, {'auto_off': [str(self.auto.id)]},
                      {'is_free': True}):
            items, _ = selforder.price_cart(self.branch, self._cart(2, **extra))
            self.assertEqual([(f['name'], f['qty']) for f in self._free(items)],
                             [('Dry-Ice', 2)], extra)
            self.assertEqual(items[0]['discount_type_id'], '', extra)

    def test_it_leaves_room_for_a_picked_promotion(self):
        pct = DiscountType.objects.create(
            branch=self.branch, name='Cake 10%', kind='percent', value=10,
            applies_to=DiscountType.APPLIES_PRODUCTS, self_order=True)
        pct.products.set([self.cake])
        items, goods = selforder.price_cart(
            self.branch, self._cart(1, discount_type_id=str(pct.id)))
        self.assertEqual(items[0]['discount_label'], 'Cake 10%')
        self.assertEqual([f['name'] for f in self._free(items)], ['Dry-Ice'])
        self.assertEqual(goods, Decimal('203'))   # 125 − 12.50 + 90 = 202.50, rounded

    def test_paid_order_stocks_it_out_and_keeps_it(self):
        with StubGateway() as gw:
            d = selforder.create_draft(self.branch, self._cart(2))
            selforder.start_payment(d, 'qr', redirect_url='https://x/')
        self.assertEqual(gw.created_charges[0]['amount'], Decimal('340.00'))
        # The hold counts the free units: they leave the shelf too.
        self.assertEqual(selforder.held_quantities(self.branch)[str(self.ice.id)], 2)
        with StubGateway(paid=True):
            order = selforder.promote(SelfOrder.objects.get(pk=d.pk))
        self.assertEqual(order.total, Decimal('340.00'))
        self.assertEqual(order.discount_amount, Decimal('0'))
        self.assertFalse(order.items.filter(product_id=self.ice.id).exists())
        self.ice.refresh_from_db()
        self.assertEqual(self.ice.stock, 8)
        self.assertEqual(StockMovement.objects.filter(
            product=self.ice, type='out', document_no=order.order_number,
            note__startswith='Free item').count(), 1)
        self.assertEqual([(f['product_id'], f['name'], f['qty']) for f in order.free_items],
                         [(str(self.ice.id), 'Dry-Ice', 2)])

    def test_low_stock_never_holds_up_the_order(self):
        """Out of dry ice, or down to the counter's units: the customer can't
        decline it, so checkout goes ahead and the shop hands over what it has."""
        for stock in (0, 2):
            with self.subTest(stock=stock):
                Product.objects.filter(pk=self.ice.pk).update(stock=stock, counter_stock=3)
                line = selforder.preview(self.branch, self._cart(2))['lines'][0]
                self.assertEqual(line['free'][0]['stock'], 'ok')
                with StubGateway() as gw:
                    d = selforder.create_draft(self.branch, self._cart(2))
                    selforder.start_payment(d, 'qr', redirect_url='https://x/')
                self.assertEqual(len(gw.created_charges), 1)
                selforder.cancel_payment(d)

    def test_pay_page_lists_it_as_free(self):
        draft = selforder.create_draft(self.branch, self._cart(2))
        res = self.c.get(f'/order/s/{draft.token}/')
        self.assertContains(res, 'Dry-Ice × 2 <span class="muted">ฟรี · Free</span>')

    def test_not_without_the_self_order_tick(self):
        self.auto.self_order = False
        self.auto.save()
        items, _ = selforder.price_cart(self.branch, self._cart(2))
        self.assertEqual(self._free(items), [])

    def test_not_outside_the_dry_ice_gate(self):
        for flags in ({'is_test': False}, {'is_cs': True}):
            with self.subTest(**flags):
                Branch.objects.filter(pk=self.branch.pk).update(
                    **{'is_test': True, 'is_cs': False, **flags})
                self.branch.refresh_from_db()
                items, _ = selforder.price_cart(self.branch, self._cart(2))
                self.assertEqual(self._free(items), [])

    def _slip_rows(self, order):
        from bravepos import receipt_image
        rows, totals = [], []
        item_row = receipt_image._Canvas.item_row
        grand = receipt_image._Canvas.grand_total_row

        def spy_item(canvas, text, amount):
            rows.append((text, amount))
            return item_row(canvas, text, amount)

        def spy_grand(canvas, *args):
            totals.append(args[0])
            return grand(canvas, *args)

        with patch.object(receipt_image._Canvas, 'item_row', spy_item), \
                patch.object(receipt_image._Canvas, 'grand_total_row', spy_grand):
            png = receipt_image.render_customer_slip(order)
        self.assertTrue(png.startswith(b'\x89PNG'))
        # Drawn twice: once to measure, once for real.
        return rows[:len(rows) // 2], totals[0]

    def _paid_order(self):
        with StubGateway():
            d = selforder.create_draft(self.branch, self._cart(2))
            selforder.start_payment(d, 'qr', redirect_url='https://x/')
        with StubGateway(paid=True):
            return selforder.promote(SelfOrder.objects.get(pk=d.pk))

    def test_customer_slip_prints_it_free_after_the_bought_items(self):
        rows, count = self._slip_rows(self._paid_order())
        self.assertEqual(rows[-1], ('2    Dry-Ice', 'ฟรี'))
        self.assertEqual([r[0] for r in rows[:-1]], ['2    Cake', '1    Latte'])
        self.assertEqual(count, 'จำนวน 3 ชิ้น')

    def test_customer_slip_outside_the_gate_leaves_it_off(self):
        order = self._paid_order()
        Branch.objects.filter(pk=self.branch.pk).update(is_test=False)
        order = Order.objects.get(pk=order.pk)
        rows, count = self._slip_rows(order)
        self.assertNotIn('Dry-Ice', ' '.join(r[0] for r in rows))
        self.assertEqual(count, 'จำนวน 3 ชิ้น')


# ─── Branch-level payment credentials ────────────────────────────────────────
class BranchPaymentConfigTests(TestCase):
    """Every branch owns its payment config; the shop row only seeds new ones."""

    def setUp(self):
        self.shop = make_shop()
        self.shop.beam_merchant_id = 'SHOP-MERCHANT'
        self.shop.beam_api_key = 'shop-key'
        self.shop.beam_card_fee_percent = Decimal('3.65')
        self.shop.save()
        self.branch = make_branch()

    def test_new_branch_is_seeded_from_the_shop_template(self):
        """Creating a branch copies the shop credentials onto it — so a branch
        can take payments the moment it exists, with no manual step."""
        from bravepos.gateways import resolve_payment_config
        self.assertEqual(self.branch.beam_merchant_id, 'SHOP-MERCHANT')
        self.assertEqual(self.branch.beam_api_key, 'shop-key')

        cfg = resolve_payment_config(self.branch)
        self.assertEqual(cfg.source, 'branch')
        self.assertEqual(cfg.beam_merchant_id, 'SHOP-MERCHANT')

    def test_editing_the_template_does_not_touch_existing_branches(self):
        """The shop row is a template, not a live parent.  Changing it must never
        redirect money at a branch that is already trading."""
        from bravepos.gateways import resolve_payment_config
        self.shop.beam_merchant_id = 'NEW-MERCHANT'
        self.shop.beam_api_key = 'new-key'
        self.shop.save()

        cfg = resolve_payment_config(self.branch)
        self.assertEqual(cfg.beam_merchant_id, 'SHOP-MERCHANT')
        self.assertEqual(cfg.beam_api_key, 'shop-key')

    def test_no_branch_resolves_to_shop(self):
        from bravepos.gateways import resolve_payment_config
        self.assertEqual(resolve_payment_config(None).beam_merchant_id, 'SHOP-MERCHANT')

    def test_branch_uses_its_own_keys_and_fee(self):
        from bravepos.gateways import resolve_payment_config
        self.branch.beam_merchant_id = 'BRANCH-MERCHANT'
        self.branch.beam_api_key = 'branch-key'
        self.branch.beam_card_fee_percent = Decimal('2.00')
        self.branch.save()

        cfg = resolve_payment_config(self.branch)
        self.assertEqual(cfg.source, 'branch')
        self.assertEqual(cfg.beam_merchant_id, 'BRANCH-MERCHANT')
        self.assertEqual(cfg.beam_card_fee_percent, Decimal('2.00'))
        # VAT is always shop-wide, even though credentials are per-branch.
        self.assertEqual(cfg.tax_percent, self.shop.tax_percent)

    def test_unconfigured_live_branch_falls_back_to_shop(self):
        """Belt and braces for a missed backfill: a live branch with no keys of
        its own keeps trading on the shop account rather than erroring at the
        till."""
        from bravepos.gateways import resolve_payment_config
        Branch.objects.filter(pk=self.branch.pk).update(
            beam_merchant_id='', beam_api_key='',
            omise_public_key='', omise_secret_key='',
            beam_sandbox=False,
        )
        cfg = resolve_payment_config(Branch.objects.get(pk=self.branch.pk))
        self.assertEqual(cfg.source, 'shop')
        self.assertEqual(cfg.beam_merchant_id, 'SHOP-MERCHANT')

    def test_unconfigured_test_branch_never_falls_back_to_live_keys(self):
        """The one case worth refusing: a test branch must not quietly reach for
        the shop's (live) account."""
        from bravepos.gateways import GatewayConfigError, resolve_payment_config
        Branch.objects.filter(pk=self.branch.pk).update(
            beam_merchant_id='', beam_api_key='',
            omise_public_key='', omise_secret_key='',
            beam_sandbox=True,
        )
        branch = Branch.objects.get(pk=self.branch.pk)

        cfg = resolve_payment_config(branch)
        self.assertEqual(cfg.source, 'branch')
        self.assertEqual(cfg.beam_merchant_id, '')

        with self.assertRaises(GatewayConfigError):
            gateways._beam_credentials(cfg)

    def test_self_order_charge_routes_to_branch_account(self):
        """A self-order charges the account belonging to that branch."""
        open_shift(self.branch)
        p = make_product(self.branch, price='100.00')
        self.branch.beam_merchant_id = 'BRANCH-MERCHANT'
        self.branch.beam_api_key = 'branch-key'
        self.branch.save()

        with StubGateway() as gw:
            d = selforder.create_draft(self.branch, [{'product_id': str(p.id), 'qty': 1}])
            selforder.start_payment(d, 'qr', redirect_url='https://x/')

        # The stub records the branch each charge was created for.
        self.assertEqual(gw.created_charges[0]['branch'], self.branch)


# ─── Payment idempotency ─────────────────────────────────────────────────────
class StartPaymentTests(TestCase):
    def setUp(self):
        make_shop()
        self.branch = make_branch()
        open_shift(self.branch)
        self.p = make_product(self.branch, price='100.00')

    def test_second_pay_call_does_not_mint_a_second_charge(self):
        """Otherwise a customer ends up holding a live PromptPay QR *and* a live
        card link, for different amounts, both payable."""
        with StubGateway() as gw:
            draft = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
            first = selforder.start_payment(draft, 'qr', redirect_url='https://x/')
            draft.refresh_from_db()
            second = selforder.start_payment(draft, 'card', redirect_url='https://x/')

        self.assertEqual(len(gw.created_charges), 1)
        self.assertEqual(len(gw.created_links), 0, 'the card call must not create a link')
        self.assertEqual(second['method'], 'qr')          # first method wins
        self.assertEqual(first['qr_image'], second['qr_image'])

    def test_card_link_redirects_to_the_customers_own_status_page(self):
        """Not the POS host — the customer must land back on their order."""
        with StubGateway() as gw:
            draft = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
            selforder.start_payment(
                draft, 'card', redirect_url=f'https://shop.test/order/s/{draft.token}/',
            )
        self.assertIn(draft.token, gw.created_links[0]['redirect_url'])


    def test_wallet_charge_is_the_goods_total_and_returns_to_the_order(self):
        """An e-wallet / banking app adds no fee, and Beam sends the customer
        back to their own order page."""
        with StubGateway() as gw:
            draft = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
            res = selforder.start_payment(
                draft, 'KPLUS', redirect_url=f'https://shop.test/order/s/{draft.token}/',
                device_type='IOS',
            )
        draft.refresh_from_db()
        charge = gw.created_charges[0]
        self.assertEqual(charge['method_type'], 'KPLUS')
        self.assertEqual(charge['device_type'], 'IOS')
        self.assertIn(draft.token, charge['return_url'])
        self.assertEqual(charge['amount'], Decimal('100.00'))
        self.assertEqual(draft.total, Decimal('100.00'))
        self.assertEqual(draft.payment_method, 'Beam KPlus')
        self.assertEqual(res['payment_uri'], 'https://pay.beam.test/app')

    def test_wallet_replay_hands_back_the_same_link(self):
        with StubGateway() as gw:
            draft = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
            first = selforder.start_payment(draft, 'LINE_PAY', redirect_url='https://x/')
            draft.refresh_from_db()
            second = selforder.start_payment(draft, 'qr', redirect_url='https://x/')
        self.assertEqual(len(gw.created_charges), 1)
        self.assertEqual(second['method'], 'app')
        self.assertEqual(first['payment_uri'], second['payment_uri'])

    def test_unknown_method_is_refused(self):
        with StubGateway():
            draft = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
            with self.assertRaises(selforder.SelfOrderError):
                selforder.start_payment(draft, 'MAKE', redirect_url='https://x/')

    def test_paid_wallet_order_refunds_through_beam_on_void(self):
        with StubGateway() as gw:
            draft = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
            selforder.start_payment(draft, 'TRUE_MONEY', redirect_url='https://x/')
            gw.paid = True
            order = selforder.promote(SelfOrder.objects.get(pk=draft.pk))
        self.assertEqual(order.payment_method, 'Beam TrueMoney')
        self.assertEqual(order.beam_charge_id, 'chg_1')
        self.assertIn(order.payment_method, gateways.BEAM_METHODS)


# ─── Promotion ───────────────────────────────────────────────────────────────
class PromotionTests(TestCase):
    def setUp(self):
        make_shop()
        self.branch = make_branch()
        open_shift(self.branch)
        self.p = make_product(self.branch, price='100.00', stock=10)

    def _draft(self, qty=1):
        with StubGateway():
            d = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': qty}])
            selforder.start_payment(d, 'qr', redirect_url='https://x/')
        return SelfOrder.objects.get(pk=d.pk)

    def test_unpaid_draft_creates_no_order(self):
        d = self._draft()
        with StubGateway(paid=False):
            self.assertIsNone(selforder.promote(d))
        self.assertEqual(Order.objects.count(), 0)

    def test_paid_draft_becomes_a_kiosk_order(self):
        d = self._draft(qty=2)
        with StubGateway(paid=True):
            order = selforder.promote(d)

        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(order.source, 'self_order')
        self.assertEqual(order.status, 'completed')
        self.assertEqual(order.staff, 'Self Order')
        self.assertEqual(order.total, Decimal('200.00'))
        self.assertIsNotNone(order.queue_number)
        # Stock moved, and the sale is attributed to the open shift.
        self.p.refresh_from_db()
        self.assertEqual(self.p.stock, 8)
        self.assertIsNotNone(order.shift)

    def _past_order(self, n, branch, source, queue, days_ago=0):
        o = Order.objects.create(
            branch=branch, order_number=f'Q-{n}', source=source, queue_number=queue,
        )
        if days_ago:
            Order.objects.filter(pk=o.pk).update(
                created_at=djtz.now() - timezone_timedelta(days=days_ago))
        return o

    def _share_the_queue(self):
        self.branch.common_queue_enabled = True
        self.branch.save(update_fields=['common_queue_enabled'])

    def _counter_sale(self):
        return create_order_from_items(
            branch=self.branch,
            items=[{'product_id': str(self.p.id), 'qty': 1, 'price': '100.00'}],
            payment_method='Cash', goods_total=Decimal('100.00'),
            subtotal=Decimal('100.00'), paid_amount=Decimal('100.00'),
        )

    def test_self_order_queue_counts_only_todays_self_orders(self):
        """Queue = today's highest self-order number + 1. Till sales, other
        branches and earlier days don't count."""
        other = make_branch(name='Other')
        self._past_order(0, other, 'self_order', 9)
        self._past_order(1, self.branch, 'counter', 40)
        self._past_order(2, self.branch, 'self_order', 140, days_ago=1)
        self._past_order(3, self.branch, 'self_order', 1)
        self._past_order(4, self.branch, 'self_order', 2)
        with StubGateway(paid=True):
            order = selforder.promote(self._draft())
        self.assertEqual(order.queue_number, 3)

    def test_first_self_order_of_the_day_is_one(self):
        self._past_order(0, self.branch, 'self_order', 57, days_ago=1)
        with StubGateway(paid=True):
            order = selforder.promote(self._draft())
        self.assertEqual(order.queue_number, 1)

    def test_till_queue_ignores_self_orders(self):
        """A self-order numbered high today must not push the till's count."""
        self._past_order(0, self.branch, 'counter', 1)
        self._past_order(1, self.branch, 'counter', 2)
        self._past_order(2, self.branch, 'self_order', 141)
        self.assertEqual(self._counter_sale().queue_number, 3)

    def test_shared_queue_self_order_follows_a_counter_sale(self):
        """One count per branch per day. Other branches and earlier days don't
        count."""
        self._share_the_queue()
        other = make_branch(name='Other')
        self._past_order(0, other, 'self_order', 9)
        self._past_order(1, self.branch, 'self_order', 140, days_ago=1)
        self._past_order(2, self.branch, 'counter', 1)
        self._past_order(3, self.branch, 'self_order', 2)
        self._past_order(4, self.branch, 'counter', 3)
        with StubGateway(paid=True):
            order = selforder.promote(self._draft())
        self.assertEqual(order.queue_number, 4)

    def test_shared_queue_counter_sale_follows_a_self_order(self):
        self._share_the_queue()
        self._past_order(0, self.branch, 'counter', 1)
        self._past_order(1, self.branch, 'self_order', 2)
        self._past_order(2, self.branch, 'self_order', 3)
        self.assertEqual(self._counter_sale().queue_number, 4)

    def test_shared_queue_starts_from_one_each_day(self):
        self._share_the_queue()
        self._past_order(0, self.branch, 'self_order', 57, days_ago=1)
        self._past_order(1, self.branch, 'counter', 58, days_ago=1)
        self.assertEqual(self._counter_sale().queue_number, 1)

    def test_order_type_only_prints_on_a_shared_queue_branch(self):
        till = self._past_order(0, self.branch, 'counter', 1)
        online = self._past_order(1, self.branch, 'self_order', 1)
        self.assertEqual((till.receipt_order_type, online.receipt_order_type), ('', ''))

        self._share_the_queue()
        till = Order.objects.get(pk=till.pk)
        online = Order.objects.get(pk=online.pk)
        self.assertEqual(
            (till.receipt_order_type, online.receipt_order_type),
            ('counter', 'self_order'),
        )

    def test_paid_poll_returns_the_plain_queue_number(self):
        d = self._draft()
        with StubGateway(paid=True):
            selforder.promote(d)
        with StubGateway(paid=True):
            res = Client().get(f'/order/s/{d.token}/status/')
        self.assertEqual(res.json().get('queue_number'), 1, res.content)

    def test_promotion_is_idempotent(self):
        d = self._draft()
        with StubGateway(paid=True):
            a = selforder.promote(d)
            b = selforder.promote(SelfOrder.objects.get(pk=d.pk))
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(Order.objects.count(), 1)

    def test_refunded_link_resolves_instead_of_polling_forever(self):
        """REFUNDED used to fall through to 'pending', so a refunded link was
        polled on a 3s timer indefinitely."""
        with StubGateway() as gw:
            d = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
            selforder.start_payment(d, 'card', redirect_url='https://x/')
            gw.link_status = 'failed'      # what gateways maps REFUNDED to now
            self.assertIsNone(selforder.promote(SelfOrder.objects.get(pk=d.pk)))

        d.refresh_from_db()
        self.assertEqual(d.status, 'failed')
        self.assertEqual(Order.objects.count(), 0)


# ─── Orphan recovery (the sweeper) ───────────────────────────────────────────
class ReconcileTests(TestCase):
    def setUp(self):
        make_shop()
        self.branch = make_branch()
        open_shift(self.branch)
        self.p = make_product(self.branch, price='100.00')

    def test_sweeper_promotes_a_draft_nobody_polled(self):
        """The customer paid and closed the tab; the POS was asleep. The money
        is with Beam — without the sweeper there is no order and no receipt."""
        from django.core.management import call_command
        from io import StringIO

        with StubGateway() as gw:
            d = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
            selforder.start_payment(d, 'qr', redirect_url='https://x/')
            self.assertEqual(Order.objects.count(), 0)   # nobody polled

            gw.paid = True
            out = StringIO()
            call_command('reconcile_selforders', stdout=out)

        self.assertEqual(Order.objects.count(), 1)
        d.refresh_from_db()
        self.assertEqual(d.status, 'paid')
        self.assertIsNotNone(d.order)

    def test_sweeper_ignores_drafts_that_never_reached_a_gateway(self):
        selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
        from django.core.management import call_command
        from io import StringIO
        with StubGateway(paid=True):
            call_command('reconcile_selforders', stdout=StringIO())
        self.assertEqual(Order.objects.count(), 0)


# ─── Shift attribution ───────────────────────────────────────────────────────
class ShiftAttributionTests(TestCase):
    def test_order_confirmed_after_the_round_closed_still_counts(self):
        """Pay 22:01, close the round 22:02, confirm 22:03.

        The old time-windowed summary dropped this sale from BOTH rounds.
        """
        from bravepos.views import shift_orders

        make_shop()
        branch = make_branch()
        shift = open_shift(branch)
        p = make_product(branch, price='100.00')

        with StubGateway() as gw:
            d = selforder.create_draft(branch, [{'product_id': str(p.id), 'qty': 1}])
            selforder.start_payment(d, 'qr', redirect_url='https://x/')

            # Cashier closes the round before the confirmation lands.
            shift.status = 'closed'
            shift.closed_at = djtz.now()
            shift.save()

            gw.paid = True
            order = selforder.promote(SelfOrder.objects.get(pk=d.pk))

        self.assertEqual(order.shift_id, shift.id)
        self.assertIn(order, list(shift_orders(shift)))


# ─── Concurrency: the reason Phase 0 exists ──────────────────────────────────
@REQUIRES_ROW_LOCKS
class ConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        make_shop()
        self.branch = make_branch()
        open_shift(self.branch)
        self.p = make_product(self.branch, price='100.00', stock=100)

    def test_two_pollers_on_one_draft_create_exactly_one_order(self):
        """The customer's phone and the POS poll the same token at once."""
        with StubGateway() as gw:
            d = selforder.create_draft(self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
            selforder.start_payment(d, 'qr', redirect_url='https://x/')
            gw.paid = True

            def poll():
                selforder.promote(SelfOrder.objects.get(pk=d.pk))

            errors = run_concurrently([poll, poll, poll])

        self.assertEqual(errors, [], f'pollers raised: {errors}')
        self.assertEqual(Order.objects.count(), 1)

    def test_concurrent_checkouts_do_not_collide_on_order_number(self):
        """A self-order confirming while a cashier rings up used to 500 on the
        unique order_number — after the customer's money was already taken."""
        def ring_up():
            create_order_from_items(
                branch=self.branch,
                items=[{'product_id': str(self.p.id), 'name': 'Latte',
                        'price': '100.00', 'qty': 1}],
                payment_method='Cash',
                goods_total=Decimal('100.00'),
                paid_amount=Decimal('100.00'),
            )

        errors = run_concurrently([ring_up] * 6)

        self.assertEqual(errors, [], f'concurrent checkout raised: {errors}')
        self.assertEqual(Order.objects.count(), 6)
        self.assertEqual(
            Order.objects.values('order_number').distinct().count(), 6,
            'order numbers must be unique',
        )

    def test_concurrent_orders_both_decrement_stock(self):
        """The old code read stock into memory, dropped its lock, then wrote —
        so one of two concurrent decrements was silently lost."""
        def sell_two():
            create_order_from_items(
                branch=self.branch,
                items=[{'product_id': str(self.p.id), 'name': 'Latte',
                        'price': '100.00', 'qty': 2}],
                payment_method='Cash',
                goods_total=Decimal('200.00'),
                paid_amount=Decimal('200.00'),
            )

        errors = run_concurrently([sell_two] * 5)

        self.assertEqual(errors, [], f'raised: {errors}')
        self.p.refresh_from_db()
        self.assertEqual(self.p.stock, 100 - (5 * 2), 'no decrement may be lost')


class MinimumStockTests(TestCase):
    """``Product.counter_stock``: the last units belong to the counter."""

    def setUp(self):
        make_shop()
        self.branch = make_branch()
        open_shift(self.branch)
        self.c = Client()

    def _item(self, product):
        return next((i for i in selforder.menu_for(self.branch)
                     if i['id'] == str(product.id)), None)

    def _draft(self, product, qty):
        return selforder.create_draft(
            self.branch, [{'product_id': str(product.id), 'qty': qty}])

    def _pay(self, draft):
        return selforder.start_payment(draft, 'qr', redirect_url='https://x/')

    def test_above_the_minimum_sells_only_down_to_it(self):
        item = self._item(make_product(self.branch, stock=5, counter_stock=3))
        self.assertFalse(item['counter_only'])
        self.assertEqual(item['stock'], 2)
        self.assertEqual(item['shelf'], 5)

    def test_at_or_below_the_minimum_is_counter_only(self):
        for stock in (3, 1):
            with self.subTest(stock=stock):
                item = self._item(make_product(self.branch, name=f'P{stock}', stock=stock, counter_stock=3))
                self.assertTrue(item['counter_only'])

    def test_sold_out_leaves_the_menu(self):
        for stock in (0, -1):
            with self.subTest(stock=stock):
                self.assertIsNone(self._item(
                    make_product(self.branch, name=f'P{stock}', stock=stock, counter_stock=3)))

    def test_no_minimum_keeps_nothing_back(self):
        item = self._item(make_product(self.branch, name='One', stock=1, counter_stock=0))
        self.assertFalse(item['counter_only'])
        self.assertEqual(item['stock'], 1)
        self.assertEqual(item['shelf'], 1)
        self.assertIsNone(self._item(make_product(self.branch, name='None', stock=0)))

    def test_each_product_keeps_its_own_number(self):
        five = self._item(make_product(self.branch, name='Five', stock=6, counter_stock=5))
        one = self._item(make_product(self.branch, name='One', stock=6, counter_stock=1))
        self.assertEqual((five['stock'], one['stock']), (1, 5))

    def test_a_new_product_keeps_three_by_default(self):
        cat = Category.objects.create(branch=self.branch, name='Cakes', color='#fff', order=1)
        p = Product.objects.create(branch=self.branch, category=cat, name='Cake', stock=3)
        self.assertEqual(p.counter_stock, 3)
        self.assertTrue(self._item(p)['counter_only'])

    def test_units_on_hold_count_against_the_minimum(self):
        p = make_product(self.branch, stock=5, counter_stock=3)
        with StubGateway():
            self._pay(self._draft(p, 2))
        self.assertTrue(self._item(p)['counter_only'])

    def test_payment_cannot_cross_the_minimum(self):
        p = make_product(self.branch, stock=5, counter_stock=3)
        with StubGateway() as gw:
            with self.assertRaisesRegex(selforder.SelfOrderError, 'at the counter'):
                self._pay(self._draft(p, 3))
            self._pay(self._draft(p, 2))
        self.assertEqual(len(gw.created_charges), 1)

    def test_payment_for_a_counter_only_product_points_to_the_counter(self):
        """A menu page opened before the stock dropped still offers it."""
        p = make_product(self.branch, stock=3, counter_stock=3)
        with StubGateway():
            with self.assertRaisesRegex(selforder.SelfOrderError, 'at the counter'):
                self._pay(self._draft(p, 1))

    def test_payment_for_a_sold_out_product_is_refused(self):
        p = make_product(self.branch, stock=0, counter_stock=3)
        with StubGateway():
            with self.assertRaisesRegex(selforder.SelfOrderError, 'sold out'):
                self._pay(self._draft(p, 1))

    def test_a_paid_draft_still_becomes_a_sale_below_the_minimum(self):
        """Stock fell after the customer paid: the money is taken, so it sells."""
        p = make_product(self.branch, stock=5, counter_stock=3)
        with StubGateway():
            draft = self._draft(p, 2)
            self._pay(draft)
        Product.objects.filter(pk=p.pk).update(stock=1)
        with StubGateway(paid=True):
            order = selforder.promote(SelfOrder.objects.get(pk=draft.pk))
        self.assertIsNotNone(order)
        p.refresh_from_db()
        self.assertEqual(p.stock, -1)

    def test_suggestions_skip_counter_only_products(self):
        latte = make_product(self.branch, name='Latte', counter_stock=3)
        make_product(self.branch, name='Croissant', price='60.00', stock=3, counter_stock=3)
        cookie = make_product(self.branch, name='Cookie', price='40.00', counter_stock=3)
        for name, score in (('croissant', 3), ('cookie', 2)):
            SuggestionRule.objects.create(
                branch=None, kind='pair', antecedent_key='latte', antecedent_size=1,
                consequent_name=name, lift=score, score=score, basket_count=20,
            )
        res = self.c.post(
            f'/order/{self.branch.id}/suggest/',
            data={'product_ids': [str(latte.id)]},
            content_type='application/json',
        )
        self.assertEqual([s['id'] for s in res.json()['suggestions']], [str(cookie.id)])


class PaymentDeadlineTests(TestCase):
    """A payment ends by timeout or cancel, gives the stock back, and stays shut."""

    def setUp(self):
        make_shop()
        self.branch = make_branch()
        open_shift(self.branch)
        self.p = make_product(self.branch, stock=2)
        self.c = Client()

    def _started(self, gw, method='qr', qty=2):
        draft = selforder.create_draft(
            self.branch, [{'product_id': str(self.p.id), 'qty': qty}])
        selforder.start_payment(draft, method, redirect_url='https://x/')
        return SelfOrder.objects.get(pk=draft.pk)

    def _lapse(self, draft):
        SelfOrder.objects.filter(pk=draft.pk).update(
            hold_expires_at=djtz.now() - timezone_timedelta(seconds=1))
        return SelfOrder.objects.get(pk=draft.pk)

    def _left(self):
        return selforder.held_quantities(self.branch).get(str(self.p.id), 0)

    def _cancel(self, draft):
        return self.c.post(f'/order/s/{draft.token}/cancel/').json()['status']

    def test_a_qr_expires_at_beam_before_the_hold_ends(self):
        with StubGateway() as gw:
            d = self._started(gw)
        self.assertEqual(
            d.hold_expires_at - gw.created_charges[0]['expires_at'],
            timezone_timedelta(minutes=selforder.HOLD_GRACE_MINUTES))

    def test_a_card_link_expires_at_beam_before_the_hold_ends(self):
        with StubGateway() as gw:
            d = self._started(gw, 'card')
        self.assertEqual(
            d.hold_expires_at - gw.created_links[0]['expires_at'],
            timezone_timedelta(minutes=selforder.HOLD_GRACE_MINUTES))

    def test_tapping_pay_holds_for_three_minutes(self):
        before = djtz.now()
        with StubGateway() as gw:
            d = self._started(gw)
        held_for = d.hold_expires_at - before
        self.assertGreaterEqual(held_for, timezone_timedelta(minutes=3))
        self.assertLess(held_for, timezone_timedelta(minutes=3, seconds=5))

    def test_the_pay_page_counts_down_what_is_left(self):
        draft = selforder.create_draft(
            self.branch, [{'product_id': str(self.p.id), 'qty': 1}])
        with StubGateway():
            res = self.c.post(f'/order/s/{draft.token}/pay/', {'method': 'qr'},
                              content_type='application/json').json()
            self.assertIn(res['seconds_left'], (179, 180))
            page = self.c.get(f'/order/s/{draft.token}/').content.decode()
        self.assertRegex(page, r'startTimer\(1[78]\d\)')
        self._lapse(SelfOrder.objects.get(pk=draft.pk))
        self.assertEqual(selforder.payment_seconds_left(
            SelfOrder.objects.get(pk=draft.pk)), 0)

    def test_a_timed_out_payment_gives_the_stock_back(self):
        with StubGateway() as gw:
            d = self._started(gw)
        self.assertEqual(self._left(), 2)
        self._lapse(d)
        self.assertEqual(self._left(), 0)

    def test_a_timed_out_payment_cannot_be_reopened(self):
        with StubGateway() as gw:
            d = self._lapse(self._started(gw))
            with self.assertRaisesRegex(selforder.SelfOrderError, 'has ended'):
                selforder.start_payment(d, 'qr', redirect_url='https://x/')
            res = self.c.get(f'/order/s/{d.token}/status/')
        self.assertEqual(res.json()['status'], 'expired')

    def test_coming_back_after_it_ended_shows_no_qr(self):
        with StubGateway() as gw:
            d = self._lapse(self._started(gw))
            self.assertNotContains(self.c.get(f'/order/s/{d.token}/'), d.qr_image_cache)

    def test_coming_back_in_time_shows_the_same_qr(self):
        """The customer may be back from a banking app, mid-payment."""
        with StubGateway() as gw:
            d = self._started(gw)
            self.assertContains(self.c.get(f'/order/s/{d.token}/'), d.qr_image_cache)

    def test_cancel_gives_the_stock_back_at_once(self):
        with StubGateway() as gw:
            d = self._started(gw)
            self.assertEqual(self._cancel(d), 'expired')
        self.assertEqual(self._left(), 0)

    def test_a_cancelled_payment_cannot_be_reopened(self):
        with StubGateway() as gw:
            d = self._started(gw)
            self._cancel(d)
            d.refresh_from_db()
            with self.assertRaisesRegex(selforder.SelfOrderError, 'has ended'):
                selforder.start_payment(d, 'qr', redirect_url='https://x/')

    def test_cancel_disables_a_card_link(self):
        with StubGateway() as gw:
            d = self._started(gw, 'card')
            self._cancel(d)
        self.assertEqual(gw.disabled_links, [d.beam_link_id])

    def test_cancel_works_when_beam_will_not_disable_the_link(self):
        with StubGateway() as gw:
            gw.disable_error = gateways.GatewayError('down', 502)
            d = self._started(gw, 'card')
            self.assertEqual(self._cancel(d), 'expired')
        self.assertEqual(self._left(), 0)

    def _paid_at(self, draft, seconds):
        """Beam's payment time, relative to when the hold ended."""
        moment = draft.hold_expires_at + timezone_timedelta(seconds=seconds)
        return moment.strftime('%Y-%m-%dT%H:%M:%S.%fZ')

    def test_money_arriving_after_cancel_is_not_a_sale(self):
        """A charge cannot be cancelled at Beam, so a saved QR can still be paid."""
        with StubGateway() as gw:
            d = self._started(gw)
            self._cancel(d)
        d.refresh_from_db()
        self.assertEqual(d.status, 'pending')
        with StubGateway(paid=True, paid_at=self._paid_at(d, 60)):
            res = self.c.get(f'/order/s/{d.token}/status/')
        self.assertEqual(res.json()['status'], 'late_paid')
        d.refresh_from_db()
        self.assertEqual(d.status, 'late_paid')
        self.assertEqual(Order.objects.count(), 0)
        self.p.refresh_from_db()
        self.assertEqual(self.p.stock, 2)

    def test_money_arriving_after_a_timeout_is_not_a_sale(self):
        with StubGateway() as gw:
            d = self._lapse(self._started(gw))
        with StubGateway(paid=True, paid_at=self._paid_at(d, 60)):
            self.assertIsNone(selforder.promote(d))
        self.assertEqual(Order.objects.count(), 0)

    def test_paid_in_time_but_confirmed_late_is_a_sale(self):
        """The sweep runs after the hold ended, on a payment made inside it."""
        with StubGateway() as gw:
            d = self._lapse(self._started(gw))
        with StubGateway(paid=True, paid_at=self._paid_at(d, -30)):
            self.assertIsNotNone(selforder.promote(d))
        self.assertEqual(Order.objects.count(), 1)

    def test_no_payment_time_from_beam_counts_as_late(self):
        with StubGateway() as gw:
            d = self._lapse(self._started(gw))
        with StubGateway(paid=True):
            self.assertIsNone(selforder.promote(d))
        d.refresh_from_db()
        self.assertEqual(d.status, 'late_paid')

    def test_a_card_link_paid_after_the_hold_is_still_a_sale(self):
        """Beam stops an expired link being paid, so this money was on time."""
        with StubGateway() as gw:
            d = self._lapse(self._started(gw, 'card'))
        with StubGateway(paid=True):
            self.assertIsNotNone(selforder.promote(d))
        self.assertEqual(Order.objects.count(), 1)

    def test_a_late_payment_goes_to_refund_due_without_a_chat_alert(self):
        with StubGateway() as gw:
            d = self._lapse(self._started(gw))
        with patch('bravepos.seatalk.send_group_text') as send, \
                patch('bravepos.seatalk.send_group_text_async') as send_async, \
                StubGateway(paid=True, paid_at=self._paid_at(d, 60)):
            selforder.promote(d)
            selforder.promote(SelfOrder.objects.get(pk=d.pk))
        send.assert_not_called()
        send_async.assert_not_called()
        self.assertEqual([x.pk for x in selforder.refund_due(self.branch)], [d.pk])

    def test_a_late_payment_tells_the_customer_about_the_refund(self):
        with StubGateway() as gw:
            d = self._started(gw)
        SelfOrder.objects.filter(pk=d.pk).update(status='late_paid')
        with StubGateway() as gw:
            self.assertContains(self.c.get(f'/order/s/{d.token}/'), f'SELF-{d.token[:12]}')
            self.assertEqual(
                self.c.get(f'/order/s/{d.token}/status/').json()['status'], 'late_paid')

    def test_cancelling_a_paid_order_reports_it_as_paid(self):
        with StubGateway() as gw:
            d = self._started(gw)
        with StubGateway(paid=True):
            self.assertEqual(self._cancel(d), 'paid')
        d.refresh_from_db()
        self.assertEqual(d.status, 'paid')
        self.assertEqual(Order.objects.count(), 1)

    def test_cancel_needs_a_post(self):
        with StubGateway() as gw:
            d = self._started(gw)
            self.assertEqual(self.c.get(f'/order/s/{d.token}/cancel/').status_code, 405)
        self.assertEqual(self._left(), 2)


class BeamExpiryPayloadTests(TestCase):
    """What is sent to Beam.  Without a deadline the till's calls are unchanged."""

    def setUp(self):
        make_shop()
        self.moment = djtz.now().replace(microsecond=0)

    def _sent(self, fn, **kw):
        reply = {'chargeId': 'c', 'paymentLinkId': 'l', 'id': 'l', 'url': 'https://x/'}
        with patch('bravepos.gateways._beam_request', return_value=reply) as req:
            fn(**kw)
        return req.call_args.kwargs['json']

    def test_qr_carries_the_expiry_in_utc(self):
        body = self._sent(gateways.beam_create_promptpay_charge, amount=Decimal('10'),
                          reference_id='R', expires_at=self.moment)
        self.assertEqual(body['paymentMethod']['qrPromptPay']['expiryTime'],
                         self.moment.strftime('%Y-%m-%dT%H:%M:%SZ'))

    def test_card_link_carries_the_expiry(self):
        body = self._sent(gateways.beam_create_card_link, goods_total=Decimal('10'),
                          reference_id='R', expires_at=self.moment)
        self.assertEqual(body['expiresAt'], self.moment.strftime('%Y-%m-%dT%H:%M:%SZ'))

    def test_disabling_a_link_accepts_beams_202(self):
        client = patch('bravepos.gateways.httpx.Client').start()
        self.addCleanup(patch.stopall)
        resp = client.return_value.__enter__.return_value.request.return_value
        resp.status_code = 202
        resp.json.return_value = {'code': 202, 'message': 'disabled'}
        gateways.beam_disable_link('lnk')

    def test_the_tills_calls_are_unchanged(self):
        qr = self._sent(gateways.beam_create_promptpay_charge, amount=Decimal('10'),
                        reference_id='R')
        link = self._sent(gateways.beam_create_card_link, goods_total=Decimal('10'),
                          reference_id='R')
        self.assertEqual(qr['paymentMethod']['qrPromptPay'], {})
        self.assertNotIn('expiresAt', link)
