const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

// lib/addOns: line keys, money and the order payload for add-ons, plus the
// one change they need in lib/discountRules — a combination matches a product
// that sits on two lines because they carry different add-ons.  Imports the
// real TypeScript: Node 22 strips the types.
const load = (f) => import(path.join(__dirname, '..', 'lib', f));

const sign = { add_on_id: 'a-sign', name: 'Congrats sign', price: 50, qty: 1 };
const card = { add_on_id: 'a-card', name: 'Postcard', price: 30, qty: 2 };

test('a line is keyed by product and picks, in any order', async () => {
  const a = await load('addOns.ts');
  assert.equal(a.lineKey('cake', []), 'cake');
  assert.equal(a.lineKey('cake', [{ ...sign, qty: 0 }]), 'cake');
  assert.equal(a.lineKey('cake', [sign, card]), a.lineKey('cake', [card, sign]));
  assert.notEqual(a.lineKey('cake', [sign]), a.lineKey('cake', [card]));
});

test('line gross includes add-ons per unit', async () => {
  const a = await load('addOns.ts');
  const line = { product_id: 'k', price: 450, qty: 2, add_ons: [sign, card] };
  assert.equal(a.addOnUnit(line), 110);
  assert.equal(a.lineGross(line), 1120);
  assert.equal(a.lineGross({ price: 60, qty: 3 }), 180);
});

test('order item goes back to the real product', async () => {
  const a = await load('addOns.ts');
  const key = a.lineKey('cake', [sign]);
  const item = a.toOrderItem({
    product_id: key, base_product_id: 'cake', name: 'Cake', price: 450, qty: 1, add_ons: [sign],
  });
  assert.equal(item.product_id, 'cake');
  assert.equal(item.base_product_id, undefined);
  assert.deepEqual(item.add_ons, [{ add_on_id: 'a-sign', name: 'Congrats sign', price: 50, qty: 1 }]);
  const plain = a.toOrderItem({ product_id: 'cookie', name: 'Cookie', price: 60, qty: 1 });
  assert.equal('add_ons' in plain, false);
});

test('slip lines carry the whole line qty', async () => {
  const a = await load('addOns.ts');
  assert.deepEqual(a.addOnSlipLines({ qty: 3, add_ons: [card] }), [
    { name: 'Postcard', qty: 6, price: 30, addon: true },
  ]);
});

test('min and max picks', async () => {
  const a = await load('addOns.ts');
  const cat = {
    id: 'c', name: 'Postcards', min_select: 1, max_select: 2, product_ids: ['cake'],
    add_ons: [{ id: 'a-card', name: 'Postcard', price: 30 }, { id: 'a-x', name: 'X', price: 0 }],
  };
  assert.equal(a.unmetCategory([cat], []).name, 'Postcards');
  assert.equal(a.unmetCategory([cat], [{ ...card, qty: 1 }]), undefined);
  assert.equal(a.canAddIn(cat, [{ ...card, qty: 1 }]), true);
  assert.equal(a.canAddIn(cat, [card]), false);
  assert.equal(a.pickedIn(cat, [card, sign]), 2);
});

test('feed parses decimal strings and maps products', async () => {
  const a = await load('addOns.ts');
  const cats = a.parseAddOnFeed({ add_on_categories: [{
    id: 1, name: 'Signs', min_select: 0, max_select: 0,
    add_ons: [{ id: 's', name: 'Sign', price: '50.00' }], product_ids: ['cake', 'tart'],
  }] });
  assert.equal(cats[0].add_ons[0].price, 50);
  assert.equal(a.categoriesByProduct(cats).get('tart')[0].name, 'Signs');
  assert.deepEqual(a.parseAddOnFeed(null), []);
});

test('a combination counts one product across lines with different add-ons', async () => {
  const a = await load('addOns.ts');
  const rules = await load('discountRules.ts');
  const combo = {
    id: 'combo', name: '2 cakes', kind: 'fixed', value: 100, applies_to: 'combo', match: 'all',
    product_ids: [], conditions: [{ product_ids: ['cake'], min_qty: 2 }],
  };
  const lines = [
    { product_id: a.lineKey('cake', [sign]), base_product_id: 'cake', add_ons: [sign],
      name: 'Cake', price: 450, qty: 1, discount_type_id: 'combo' },
    { product_id: a.lineKey('cake', [card]), base_product_id: 'cake', add_ons: [card],
      name: 'Cake', price: 450, qty: 1 },
  ];
  const { perLine, sets } = rules.matchCombo(lines, combo);
  assert.equal(sets, 1);
  assert.equal([...perLine.values()].reduce((s, v) => s + v, 0), 100);
  // Add-ons count toward a minimum order.
  assert.equal(rules.billBeforeDiscounts(lines), 450 + 50 + 450 + 60);
});
