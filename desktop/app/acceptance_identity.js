'use strict';

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function acceptanceIdentity(argv, env = process.env) {
  const values = (Array.isArray(argv) ? argv : [])
    .filter((arg) => arg.startsWith('--actionmesh-acceptance-id='))
    .map((arg) => arg.slice('--actionmesh-acceptance-id='.length));
  if (values.length > 1) throw new Error('duplicate acceptance identity arguments');
  const argumentValue = values[0] || '';
  const environmentValue = typeof env.ACTIONMESH_ACCEPTANCE_ID === 'string'
    ? env.ACTIONMESH_ACCEPTANCE_ID : '';
  if (argumentValue && environmentValue && argumentValue !== environmentValue) {
    throw new Error('acceptance identity argument and environment do not match');
  }
  const identity = argumentValue || environmentValue;
  if (identity && !UUID.test(identity)) throw new Error('acceptance identity is invalid');
  return identity;
}

module.exports = { acceptanceIdentity };
