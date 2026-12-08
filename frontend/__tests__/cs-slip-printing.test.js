const test = require('node:test');
const assert = require('node:assert/strict');

// A CS kitchen slip must never be dropped by the print queue as a copy of an
// earlier slip for the same order.
//
// Mirrors of csSlipJobKey (lib/useCsSlipPrinting.tsx) and the queue's
// duplicate check (lib/printerQueue.ts enqueue), mirrored rather than imported
// because there is no TS transform in this test setup.  Keep them in step.
function csSlipJobKey(slip, at) {
  return `${slip.reference}-${slip.kind}-${at}`;
}
function isDuplicate(jobs, order) {
  const docType = (o) => o.doc_type ?? 'abbreviated';
  return jobs.some((j) => j.order.order_number === order.order_number && docType(j.order) === docType(order));
}

const slip = { reference: 'CS000123', kind: 'new' };

test('a reprint is not a duplicate of the first slip still queued', () => {
  const first = { order_number: csSlipJobKey(slip, 1000), doc_type: 'cs_slip' };
  const reprint = { order_number: csSlipJobKey({ ...slip, kind: 'reprint' }, 2000), doc_type: 'cs_slip' };
  assert.equal(isDuplicate([{ order: first }], reprint), false);
});

test('a second reprint of the same order is not dropped either', () => {
  const a = { order_number: csSlipJobKey({ ...slip, kind: 'reprint' }, 2000), doc_type: 'cs_slip' };
  const b = { order_number: csSlipJobKey({ ...slip, kind: 'reprint' }, 3000), doc_type: 'cs_slip' };
  assert.equal(isDuplicate([{ order: a }], b), false);
});

test('a cancelled slip is not a duplicate of the order it cancels', () => {
  const first = { order_number: csSlipJobKey(slip, 1000), doc_type: 'cs_slip' };
  const cancelled = { order_number: csSlipJobKey({ ...slip, kind: 'cancelled' }, 1000), doc_type: 'cs_slip' };
  assert.equal(isDuplicate([{ order: first }], cancelled), false);
});
