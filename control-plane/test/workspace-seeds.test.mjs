// Which examples the workspace gets (#932). The stored value is what
// .github/scripts/read-seed-groups.sh reads at spin-up; its side is tested in
// tests/unit/test_seed_choice.py.

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { onRequestGet, onRequestPost } from '../functions/api/workspace-seeds.js';
import { _resetJwksCache } from '../functions/api/_utils/access-jwt.js';
import { makeKeypair, signToken, jwksFetch } from './helpers.mjs';

const ORIGIN = 'https://control.example.com';

/** A D1 stand-in for the `config` table. */
function fakeDb() {
  const rows = new Map();
  return {
    rows,
    prepare(sql) {
      return {
        bind(...args) {
          return {
            async first() {
              if (rows.broken) throw new Error('D1 down');
              return rows.has(args[0]) ? { value: rows.get(args[0]) } : null;
            },
            async run() {
              if (rows.broken) throw new Error('D1 down');
              if (/INSERT OR REPLACE INTO config/.test(sql)) rows.set(args[0], args[1]);
              return {};
            },
          };
        },
        async run() { return {}; },
      };
    },
  };
}

const ENV = {
  ADMIN_EMAIL: 'admin@example.com',
  USER_EMAIL: 'student@example.com',
  ACCESS_TEAM_DOMAIN: 'testteam',
  ACCESS_AUD: 'test-aud',
};

async function get(email, db) {
  const { privateKey, jwk, kid } = await makeKeypair();
  const original = globalThis.fetch;
  globalThis.fetch = jwksFetch([jwk]);
  _resetJwksCache();
  try {
    const token = await signToken({ privateKey, kid, payload: { email } });
    const request = new Request(`${ORIGIN}/api/workspace-seeds`, {
      headers: { 'Cf-Access-Jwt-Assertion': token },
    });
    return await onRequestGet({ env: { ...ENV, NEXUS_DB: db }, request });
  } finally {
    globalThis.fetch = original;
    _resetJwksCache();
  }
}

async function post(email, payload, db) {
  const { privateKey, jwk, kid } = await makeKeypair();
  const original = globalThis.fetch;
  globalThis.fetch = jwksFetch([jwk]);
  _resetJwksCache();
  try {
    const token = await signToken({ privateKey, kid, payload: { email } });
    const request = new Request(`${ORIGIN}/api/workspace-seeds`, {
      method: 'POST',
      headers: {
        'Cf-Access-Jwt-Assertion': token,
        'Content-Type': 'application/json',
        Origin: ORIGIN,
      },
      body: JSON.stringify(payload),
    });
    const env = {
      ADMIN_EMAIL: 'admin@example.com',
      USER_EMAIL: 'student@example.com',
      ACCESS_TEAM_DOMAIN: 'testteam',
      ACCESS_AUD: 'test-aud',
      NEXUS_DB: db,
    };
    return await onRequestPost({ env, request });
  } finally {
    globalThis.fetch = original;
    _resetJwksCache();
  }
}

const read = async (response) => ({ status: response.status, body: await response.json() });

test('a setting never saved is all', async () => {
  const { status, body } = await read(await get('admin@example.com', fakeDb()));
  assert.equal(status, 200);
  assert.deepEqual(body, { success: true, mode: 'all', groups: [] });
});

test('each choice is stored as one value and read back', async () => {
  const db = fakeDb();
  for (const [payload, stored, groups] of [
    [{ mode: 'none' }, 'none', []],
    [{ mode: 'selected', groups: ['marimo', 'kestra', 'marimo'] }, 'kestra,marimo', ['kestra', 'marimo']],
    [{ mode: 'all', groups: ['kestra'] }, 'all', []],
  ]) {
    const saved = await read(await post('student@example.com', payload, db));
    assert.equal(saved.status, 200);
    assert.equal(db.rows.get('seed_groups'), stored);
    const { body } = await read(await get('student@example.com', db));
    assert.deepEqual(body, { success: true, mode: payload.mode, groups });
    assert.deepEqual(saved.body, body);
  }
});

test('an unusable choice is refused and nothing is stored', async () => {
  const db = fakeDb();
  for (const payload of [
    {},
    null,
    { mode: 'some' },
    { mode: 'selected' },
    { mode: 'selected', groups: [] },
    { mode: 'selected', groups: 'kestra' },
    { mode: 'selected', groups: ['a,b'] },
    { mode: 'selected', groups: ['../x'] },
    { mode: 'selected', groups: ['a\nb'] },
    { mode: 'selected', groups: ['none'] },
    { mode: 'selected', groups: [1] },
    { mode: 'selected', groups: Array.from({ length: 51 }, (_, i) => `g${i}`) },
  ]) {
    const { status } = await read(await post('admin@example.com', payload, db));
    assert.equal(status, 400, JSON.stringify(payload));
  }
  assert.equal(db.rows.has('seed_groups'), false);
});

test('a guest may neither read nor change it', async () => {
  const db = fakeDb();
  assert.equal((await get('guest@example.com', db)).status, 403);
  assert.equal((await post('guest@example.com', { mode: 'none' }, db)).status, 403);
  assert.equal(db.rows.has('seed_groups'), false);
});

test('a database error is an error, not the default', async () => {
  const db = fakeDb();
  db.rows.broken = true;
  assert.equal((await get('admin@example.com', db)).status, 500);
  assert.equal((await post('admin@example.com', { mode: 'none' }, db)).status, 500);
});
