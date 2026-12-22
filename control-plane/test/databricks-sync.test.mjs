// The Databricks sync against a fake Infisical and a fake Databricks (#1040).
//
// It has to stay under the 50 subrequests a Pages Function may make on the
// Workers free plan, and must not delete the keys of a folder only because
// Infisical did not return it.
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { onRequestPost } from '../functions/api/databricks-sync.js';
import { _resetJwksCache } from '../functions/api/_utils/access-jwt.js';
import { makeKeypair, signToken } from './helpers.mjs';

const ORIGIN = 'https://control.example.com';
const HOST = 'https://dbc.example.com';
const json = (body, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

/** `folders`: { name: { KEY: value } }. `scope`: a Map that stands for Databricks. */
async function setup({ folders, scope = new Map(), rejectPut = () => false, rejectDelete = () => false, listStatus = 200 }) {
  const { privateKey, jwk, kid } = await makeKeypair();
  const token = await signToken({ privateKey, kid });
  const kv = new Map([['databricks_host', HOST], ['databricks_token', 'dapi']]);
  const world = { folders, scope, kv, listStatus, infisicalStatus: 200, perStep: [], scopeExists: scope.size > 0 };
  let count = 0;
  const env = {
    ADMIN_EMAIL: 'admin@example.com', ACCESS_TEAM_DOMAIN: 'testteam', ACCESS_AUD: 'test-aud',
    DOMAIN: 'example.com', INFISICAL_TOKEN: 't', INFISICAL_PROJECT_ID: 'p',
    NEXUS_KV: {
      get: async (k) => { count += 1; return kv.get(k) ?? null; },
      put: async (k, v) => {
        count += 1;
        // Real KV refuses a second write to a key within a second.
        if (world.kvLimit && Date.now() - (world.written ?? 0) < 1000) throw new Error('KV PUT failed: 429 Too Many Requests');
        world.written = Date.now();
        kv.set(k, v);
      },
    },
    NEXUS_DB: { prepare: () => ({ bind: () => ({ run: async () => { count += 1; } }) }) },
  };
  const fakeFetch = async (url, init = {}) => {
    count += 1;
    const u = new URL(url);
    if (u.pathname.endsWith('/certs')) return json({ keys: [jwk] });
    if (u.host === 'infisical.example.com') {
      if (world.infisicalStatus !== 200) return json({}, world.infisicalStatus);
      return json({
        secrets: Object.entries(world.folders).flatMap(([name, secrets]) =>
          Object.entries(secrets).map(([secretKey, secretValue]) => ({ secretKey, secretValue, secretPath: `/${name}` }))),
      });
    }
    const body = init.body ? JSON.parse(init.body) : null;
    if (u.pathname.endsWith('/scopes/create')) {
      if (world.scopeExists) return json({ error_code: 'RESOURCE_ALREADY_EXISTS' }, 400);
      world.scopeExists = true;
      return json({});
    }
    if (!world.scopeExists) return json({ error_code: 'RESOURCE_DOES_NOT_EXIST' }, 404);
    if (u.pathname.endsWith('/list')) {
      return world.listStatus === 200
        ? json({ secrets: [...scope.keys()].map((key) => ({ key })) }) : json({}, world.listStatus);
    }
    if (u.pathname.endsWith('/put')) {
      if (rejectPut(body.key)) return json({ error_code: 'INTERNAL_ERROR' }, 500);
      scope.set(body.key, body.string_value);
      return json({});
    }
    if (u.pathname.endsWith('/delete') && rejectDelete(body.key)) return json({ error_code: 'INTERNAL_ERROR' }, 500);
    if (u.pathname.endsWith('/delete')) { scope.delete(body.key); return json({}); }
    throw new Error(`unexpected request ${url}`);
  };
  world.post = async (body) => {
    const original = globalThis.fetch;
    globalThis.fetch = fakeFetch;
    _resetJwksCache();
    count = 0;
    try {
      const response = await onRequestPost({
        env,
        request: new Request(`${ORIGIN}/api/databricks-sync`, {
          method: 'POST',
          headers: { 'Cf-Access-Jwt-Assertion': token, Origin: ORIGIN, 'Content-Type': 'application/json' },
          body: typeof body === 'string' ? body : JSON.stringify(body),
        }),
      });
      world.perStep.push(count);
      return { status: response.status, data: await response.json() };
    } finally {
      globalThis.fetch = original;
      _resetJwksCache();
    }
  };
  /** The loop the page runs. */
  world.sync = async (body = {}) => {
    for (let step = 0; step < 100; step += 1) {
      const { data } = await world.post(body);
      if (!data.next) return data;
      body = { next: data.next };
    }
    throw new Error('the sync never finished');
  };
  world.lastSync = () => JSON.parse(kv.get('databricks_last_sync'));
  return world;
}

const manyFolders = (n) => Object.fromEntries(
  Array.from({ length: n }, (_, i) => [`stack-${i}`, { USERNAME: `u${i}`, PASSWORD: `p${i}` }]));

test('204 secrets arrive, and no step exceeds the 50 subrequests of the free plan', async () => {
  const world = await setup({ folders: manyFolders(102) });
  const result = await world.sync();
  assert.equal(result.status, 'success');
  assert.equal(result.upserted, 204);
  assert.equal(world.scope.size, 204);
  assert.equal(world.scope.get('stack-7/PASSWORD'), 'p7');
  assert.ok(Math.max(...world.perStep) <= 50, `subrequests per step: ${world.perStep}`);
  assert.deepEqual(world.lastSync().upserted, 204);
});

test('many stale keys are deleted over several steps, still under the limit', async () => {
  const scope = new Map(Array.from({ length: 90 }, (_, i) => [`pg/OLD_${i}`, 'x']));
  const world = await setup({ folders: { pg: { PASSWORD: 'x' } }, scope });
  const result = await world.sync();
  assert.equal(result.deleted, 90);
  assert.deepEqual([...scope.keys()], ['pg/PASSWORD']);
  assert.ok(Math.max(...world.perStep) <= 50, `subrequests per step: ${world.perStep}`);
});

test('a key gone from a folder that is there is deleted, and so is a key without a folder', async () => {
  const scope = new Map([['pg/OLD', 'x'], ['flat_key', 'x']]);
  const world = await setup({ folders: { pg: { PASSWORD: 'x' } }, scope });
  const result = await world.sync();
  assert.equal(result.status, 'success');
  assert.deepEqual([...scope.keys()], ['pg/PASSWORD']);
});

test('the keys of a missing folder are kept and reported', async () => {
  const scope = new Map([['kestra/A', '1'], ['kestra/B', '2'], ['pg/PASSWORD', 'x']]);
  const world = await setup({ folders: { pg: { PASSWORD: 'x' } }, scope });
  const result = await world.sync();
  assert.equal(result.status, 'partial');
  assert.equal(result.deleted, 0);
  assert.deepEqual(result.heldFolders, [{ name: 'kestra', keys: 2 }]);
  assert.equal(scope.get('kestra/A'), '1');
  assert.deepEqual(world.lastSync().heldFolders, result.heldFolders);
});

test('an empty inventory deletes no folder', async () => {
  const scope = new Map([['kestra/A', '1']]);
  const world = await setup({ folders: {}, scope });
  assert.deepEqual((await world.sync()).heldFolders, [{ name: 'kestra', keys: 1 }]);
  assert.equal(scope.size, 1);
});

test('only the folder the user names is removed', async () => {
  const scope = new Map([['kestra/A', '1'], ['spark/A', '1']]);
  const world = await setup({ folders: manyFolders(30), scope });
  const result = await world.sync({ removeFolders: ['kestra'], workspace: HOST });
  assert.equal(result.deleted, 1);
  assert.equal(scope.has('kestra/A'), false);
  assert.deepEqual(result.heldFolders, [{ name: 'spark', keys: 1 }]);
});

test('a named folder that is back in Infisical keeps its keys', async () => {
  const world = await setup({ folders: { kestra: { A: 'new' } }, scope: new Map([['kestra/A', 'old']]) });
  await world.sync({ removeFolders: ['kestra'], workspace: HOST });
  assert.equal(world.scope.get('kestra/A'), 'new');
});

test('a failed put is reported from whichever step it happened in', async () => {
  const world = await setup({ folders: manyFolders(40), rejectPut: (k) => k === 'stack-0/PASSWORD' });
  const result = await world.sync();
  assert.equal(result.status, 'partial');
  assert.equal(result.upserted, 79);
  assert.deepEqual(result.failed.map((f) => f.key), ['stack-0/PASSWORD']);
});

test('a run that stops halfway is not remembered as a success', async () => {
  const world = await setup({ folders: manyFolders(40) });
  const { data } = await world.post({});
  assert.equal(world.lastSync().status, 'partial');
  assert.match(world.lastSync().message, /did not finish/);

  world.infisicalStatus = 500;
  const failed = await world.post({ next: data.next });
  assert.equal(failed.status, 502);
  assert.equal(world.lastSync().status, 'failure');
  assert.equal(world.lastSync().upserted, data.upserted);
});

test('secrets that change during the run make it partial, not a success', async () => {
  const world = await setup({ folders: manyFolders(40) });
  let { data } = await world.post({});
  world.folders['stack-0'].PASSWORD = 'rotated';
  while (data.next) ({ data } = await world.post({ next: data.next }));
  assert.equal(data.status, 'partial');
  assert.match(data.warnings.join(), /changed in Infisical/);
  assert.equal((await world.sync()).status, 'success');
  assert.equal(world.scope.get('stack-0/PASSWORD'), 'rotated');
});

test('a change that is taken back during the run is still noticed', async () => {
  const world = await setup({ folders: manyFolders(60) });
  let { data } = await world.post({});
  world.folders['stack-30'].PASSWORD = 'briefly';
  ({ data } = await world.post({ next: data.next }));
  world.folders['stack-30'].PASSWORD = 'p30';
  while (data.next) ({ data } = await world.post({ next: data.next }));
  assert.equal(data.status, 'partial');
  assert.match(data.warnings.join(), /changed in Infisical/);
});

test('changing the workspace during the run stops it', async () => {
  const world = await setup({ folders: manyFolders(40) });
  const { data } = await world.post({});
  world.kv.set('databricks_host', 'https://other.example.com');
  const { status, data: stopped } = await world.post({ next: data.next });
  assert.equal(status, 502);
  assert.match(stopped.message, /workspace was changed/);
  assert.equal(world.scope.size, 35);
  assert.equal(world.lastSync().status, 'failure');
});

test('a folder whose secrets are all empty is not a missing folder', async () => {
  const world = await setup({ folders: { pg: { PASSWORD: '' } }, scope: new Map([['pg/PASSWORD', 'x']]) });
  const result = await world.sync();
  assert.equal(result.status, 'success');
  assert.deepEqual(result.heldFolders, []);
  assert.equal(world.scope.size, 0);
});

test('a folder picked in one workspace is not removed from another', async () => {
  const world = await setup({ folders: {}, scope: new Map([['kestra/A', '1']]) });
  const { workspace } = await world.sync();
  assert.equal(workspace, HOST);
  assert.equal(world.lastSync().workspace, HOST);
  world.kv.set('databricks_host', 'https://other.example.com');
  for (const body of [{ removeFolders: ['kestra'], workspace }, { removeFolders: ['kestra'] }]) {
    const { status, data } = await world.post(body);
    assert.equal(status, 409);
    assert.match(data.message, /another Databricks workspace/);
  }
  assert.ok(world.scope.has('kestra/A'));
});

test('a folder that could not be removed completely stays in the list', async () => {
  const scope = new Map([['kestra/A', '1'], ['kestra/B', '2']]);
  const world = await setup({ folders: { pg: { P: 'x' } }, scope, rejectDelete: (k) => k === 'kestra/B' });
  const result = await world.sync({ removeFolders: ['kestra'], workspace: HOST });
  assert.equal(result.deleted, 1);
  assert.deepEqual(result.heldFolders, [{ name: 'kestra', keys: 1 }]);
});

test('a key renamed during the run is not lost under both names', async () => {
  const scope = new Map([['pg/OLD', 'x'], ['kestra/A', '1']]);
  const world = await setup({ folders: { pg: { OLD: 'x' } }, scope });
  let { data } = await world.post({ removeFolders: ['kestra'], workspace: HOST });
  world.folders.pg = { NEW: 'x' };
  while (data.next) ({ data } = await world.post({ next: data.next }));
  assert.equal(data.status, 'partial');
  assert.ok(scope.has('pg/OLD'));
  assert.deepEqual(data.heldFolders, [{ name: 'kestra', keys: 1 }]);
  await world.sync();
  assert.deepEqual([...scope.keys()].sort(), ['kestra/A', 'pg/NEW']);
});

test('two secrets for one scope key are reported', async () => {
  const world = await setup({ folders: { '': { A: '1' }, root: { A: '2' } } });
  const result = await world.sync();
  assert.equal(result.status, 'partial');
  assert.equal(result.upserted, 1);
  assert.match(result.warnings.join(), /more than one secret for root\/A/);
});

test('the result of a short run is saved although KV takes one write per second', async () => {
  const world = await setup({ folders: { pg: { PASSWORD: 'x' } } });
  world.kvLimit = true;
  await world.sync();
  assert.equal(world.lastSync().status, 'success');
});

test('when the scope cannot be listed nothing is deleted and the run is partial', async () => {
  const scope = new Map([['pg/OLD', 'x']]);
  const world = await setup({ folders: { pg: { PASSWORD: 'x' } }, scope, listStatus: 403 });
  const result = await world.sync();
  assert.equal(result.status, 'partial');
  assert.match(result.message, /drift cleanup skipped/);
  assert.ok(scope.has('pg/OLD'));
});

test('a body that is no sync request is refused', async () => {
  const world = await setup({ folders: {} });
  for (const body of ['{', '[]', 'null', '{"next":{"phase":"drop","after":null}}', '{"next":{"phase":"put","after":5}}']) {
    assert.equal((await world.post(body)).status, 400, body);
  }
});
