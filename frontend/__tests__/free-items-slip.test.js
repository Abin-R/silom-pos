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

// Automatic free items (dry ice) are asked about when the product goes in the
// cart, not at checkout; No is remembered on the line as `auto_off`.
test('the till asks about an automatic free item when it is added, not at checkout', () => {
  const pos = read('app/pos.tsx');
  assert.match(pos, /tr\("pos\.auto_free_ask_title", \{ name: free\.name \}\)/);
  assert.match(pos, /autoAnswers\(l, \[presetId\], yes \? \[\] : \[presetId\]\)/);
  const startPayment = pos.slice(pos.indexOf('const startPayment'), pos.indexOf('const handlePaySuccess'));
  assert.doesNotMatch(startPayment, /\.auto\b|confirmDialog/);
  // A parked order comes back answered; the till-only keys stay off the order.
  assert.match(pos, /items\.map\(\(i\) => \(isFreeLine\(i\) \? i : \{ \.\.\.i, \.\.\.autoAnswers\(i, autoIds, i\.auto_off \|\| \[\]\) \}\)\)/);
  assert.match(pos, /billLines\.map\(\(\{ free_pick, auto_off, auto_asked, \.\.\.i \}, k\)/);
  // The item popup's toggle is saved with the rest of the edit.
  assert.match(pos, /onSave\(item\.product_id, qty, discAmount, choice, \{\s*off: autoOff,/);
  for (const f of ['lib/locales/en.ts', 'lib/locales/th.ts']) {
    const loc = read(f);
    for (const k of ['auto_free_ask_title', 'auto_free_ask', 'auto_free_no', 'auto_free_yes', 'auto_free_on', 'auto_free_off', 'auto_free_change']) {
      assert.match(loc, new RegExp(`\\b${k}: "`), `${f} ${k}`);
    }
    assert.doesNotMatch(loc, /auto_free_(proceed|pack|line|title):/, f);
  }
});
