const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

// A CRM reward on the bill (lib/crmReward): what it takes off, and how that
// is written onto the lines. Imports the real TypeScript: Node 22 strips the
// types.
const load = () => import(path.join(__dirname, '..', 'lib', 'crmReward.ts'));
const sum = (xs) => Math.round(xs.reduce((s, x) => s + x, 0) * 100) / 100;

test('a fixed reward takes its baht off, never more than the bill', async () => {
  const { rewardDiscount } = await load();
  const r = { kind: 'fixed', discount_value: 100 };
  assert.equal(rewardDiscount(r, 350), 100);
  assert.equal(rewardDiscount(r, 80), 80);
  assert.equal(rewardDiscount(r, 0), 0);
});

test('a percent reward takes its share, up to its cap', async () => {
  const { rewardDiscount } = await load();
  assert.equal(rewardDiscount({ kind: 'percent', discount_value: 10 }, 455), 45.5);
  assert.equal(rewardDiscount({ kind: 'percent', discount_value: 10, max_discount_amount: 30 }, 455), 30);
  // A cap of nothing is no cap, not a zero cap.
  assert.equal(rewardDiscount({ kind: 'percent', discount_value: 10, max_discount_amount: null }, 455), 45.5);
  assert.equal(rewardDiscount({ kind: 'percent', discount_value: 150 }, 200), 200);
});

test('free-item, unknown and valueless rewards take nothing off', async () => {
  const { rewardDiscount } = await load();
  assert.equal(rewardDiscount({ kind: 'free', discount_value: null }, 500), 0);
  assert.equal(rewardDiscount({ kind: 'other', discount_value: 50 }, 500), 0);
  assert.equal(rewardDiscount({ discount_value: 50 }, 500), 0); // older backend
  assert.equal(rewardDiscount({ kind: 'fixed', discount_value: null }, 500), 0);
  assert.equal(rewardDiscount(null, 500), 0);
});

test('a reward is spread over the lines in proportion and adds up exactly', async () => {
  const { spreadDiscount } = await load();
  const shares = spreadDiscount([90, 120, 45], 100);
  assert.equal(sum(shares), 100);
  assert.deepEqual(shares, [35.29, 47.06, 17.65]);
  for (const s of spreadDiscount([33.33, 33.33, 33.34], 10)) assert.ok(s >= 0);
  assert.equal(sum(spreadDiscount([33.33, 33.33, 33.34], 10)), 10);
});

test('no line is taken below zero, and an empty bill takes nothing', async () => {
  const { spreadDiscount } = await load();
  const grosses = [10, 0.01, 5];
  const shares = spreadDiscount(grosses, 500);
  shares.forEach((s, i) => assert.ok(s <= grosses[i] && s >= 0));
  assert.equal(sum(shares), 15.01);
  assert.deepEqual(spreadDiscount([], 100), []);
  assert.deepEqual(spreadDiscount([0, 0], 100), [0, 0]);
  assert.deepEqual(spreadDiscount([50, 50], 0), [0, 0]);
});

test('a minimum is met by the bill before the reward comes off', async () => {
  const { meetsMinimum } = await load();
  const r = { min_order_amount: 500 };
  assert.ok(meetsMinimum(r, 550)); // pays ฿450 after "฿100 off" — still qualifies
  assert.ok(meetsMinimum(r, 500));
  assert.ok(!meetsMinimum(r, 499.99));
  assert.ok(meetsMinimum({ min_order_amount: null }, 0));
});
