// "Tear down N hours after the spin-up" (#144): the Worker that does it, and
// the API that stores and reports it.

import { test, afterEach } from 'node:test';
import assert from 'node:assert/strict';

import worker from '../worker/src/index.js';
import { onRequestGet, onRequestPost } from '../functions/api/scheduled-teardown.js';
import { onRequestGet as infoGet } from '../functions/api/info.js';
import { nextTeardownAfterHours, parseAfterHours, timeRemainingUntil } from '../functions/api/_utils/teardown-after-hours.js';
import { _resetJwksCache } from '../functions/api/_utils/access-jwt.js';
import { makeKeypair, signToken, jwksFetch } from './helpers.mjs';

const NOTIFICATION_CRON = '45 20 * * *';
const TEARDOWN_CRON = '0 21 * * *';
const CHECK = '*/15 * * * *';

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
  _resetJwksCache();
});

const MIN = 60 * 1000;
const at = (minutesFromNow) => new Date(Date.now() + minutesFromNow * MIN).toISOString();

/** A D1 stand-in whose config table can be read, written and deleted from. */
function fakeD1(initial = {}, { failOn } = {}) {
  const config = { ...initial };
  const logs = [];
  return {
    config,
    logs,
    prepare(sql) {
      let bound = [];
      const statement = {
        bind(...args) { bound = args; return statement; },
        async first() {
          if (!sql.includes('FROM config')) return null;
          if (bound[0] === failOn) throw new Error('D1 is down');
          return bound[0] in config ? { value: config[bound[0]] } : null;
        },
        async run() {
          if (sql.startsWith('INSERT INTO logs')) logs.push(bound[2]);
          else if (/^INSERT (OR REPLACE )?INTO config/.test(sql)) config[bound[0]] = bound[1];
          else if (/^DELETE FROM config WHERE key = /.test(sql)) delete config[bound[0]];
          return { success: true, meta: { changes: 0 } };
        },
      };
      return statement;
    },
  };
}

const run = (file, minutesAgo, overrides = {}) => ({
  id: 1, status: 'completed', conclusion: 'success', name: file,
  path: `.github/workflows/${file}`, updated_at: at(-minutesAgo), ...overrides,
});

/** Fires one trigger at a stack whose newest lifecycle run is `newest`. */
async function fire(cron, config, newest, { dispatchStatus = 204, listStatus = 200, whileAsking = () => {}, failOn, db = fakeD1(config, { failOn }), env = {} } = {}) {
  const dispatched = [];
  const mails = [];
  globalThis.fetch = async (input, init = {}) => {
    const url = String(input);
    if (url.includes('/dispatches')) {
      dispatched.push(url);
      return new Response(dispatchStatus === 204 ? null : 'no', { status: dispatchStatus });
    }
    if (url === 'https://api.resend.com/emails') {
      mails.push(JSON.parse(init.body));
      return new Response('{}', { status: 200 });
    }
    if (url.includes('/actions/runs?')) {
      whileAsking(db.config);
      if (listStatus !== 200) return new Response('boom', { status: listStatus });
      return new Response(JSON.stringify({ workflow_runs: [newest] }), { status: 200 });
    }
    throw new Error(`unexpected request in test: ${url}`);
  };
  const pending = [];
  await worker.scheduled({ cron }, {
    GITHUB_TOKEN: 't', GITHUB_OWNER: 'alice', GITHUB_REPO: 'stack', DOMAIN: 'example.com',
    RESEND_API_KEY: 'r', ADMIN_EMAIL: 'admin@example.com',
    NOTIFICATION_CRON, TEARDOWN_CRON, DELAY_CHECK_CRON: CHECK, NEXUS_DB: db, ...env,
  }, { waitUntil: (p) => pending.push(p) });
  await Promise.all(pending);
  return { dispatched, mails, config: db.config, logs: db.logs, db };
}

const FIVE = { teardown_after_hours: '5' };

// ---- the Worker --------------------------------------------------------------

test('a stack within its hours is left alone, and its due time is stored', async () => {
  const spinUp = run('spin-up.yml', 60);
  const { dispatched, mails, config, logs } = await fire(CHECK, FIVE, spinUp);
  assert.equal(dispatched.length + mails.length, 0);
  assert.equal(Date.parse(config.teardown_due_at) - Date.parse(spinUp.updated_at), 300 * MIN);
  assert.deepEqual(logs, [], 'a quiet check writes no log rows');
});

test('the warning goes out within 15 minutes of the due time, once, and the teardown follows', async () => {
  const early = await fire(CHECK, FIVE, run('spin-up.yml', 300 - 16));
  assert.equal(early.mails.length, 0);

  const spinUp = run('spin-up.yml', 300 - 10);
  const warned = await fire(CHECK, { ...FIVE, teardown_timezone: 'UTC' }, spinUp);
  assert.equal(warned.mails.length, 1);
  // Due in ten minutes, but torn down at the next check at the earliest.
  const hhmm = new RegExp(`at (${[14, 15, 16].map((m) => at(m).slice(11, 16)).join('|')}) UTC`);
  assert.match(warned.mails[0].html, /15 minutes/);
  assert.match(warned.mails[0].html, hhmm);
  assert.equal(warned.dispatched.length, 0);

  const before = await fire(CHECK, null, spinUp, { db: warned.db });
  assert.equal(before.mails.length + before.dispatched.length, 0, 'warned, but not due yet');
});

test('a stack already over its hours is warned first and torn down at the next check', async () => {
  const spinUp = run('spin-up.yml', 600);
  const first = await fire(CHECK, { ...FIVE, delay_until: at(-400) }, spinUp);
  assert.equal(first.mails.length, 1);
  assert.equal(first.dispatched.length, 0);

  const second = await fire(CHECK, null, spinUp, { db: first.db });
  assert.equal(second.mails.length, 0);
  assert.equal(second.dispatched.length, 1);
  assert.match(second.dispatched[0], /\/actions\/workflows\/teardown\.yml\/dispatches$/);
  assert.equal(second.config.teardown_due_at, undefined);
  assert.equal(second.config.delay_until, undefined);
});

test('a refused dispatch is tried again at the next check, without a second mail', async () => {
  const spinUp = run('spin-up.yml', 600);
  const { db } = await fire(CHECK, FIVE, spinUp);
  const refused = await fire(CHECK, null, spinUp, { db, dispatchStatus: 503 });
  assert.ok(refused.config.teardown_due_at);
  const again = await fire(CHECK, null, spinUp, { db });
  assert.equal(again.dispatched.length, 1);
  assert.equal(again.mails.length, 0);
});

test('what the admin saves while the forge is being asked counts', async () => {
  const spinUp = run('spin-up.yml', 600);
  for (const change of [{ teardown_after_hours: '12' }, { teardown_enabled: 'false' }, { delay_until: at(120) }]) {
    const { db } = await fire(CHECK, FIVE, spinUp);
    const { dispatched } = await fire(CHECK, null, spinUp, { db, whileAsking: (config) => Object.assign(config, change) });
    assert.equal(dispatched.length, 0, JSON.stringify(change));
  }
});

test('the mail names the time in the stored zone, or in UTC when that is not a zone', async () => {
  const mailFor = async (zone) => (await fire(CHECK, { ...FIVE, teardown_timezone: zone }, run('spin-up.yml', 600))).mails[0].html;
  assert.match(await mailFor('Europe/Berlin'), /\(at \d\d:\d\d (CES?T|GMT\+[12])\)/);
  assert.match(await mailFor('Europe/Zurcih'), /\(at \d\d:\d\d UTC\)/);
});

test('a delay moves the teardown and gets its own warning', async () => {
  const spinUp = run('spin-up.yml', 600);
  const { db } = await fire(CHECK, FIVE, spinUp);
  db.config.delay_until = at(120);
  const held = await fire(CHECK, null, spinUp, { db });
  assert.equal(held.dispatched.length + held.mails.length, 0);
  db.config.delay_until = at(-1);
  const warned = await fire(CHECK, null, spinUp, { db });
  assert.equal(warned.mails.length, 1);
  assert.equal(warned.dispatched.length, 0);
  assert.equal((await fire(CHECK, null, spinUp, { db })).dispatched.length, 1);
});

test('after a failed teardown the hours count again from its end', async () => {
  const { dispatched, mails, config } = await fire(CHECK, FIVE, run('teardown.yml', 10, { conclusion: 'failure' }));
  assert.equal(dispatched.length + mails.length, 0);
  assert.ok(Date.parse(config.teardown_due_at) > Date.now() + 280 * MIN);
});

test('a stack that is down has no due time', async () => {
  const { dispatched, mails, config } = await fire(CHECK, { ...FIVE, teardown_due_at: at(-5) }, run('teardown.yml', 600));
  assert.equal(dispatched.length + mails.length, 0);
  assert.equal(config.teardown_due_at, undefined);
});

test('a lifecycle run in flight or an unknown state stops the check', async () => {
  const overdue = { ...FIVE, teardown_due_at: at(-5) };
  const inFlight = await fire(CHECK, overdue, run('spin-up.yml', 600, { status: 'in_progress', conclusion: null }));
  assert.equal(inFlight.dispatched.length + inFlight.mails.length, 0);
  assert.deepEqual(inFlight.logs, []);
  assert.equal(inFlight.config.teardown_due_at, overdue.teardown_due_at, 'the page keeps showing the time');
  const unknown = await fire(CHECK, overdue, run('spin-up.yml', 600), { listStatus: 502 });
  assert.equal(unknown.dispatched.length + unknown.mails.length, 0);
  assert.match(unknown.logs.join(), /could not be determined/);
  const notDue = await fire(CHECK, { ...FIVE, teardown_due_at: at(60) }, run('spin-up.yml', 600), { listStatus: 502 });
  assert.deepEqual(notDue.logs, [], 'not a row every 15 minutes');
});

test('switched off, nothing is due', async () => {
  const { dispatched, mails, config } = await fire(
    CHECK, { ...FIVE, teardown_enabled: 'false', teardown_due_at: at(-5) }, run('spin-up.yml', 600));
  assert.equal(dispatched.length + mails.length, 0);
  assert.equal(config.teardown_due_at, undefined);
});

test('the two daily triggers do nothing while a duration is set', async () => {
  for (const cron of [NOTIFICATION_CRON, TEARDOWN_CRON]) {
    const { dispatched, mails, config } = await fire(cron, FIVE, run('spin-up.yml', 600));
    assert.equal(dispatched.length + mails.length, 0, cron);
    assert.equal(config.teardown_due_at, undefined, 'the delay check is the only one that works');
  }
});

test('the nightly teardown stands down when D1 cannot say whether a duration is set', async () => {
  const { dispatched } = await fire(TEARDOWN_CRON, FIVE, run('spin-up.yml', 60), { failOn: 'teardown_after_hours' });
  assert.equal(dispatched.length, 0);
});

test('without a duration, or with one that makes no sense, the daily schedule stays', async () => {
  for (const config of [{}, ...['', '0', '13', '2.5', 'x'].map((v) => ({ teardown_after_hours: v }))]) {
    const nightly = await fire(TEARDOWN_CRON, config, run('spin-up.yml', 60));
    assert.equal(nightly.dispatched.length, 1, JSON.stringify(config));
    const check = await fire(CHECK, config, run('spin-up.yml', 6000));
    assert.equal(check.dispatched.length + check.mails.length, 0, JSON.stringify(config));
  }
});

// ---- the API -----------------------------------------------------------------

async function api(db, body, email = 'admin@example.com', handler = body ? onRequestPost : onRequestGet) {
  const { privateKey, jwk, kid } = await makeKeypair();
  globalThis.fetch = jwksFetch([jwk]);
  _resetJwksCache();
  const origin = 'https://control.example.com';
  const request = new Request(`${origin}/api/scheduled-teardown`, {
    method: body ? 'POST' : 'GET',
    headers: {
      'Cf-Access-Jwt-Assertion': await signToken({ privateKey, kid, payload: { email } }),
      ...(body && { 'Content-Type': 'application/json', Origin: origin }),
    },
    body: body && JSON.stringify(body),
  });
  const env = {
    ADMIN_EMAIL: 'admin@example.com', USER_EMAIL: 'user@example.com',
    ACCESS_TEAM_DOMAIN: 'testteam', ACCESS_AUD: 'test-aud', NEXUS_DB: db,
    GITHUB_TOKEN: 't', GITHUB_OWNER: 'alice', GITHUB_REPO: 'stack',
  };
  const response = await handler({ env, request });
  return { status: response.status, ...(await response.json()) };
}

test('choosing a duration stores it and forgets what belonged to the old schedule', async () => {
  const db = fakeD1({ teardown_due_at: at(60), teardown_owed_after_delay: at(-60) });
  const saved = await api(db, { teardownAfterHours: 8 });
  assert.equal(saved.status, 200);
  assert.equal(saved.config.teardownAfterHours, 8);
  assert.deepEqual(db.config, { teardown_after_hours: '8' });

  const back = await api(db, { teardownAfterHours: null });
  assert.equal(back.config.teardownAfterHours, null);
  assert.deepEqual(db.config, {});
});

test('a duration outside 1 to 12 whole hours is refused and changes nothing', async () => {
  for (const hours of [0, 13, 2.5, -1, '5', true, [5]]) {
    const db = fakeD1({});
    assert.equal((await api(db, { teardownAfterHours: hours })).status, 400, JSON.stringify(hours));
    assert.deepEqual(db.config, {});
  }
});

test('only the admin may choose it', async () => {
  const db = fakeD1({});
  assert.equal((await api(db, { teardownAfterHours: 8 }, 'user@example.com')).status, 403);
  assert.deepEqual(db.config, {});
});

test('the next teardown is the due time the Worker stored, or unknown', async () => {
  const due = at(90.5);
  const { config } = await api(fakeD1({ ...FIVE, teardown_due_at: due }));
  assert.equal(config.nextTeardown, due);
  assert.deepEqual(config.timeRemaining, { hours: 1, minutes: 30, totalMinutes: 90 });

  const unknown = await api(fakeD1(FIVE));
  assert.equal(unknown.config.nextTeardown, null);
  assert.equal(unknown.config.timeRemaining, null);

  const fixed = await api(fakeD1({ teardown_due_at: due }));
  assert.equal(fixed.config.teardownAfterHours, null);
  assert.notEqual(fixed.config.nextTeardown, due);
});

test('/api/info reports the same next teardown', async () => {
  const due = at(90.5);
  const read = async (config) => (await api(fakeD1(config), undefined, undefined, infoGet)).info.scheduledTeardown;
  const plain = await read({ ...FIVE, teardown_due_at: due });
  assert.equal(plain.teardownAfterHours, 5);
  assert.equal(plain.nextTeardown, due);
  assert.equal(plain.delayed, false);
  const delayUntil = at(200);
  const delayed = await read({ ...FIVE, teardown_due_at: due, delay_until: delayUntil });
  assert.equal(delayed.nextTeardown, delayUntil);
  assert.equal(delayed.delayed, true);
  const unknown = await read(FIVE);
  assert.equal(unknown.nextTeardown, null);
  assert.equal(unknown.delayed, false);
});

test('the helpers', () => {
  assert.deepEqual(['1', '12', 5, '0', '13', '', null, undefined].map(parseAfterHours), [1, 12, 5, null, null, null, null, null]);
  const due = '2027-01-01T18:00:00.000Z';
  assert.equal(nextTeardownAfterHours(due, '2027-01-01T20:00:00.000Z').toISOString(), '2027-01-01T20:00:00.000Z');
  assert.equal(nextTeardownAfterHours(due, '2027-01-01T16:00:00.000Z').toISOString(), due);
  assert.equal(nextTeardownAfterHours('garbage', due), null);
  assert.deepEqual(timeRemainingUntil(new Date(0), new Date(5000)), { hours: 0, minutes: 0, totalMinutes: 0 });
});
