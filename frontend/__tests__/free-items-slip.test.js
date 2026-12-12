const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

// Free items on the customer slip (dry ice). Only where the discount feed says
// free_on_slip: everywhere else the slip must print exactly as before, so the
// free lines stay off it. A free item prints "ฟรี" for its amount and is not
// counted in "จำนวน N ชิ้น", which is what the customer paid for.

const read = (p) => fs.readFileSync(path.join(__dirname, '..', p), 'utf8');

test('the slip prints ฟรี for a free item and does not count it', () => {
  const receipt = read('components/ReceiptImage.tsx');
  assert.match(receipt, /it\.free \? lbl\("ฟรี", "Free"\) : thb\(lineTotal\)/);
  assert.match(receipt, /it\.addon \|\| it\.free \? 0 : Number\(it\.qty\)/);
});

test('the till adds free items to the customer slip only with free_on_slip', () => {
  const pos = read('app/pos.tsx');
  assert.match(pos, /discount-types\?v=4/);
  assert.match(pos, /setFreeOnSlip\(body\?\.free_on_slip === true\)/);
  assert.match(pos, /const freeSlip = freeOnSlip\s*\?/);
  assert.match(pos, /items: \[\.\.\.cart\.filter\(\(c\) => !isFreeLine\(c\)\)\.flatMap\(slipLines\), \.\.\.freeSlip\]/);
});

test('a reprint lists the free items the server sends', () => {
  const admin = read('app/admin.tsx');
  assert.match(admin, /\(order\.free_items \|\| \[\]\)\.map\(\(f\) => \(\{ name: f\.name, qty: f\.qty, price: 0, free: true \}\)\)/);
});
