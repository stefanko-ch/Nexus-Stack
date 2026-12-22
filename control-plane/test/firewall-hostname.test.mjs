// The Firewall page shows the hostname an outside client connects to, built
// as `<dnsRecord><separator><domain>`. On a class stack the separator is a
// hyphen, and a dotted name there has no DNS record (#1054).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { onRequestGet } from '../functions/api/firewall.js';
import { _resetJwksCache } from '../functions/api/_utils/access-jwt.js';
import { makeKeypair, signToken, jwksFetch, requestWithToken } from './helpers.mjs';

const ENV = {
  ADMIN_EMAIL: 'admin@example.com',
  ACCESS_TEAM_DOMAIN: 'testteam',
  ACCESS_AUD: 'test-aud',
  DOMAIN: 'user1.example.com',
  NEXUS_DB: { prepare: () => ({ all: async () => ({ results: [] }) }) },
};

async function separatorFor(env) {
  const { privateKey, jwk, kid } = await makeKeypair();
  const original = globalThis.fetch;
  globalThis.fetch = jwksFetch([jwk]);
  _resetJwksCache();
  try {
    const token = await signToken({ privateKey, kid });
    const response = await onRequestGet({
      env: { ...ENV, ...env },
      request: requestWithToken(token, 'https://control.example.com/api/firewall'),
    });
    assert.equal(response.status, 200);
    return (await response.json()).subdomainSeparator;
  } finally {
    globalThis.fetch = original;
    _resetJwksCache();
  }
}

test('a class stack reports its hyphen', async () => {
  assert.equal(await separatorFor({ SUBDOMAIN_SEPARATOR: '-' }), '-');
});

test('anything else is the default dot', async () => {
  assert.equal(await separatorFor({}), '.');
  assert.equal(await separatorFor({ SUBDOMAIN_SEPARATOR: '<b>' }), '.');
});
