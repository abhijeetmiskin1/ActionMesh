'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const { acceptanceIdentity } = require('./acceptance_identity');

const ID = '01234567-89ab-cdef-0123-456789abcdef';

test('acceptance identity accepts the matching argv nonce or child environment nonce', () => {
  assert.equal(acceptanceIdentity([`--actionmesh-acceptance-id=${ID}`], {}), ID);
  assert.equal(acceptanceIdentity([], { ACTIONMESH_ACCEPTANCE_ID: ID }), ID);
});

test('acceptance identity rejects duplicate, malformed, and conflicting nonces', () => {
  assert.throws(() => acceptanceIdentity([
    `--actionmesh-acceptance-id=${ID}`,
    `--actionmesh-acceptance-id=${ID}`,
  ], {}), /duplicate/);
  assert.throws(() => acceptanceIdentity([], { ACTIONMESH_ACCEPTANCE_ID: 'bad' }), /invalid/);
  assert.throws(() => acceptanceIdentity(
    [`--actionmesh-acceptance-id=${ID}`],
    { ACTIONMESH_ACCEPTANCE_ID: 'fedcba98-7654-3210-fedc-ba9876543210' },
  ), /do not match/);
});
