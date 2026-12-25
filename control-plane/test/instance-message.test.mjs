// The message a stack shows on every page (#1046): everyone reads it, only
// the admin writes it.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

import {
  MAX_MESSAGE_LENGTH,
  onRequestGet,
  onRequestPost,
} from '../functions/api/instance-message.js';
import { _resetJwksCache } from '../functions/api/_utils/access-jwt.js';
import { makeKeypair, signToken, jwksFetch } from './helpers.mjs';

const ORIGIN = 'https://control.example.com';
const ADMIN = 'admin@example.com';
const USER = 'user@example.com';
const GUEST = 'guest@example.com';

/** A D1 stand-in for the `config` table. `broken` fails every config call. */
function fakeDb({ broken = false } = {}) {
  const rows = new Map();
  return {
    rows,
    prepare(sql) {
      const config = /\bconfig\b/.test(sql);
      return {
        bind(...args) {
          return {
            async first() {
              if (broken && config) throw new Error('D1 is down');
              return rows.has(args[0]) ? { value: rows.get(args[0]) } : null;
            },
            async run() {
              if (broken && config) throw new Error('D1 is down');
              if (/^INSERT OR REPLACE INTO config/.test(sql)) rows.set(args[0], args[1]);
              if (/^DELETE FROM config/.test(sql)) rows.delete(args[0]);
              return {};
            },
          };
        },
        async run() { return {}; },
      };
    },
  };
}

async function call(handler, email, db, { body, origin = ORIGIN } = {}) {
  const { privateKey, jwk, kid } = await makeKeypair();
  const original = globalThis.fetch;
  globalThis.fetch = jwksFetch([jwk]);
  _resetJwksCache();
  try {
    const token = await signToken({ privateKey, kid, payload: { email } });
    const request = new Request(`${ORIGIN}/api/instance-message`, {
      method: body === undefined ? 'GET' : 'POST',
      headers: {
        'Cf-Access-Jwt-Assertion': token,
        ...(body === undefined ? {} : { 'Content-Type': 'application/json', Origin: origin }),
      },
      body,
    });
    const env = {
      ADMIN_EMAIL: ADMIN,
      USER_EMAIL: USER,
      ACCESS_TEAM_DOMAIN: 'testteam',
      ACCESS_AUD: 'test-aud',
      NEXUS_DB: db,
    };
    return await handler({ env, request });
  } finally {
    globalThis.fetch = original;
    _resetJwksCache();
  }
}

const get = (email, db) => call(onRequestGet, email, db);
const post = (email, message, db, options) =>
  call(onRequestPost, email, db, { body: JSON.stringify({ message }), ...options });

test('a stack without a message reports an empty one', async () => {
  const response = await get(USER, fakeDb());
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { success: true, message: '', canEdit: false });
});

test('every role reads what the admin set, and only the admin may edit it', async () => {
  const db = fakeDb();
  const message = 'This stack is available until 01.03.2027.';
  assert.equal((await post(ADMIN, message, db)).status, 200);

  for (const [email, canEdit] of [[ADMIN, true], [USER, false], [GUEST, false]]) {
    const body = await (await get(email, db)).json();
    assert.equal(body.message, message, email);
    assert.equal(body.canEdit, canEdit, email);
  }
});

test('neither the user nor a guest can change it', async () => {
  const db = fakeDb();
  await post(ADMIN, 'from the operator', db);
  for (const email of [USER, GUEST]) {
    assert.equal((await post(email, 'mine', db)).status, 403, email);
    assert.equal((await post(email, '', db)).status, 403, email);
  }
  assert.equal(db.rows.get('instance_message'), 'from the operator');
});

test('a request from another site is refused, even with the admin session', async () => {
  const db = fakeDb();
  const response = await post(ADMIN, 'x', db, { origin: 'https://evil.example' });
  assert.equal(response.status, 403);
  assert.equal(db.rows.size, 0);
});

test('an empty message removes the row, so the built-in default shows again', async () => {
  const db = fakeDb();
  await post(ADMIN, 'something', db);
  const response = await post(ADMIN, '  \n ', db);
  assert.equal(response.status, 200);
  assert.equal(db.rows.has('instance_message'), false);
});

test('markup is stored as it was typed; escaping is the page\'s job', async () => {
  const db = fakeDb();
  const message = '<script>alert(1)</script>';
  await post(ADMIN, message, db);
  assert.equal((await (await get(USER, db)).json()).message, message);
});

test('the length limit holds, and a refused message changes nothing', async () => {
  const db = fakeDb();
  assert.equal((await post(ADMIN, 'x'.repeat(MAX_MESSAGE_LENGTH), db)).status, 200);
  const response = await post(ADMIN, 'y'.repeat(MAX_MESSAGE_LENGTH + 1), db);
  assert.equal(response.status, 400);
  assert.match((await response.json()).error, /301 characters, the limit is 300/);
  assert.equal(db.rows.get('instance_message'), 'x'.repeat(MAX_MESSAGE_LENGTH));
});

test('a body that is not a message is a 400, not a cleared message', async () => {
  const db = fakeDb();
  await post(ADMIN, 'keep me', db);
  for (const body of ['not json', '{}', '{"message": 5}', '{"message": null}', 'null']) {
    const response = await call(onRequestPost, ADMIN, db, { body });
    assert.equal(response.status, 400, body);
  }
  assert.equal(db.rows.get('instance_message'), 'keep me');
});

test('a failing database is an error, never "no message"', async () => {
  const db = fakeDb({ broken: true });
  assert.equal((await get(USER, db)).status, 500);
  const response = await post(ADMIN, 'x', db);
  assert.equal(response.status, 500);
  assert.equal((await response.json()).success, false);
});

test('the page and the API share one length limit', () => {
  const source = readFileSync(new URL('../src/lib/instance-message.ts', import.meta.url), 'utf8');
  const [, limit] = source.match(/MAX_MESSAGE_LENGTH = (\d+)/);
  assert.equal(Number(limit), MAX_MESSAGE_LENGTH);
});

test('the notice is in the shared layout and never writes HTML', () => {
  const layout = readFileSync(new URL('../src/layouts/Layout.astro', import.meta.url), 'utf8');
  assert.match(layout, /<InstanceMessage \/>/);
  const notice = readFileSync(
    new URL('../src/components/InstanceMessage.astro', import.meta.url), 'utf8');
  assert.doesNotMatch(notice, /innerHTML|insertAdjacentHTML|set:html/);
});

test('a failed load shows no notice rather than a default that Settings may override', () => {
  const notice = readFileSync(
    new URL('../src/components/InstanceMessage.astro', import.meta.url), 'utf8');
  const [, onFailure] = notice.match(/catch \(error\) \{([^}]*)\}/);
  assert.doesNotMatch(onFailure, /show\(/);
});
