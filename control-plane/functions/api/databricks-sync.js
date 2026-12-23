/**
 * Databricks Secret Sync
 *   GET  /api/databricks-sync — last-sync summary (from KV `databricks_last_sync`)
 *   POST /api/databricks-sync — one step of a sync: read every secret from
 *                               Infisical, then upsert or delete the next keys
 *                               in the Databricks `nexus` scope. While the
 *                               answer carries `next`, the caller POSTs again
 *                               with `{ next }`; see _utils/databricks-sync-plan.js
 *                               for why. `{ removeFolders: [...] }` starts a sync
 *                               that also deletes the keys of those folders.
 *
 * Runs entirely inside the Pages Function — no GitHub Actions dispatch, no runner
 * cold-start. Auth sources are already wired:
 *   - Infisical via INFISICAL_TOKEN / INFISICAL_PROJECT_ID / INFISICAL_URL / INFISICAL_ENV
 *     (Pages env vars, same as /api/secrets)
 *   - Databricks via env.NEXUS_KV.get('databricks_host' | 'databricks_token')
 *     (written by /api/databricks-config)
 *
 * Scope-key convention: `<folder>/<KEY>` (e.g. `postgres/POSTGRES_USERNAME`).
 * Databricks documents only letters, digits, `-`, `_` and `.` for a key, but a
 * real workspace put, listed, read and deleted a key with `/` (2026-12-22).
 * Notebook references need to switch away from the legacy tofu-era flat keys
 * (`grafana_admin_password` → `grafana/GRAFANA_PASSWORD`); the first post-fix
 * sync removes the flat keys as drift so the scope doesn't carry both forever.
 */

import { fetchWithTimeout } from './_utils/fetch-with-timeout.js';
import { safeHttpsUrl } from './_utils/url.js';
import { logApiCall, logError } from './_utils/logger.js';
import { fetchAllInfisicalSecrets } from './_utils/infisical.js';
import { folderOfScopeKey, inventoryDigest, planDeletions, readRun, takeStep } from './_utils/databricks-sync-plan.js';
import { requireAdmin } from './_utils/require-admin.js';
import { requireSameOrigin } from './_utils/require-same-origin.js';

const SCOPE_NAME = 'nexus';
const UPSERT_BATCH = 10;

function jsonResponse(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

async function readDatabricksAuth(env) {
  if (!env.NEXUS_KV) return { error: 'KV not configured' };
  const hostRaw = await env.NEXUS_KV.get('databricks_host');
  const token = await env.NEXUS_KV.get('databricks_token');
  if (!hostRaw || !token) {
    return { error: 'Databricks not configured. Save host and token first.' };
  }
  const host = safeHttpsUrl(hostRaw, null);
  if (!host) {
    return { error: 'Stored databricks_host is not a valid https URL.' };
  }
  return { host, token };
}

// Databricks application-level failures can arrive either as non-200 status
// codes with an { error_code, message } body, or — for some endpoints — as
// 200 with the same error body. Centralise the success gate here so every
// call site treats both as a failure.
async function databricksCall(host, token, path, bodyObj) {
  const res = await fetchWithTimeout(`${host}${path}`, {
    method: 'POST',
    headers: {
      'Authorization': `Bearer ${token}`,
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(bodyObj),
  });
  let payload = null;
  try { payload = await res.json(); } catch { /* non-JSON — payload stays null */ }
  const errorCode = payload && payload.error_code;
  const ok = res.status === 200 && !errorCode;
  const error = errorCode
    ? `${errorCode}${payload.message ? `: ${payload.message}` : ''}`
    : (payload && payload.message) || null;
  return { ok, status: res.status, payload, errorCode, error };
}

async function ensureScope(host, token) {
  const result = await databricksCall(host, token, '/api/2.0/secrets/scopes/create', {
    scope: SCOPE_NAME,
    initial_manage_principal: 'users',
  });
  if (result.ok) return;
  // RESOURCE_ALREADY_EXISTS is the expected error on re-run
  if (result.errorCode === 'RESOURCE_ALREADY_EXISTS') return;
  throw new Error(`Scope create failed (${result.status}): ${result.error || 'unknown error'}`);
}

async function listScopeKeys(host, token) {
  // /secrets/list is GET-with-query in the public docs but POST also works and
  // keeps parity with the other calls; use GET to minimise surface.
  const res = await fetchWithTimeout(
    `${host}/api/2.0/secrets/list?scope=${encodeURIComponent(SCOPE_NAME)}`,
    { headers: { 'Authorization': `Bearer ${token}` } }
  );
  if (res.status === 404) return []; // scope exists but empty
  if (!res.ok) {
    const text = await res.text();
    throw new Error(`Scope list failed (${res.status}): ${text.substring(0, 200)}`);
  }
  const data = await res.json();
  return (data.secrets || []).map(s => s.key);
}

async function runInBatches(items, batchSize, worker) {
  const results = [];
  for (let i = 0; i < items.length; i += batchSize) {
    const chunk = items.slice(i, i + batchSize);
    const chunkResults = await Promise.all(chunk.map(worker));
    results.push(...chunkResults);
  }
  return results;
}

async function saveLastSync(env, payload) {
  if (!env.NEXUS_KV) return;
  const value = JSON.stringify(payload);
  for (let attempt = 1; ; attempt += 1) {
    try {
      await env.NEXUS_KV.put('databricks_last_sync', value);
      return;
    } catch (err) {
      if (attempt === 3) {
        // Best-effort — the sync itself already succeeded/failed and returned.
        console.error('Failed to persist databricks_last_sync to KV:', err);
        return;
      }
      // KV takes one write per second to a key, and a short sync writes its
      // result less than a second after its first step wrote the marker.
      await new Promise((resolve) => setTimeout(resolve, 1100));
    }
  }
}

export async function onRequestGet(context) {
  const { env } = context;

  const denial = await requireAdmin(env, context.request);
  if (denial) return denial;

  if (!env.NEXUS_KV) {
    return jsonResponse({ success: true, status: 'never', message: 'No sync has been run yet' });
  }
  try {
    const raw = await env.NEXUS_KV.get('databricks_last_sync');
    if (!raw) {
      return jsonResponse({ success: true, status: 'never', message: 'No sync has been run yet' });
    }
    const last = JSON.parse(raw);
    return jsonResponse({ success: true, ...last });
  } catch {
    return jsonResponse({ success: true, status: 'unknown', message: 'Could not read last-sync status' });
  }
}

export async function onRequestPost(context) {
  const { env, request } = context;
  // Origin before identity: a cross-site submission carries a perfectly
  // valid Access session, so authenticating it first proves nothing.
  const crossSite = requireSameOrigin(request);
  if (crossSite) return crossSite;
  const denial = await requireAdmin(env, request);
  if (denial) return denial;

  const auth = await readDatabricksAuth(env);
  if (auth.error) {
    return jsonResponse({ success: false, error: auth.error }, 400);
  }
  const { host, token } = auth;

  let body = {};
  try {
    const text = await request.text();
    if (text) body = JSON.parse(text);
  } catch {
    return jsonResponse({ success: false, error: 'Request body is not valid JSON.' }, 400);
  }
  const run = readRun(body);
  if (!run) {
    return jsonResponse({ success: false, error: 'Request body is not a sync request.' }, 400);
  }

  // The folder was picked from the result of one workspace. Its keys in
  // another one were never shown to the user.
  if (run.first && run.removeFolders.length > 0 && run.host !== host) {
    return jsonResponse({
      success: false,
      status: 'failure',
      timestamp: new Date().toISOString(),
      message: 'This list belongs to another Databricks workspace. Nothing was removed. Click Sync Now first.',
    }, 409);
  }

  if (run.first) {
    await logApiCall(env.NEXUS_DB, '/api/databricks-sync', 'POST', {
      action: 'databricks_sync_start',
      host,
      remove_folders: run.removeFolders,
    });
  }

  const fail = async (logMessage, message, err) => {
    await logError(env.NEXUS_DB, '/api/databricks-sync', logMessage, err);
    const payload = {
      status: 'failure',
      timestamp: new Date().toISOString(),
      message,
      upserted: run.upserted, deleted: run.deleted, failed: run.failed,
    };
    await saveLastSync(env, payload);
    return jsonResponse({ success: false, ...payload }, 502);
  };

  if (!run.first && run.host !== host) {
    return fail('Workspace changed during sync',
      'The Databricks workspace was changed while the sync ran. Click Sync Now to sync the new one.',
      new Error('workspace changed'));
  }

  // 1. Pull every secret from Infisical via the shared helper
  let inventory;
  try {
    inventory = await fetchAllInfisicalSecrets(env);
  } catch (err) {
    return fail('Infisical fetch failed', `Failed to read from Infisical: ${err.message}`, err);
  }

  if (!inventory.configured) {
    return jsonResponse({ success: false, error: inventory.message }, 400);
  }

  // Flatten groups → [{ scopeKey, value }], one entry per key: the folder
  // `/root` and the root itself have the same name here.
  const byScopeKey = new Map();
  const duplicates = new Set();
  for (const group of inventory.groups) {
    for (const secret of group.secrets) {
      const scopeKey = `${group.name}/${secret.key}`;
      if (byScopeKey.has(scopeKey)) duplicates.add(scopeKey);
      byScopeKey.set(scopeKey, secret.value);
    }
  }
  const desired = [...byScopeKey].map(([scopeKey, value]) => ({ scopeKey, value }));

  // Compared in every step: a value written in between may be one that
  // Infisical has taken back by the last step.
  const digest = await inventoryDigest(desired);
  const changed = run.changed || (!run.first && digest !== run.digest);

  // 2. Make sure the scope exists
  if (run.first) {
    try {
      await ensureScope(host, token);
    } catch (err) {
      return fail('Scope create failed', err.message, err);
    }
  }

  const callEach = (keys, path, bodyFor, prefix) => runInBatches(keys, UPSERT_BATCH, async (item) => {
    const key = item.scopeKey ?? item;
    try {
      const result = await databricksCall(host, token, path, bodyFor(item));
      if (result.ok) return true;
      run.failed.push({ key, error: `${prefix}HTTP ${result.status}: ${result.error || 'request failed'}` });
    } catch (err) {
      run.failed.push({ key, error: `${prefix}${err.message}` });
    }
    return false;
  });
  const continueWith = async (phase, after) => {
    if (run.first) {
      // Overwritten by the last step. If the page is closed before that,
      // this is what the panel shows.
      await saveLastSync(env, {
        status: 'partial',
        timestamp: new Date().toISOString(),
        message: 'The sync started but did not finish. Click Sync Now to run it again.',
      });
    }
    return jsonResponse({
      success: true,
      status: 'running',
      upserted: run.upserted,
      deleted: run.deleted,
      total: desired.length,
      next: {
        phase,
        after,
        digest,
        changed,
        host,
        upserted: run.upserted,
        deleted: run.deleted,
        failed: run.failed,
        removeFolders: run.removeFolders,
      },
    });
  };

  // 3. The next upserts. Deleting starts in a step of its own.
  if (run.phase === 'put') {
    const { step, more } = takeStep(desired, (d) => d.scopeKey, run.after);
    const results = await callEach(step, '/api/2.0/secrets/put', ({ scopeKey, value }) => ({
      scope: SCOPE_NAME,
      key: scopeKey,
      string_value: value,
    }), '');
    run.upserted += results.filter(Boolean).length;
    return more
      ? continueWith('put', step[step.length - 1].scopeKey)
      : continueWith('delete', null);
  }

  // 4. Delete what Infisical no longer has, except whole missing folders
  const warnings = [...(inventory.warnings || [])];
  if (duplicates.size > 0) {
    warnings.push(`Infisical has more than one secret for ${[...duplicates].join(', ')}; only one of them was synced.`);
  }
  if (changed) {
    warnings.push('Secrets changed in Infisical while the sync ran, so some keys may hold the old value or be missing, and stale keys were kept. Click Sync Now again.');
  }
  let driftCleanupSkipped = false;
  let heldFolders = [];
  try {
    const plan = planDeletions({
      existingKeys: await listScopeKeys(host, token),
      desiredKeys: new Set(desired.map((d) => d.scopeKey)),
      folders: new Set(inventory.folders),
      // After a change nothing more is removed, so the folder stays listed.
      removeFolders: new Set(changed ? [] : run.removeFolders),
    });
    heldFolders = plan.heldFolders;
    // A renamed key may not have been written under its new name yet.
    const { step, more } = takeStep(changed ? [] : plan.stale, (k) => k, run.after);
    const results = await callEach(step, '/api/2.0/secrets/delete', (key) => ({
      scope: SCOPE_NAME,
      key,
    }), 'delete: ');
    run.deleted += results.filter(Boolean).length;
    if (more) return continueWith('delete', step[step.length - 1]);
    // A folder the user removed is listed again when some of its keys could
    // not be deleted, or its button would be gone and the keys still there.
    for (const name of run.removeFolders) {
      const left = run.failed.filter((f) => folderOfScopeKey(f.key) === name).length;
      if (left > 0 && !inventory.folders.includes(name) && !heldFolders.some((h) => h.name === name)) {
        heldFolders.push({ name, keys: left });
      }
    }
  } catch (err) {
    // Non-fatal: the upserts are done, but without the list the scope is
    // not known to be a mirror, so the run is only partial.
    driftCleanupSkipped = true;
    warnings.push(`Scope list failed; stale keys were not checked or removed this run: ${err.message}`);
  }

  // Anything short of an exact mirror is `partial`, so the UI never shows a
  // green "success" while keys failed or a missing folder waits for a decision.
  const { upserted, deleted, failed } = run;
  const status = (failed.length === 0 && warnings.length === 0 && heldFolders.length === 0)
    ? 'success' : 'partial';
  const parts = [`Synced ${upserted} secrets`];
  if (driftCleanupSkipped) {
    parts.push('drift cleanup skipped');
  } else {
    parts.push(`removed ${deleted} stale entries`);
  }
  if (failed.length > 0) parts.push(`${failed.length} failed`);
  if (heldFolders.length > 0) {
    parts.push(`kept ${heldFolders.length} folder(s) that Infisical did not return`);
  }

  const result = {
    status,
    timestamp: new Date().toISOString(),
    message: parts.join(', ') + '.',
    upserted,
    deleted,
    failed,
    warnings,
    heldFolders,
    workspace: host,
  };

  await saveLastSync(env, result);
  await logApiCall(env.NEXUS_DB, '/api/databricks-sync', 'POST', {
    action: 'databricks_sync_complete',
    status, upserted, deleted, failed_count: failed.length, held_folders: heldFolders.length,
  });

  return jsonResponse({ success: status === 'success', ...result });
}
