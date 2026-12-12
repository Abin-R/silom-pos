const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

async function lib() {
  return import(path.join(__dirname, '..', 'lib', 'stockUnits.ts'));
}

const UNITS = [{ unit_id: 'kg', unit: 'KG', factor: 4 }, { unit_id: 'box', unit: 'BOX', factor: 20 }];

test('unit chip cycles own unit → each buying unit → own unit', async () => {
  const { nextUnitId, unitFactor } = await lib();
  assert.equal(nextUnitId(UNITS, ''), 'kg');
  assert.equal(nextUnitId(UNITS, 'kg'), 'box');
  assert.equal(nextUnitId(UNITS, 'box'), '');
  assert.equal(nextUnitId([], ''), '');
  assert.equal(unitFactor(UNITS, 'kg'), 4);
  assert.equal(unitFactor(UNITS, ''), 0);
  assert.equal(unitFactor(UNITS, 'gone'), 0);
});

test('buying units take whole packages only', async () => {
  const { isWholePackages, wholeQty } = await lib();
  for (const ok of ['1', '2', '12', '3.0']) assert.equal(isWholePackages(ok), true, ok);
  for (const bad of ['0', '1.5', '', '.', '-1', 'abc']) assert.equal(isWholePackages(bad), false, bad);
  assert.equal(wholeQty('2.5'), '2');
  assert.equal(wholeQty('0'), '0');
});

test('price follows the unit and the labels read as typed', async () => {
  const { rescalePrice, convertedLabel, entryText } = await lib();
  assert.equal(rescalePrice('50', 0, 4), '200');
  assert.equal(rescalePrice('200', 4, 0), '50');
  assert.equal(rescalePrice('10', 0, 3), '30');
  assert.equal(convertedLabel('2', 4, 'Piece'), '= 8 Piece');
  assert.equal(entryText('KG', '2.00', '8.00', 'Piece'), '2 KG (= 8 Piece)');
  assert.equal(entryText('KG', 2, 8), '2 KG (= 8)');
  assert.equal(entryText('', 2, 8, 'Piece'), '');
});

test('a count may be 0 but stays whole, and a saved unit name finds its id', async () => {
  const { isWholeCount, unitIdByName } = await lib();
  for (const ok of ['0', '3', '12', '3.0']) assert.equal(isWholeCount(ok), true, ok);
  for (const bad of ['1.5', '', '.', '-1', 'abc']) assert.equal(isWholeCount(bad), false, bad);
  assert.equal(unitIdByName(UNITS, 'KG'), 'kg');
  assert.equal(unitIdByName(UNITS, 'Bag'), '');
  assert.equal(unitIdByName(UNITS, ''), '');
  assert.equal(unitIdByName(undefined, 'KG'), '');
});
