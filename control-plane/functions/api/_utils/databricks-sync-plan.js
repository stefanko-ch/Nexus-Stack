/**
 * What one step of the Databricks sync does (#1040).
 *
 * A Pages Function may make 50 subrequests per invocation on the Workers
 * free plan, Databricks has no bulk put, and an inventory holds more than a
 * hundred secrets. So one click on Sync Now runs as several POSTs: each
 * handles OPS_PER_STEP keys and answers with a `next` cursor the page sends
 * back. First every put, in key order, then every delete, in key order.
 *
 * The cursor names the last key handled rather than an index, so a secret
 * added or removed between two steps cannot shift the rest.
 */

// Leaves room under 50 for what every step does besides: the Access keys,
// the Infisical read, the scope calls, KV and D1.
export const OPS_PER_STEP = 35;

/** Plain code-unit order. The cursor comparison and the sort must agree. */
const byKey = (a, b) => (a < b ? -1 : a > b ? 1 : 0);

/** The items after `after` that fit in one step, and whether any are left. */
export function takeStep(items, keyOf, after, limit = OPS_PER_STEP) {
  const rest = items
    .filter((item) => after === null || keyOf(item) > after)
    .sort((a, b) => byKey(keyOf(a), keyOf(b)));
  return { step: rest.slice(0, limit), more: rest.length > limit };
}

/** The folder of `<folder>/<KEY>`, or null for a key without one. */
export function folderOfScopeKey(scopeKey) {
  const slash = scopeKey.lastIndexOf('/');
  return slash === -1 ? null : scopeKey.slice(0, slash);
}

/**
 * Split the scope keys that Infisical no longer has into those to delete
 * and those to keep until the user decides.
 *
 * A key missing from a folder that is there was removed. A whole folder
 * missing can also mean that the token cannot read it: Infisical leaves
 * such a folder out of its answer without saying so. Its keys stay unless
 * the folder is in `removeFolders`.
 */
export function planDeletions({ existingKeys, desiredKeys, folders, removeFolders }) {
  const stale = [];
  const held = new Map();
  for (const key of existingKeys) {
    if (desiredKeys.has(key)) continue;
    const folder = folderOfScopeKey(key);
    if (folder === null || folders.has(folder) || removeFolders.has(folder)) {
      stale.push(key);
    } else {
      held.set(folder, (held.get(folder) || 0) + 1);
    }
  }
  return {
    stale,
    heldFolders: [...held.entries()]
      .map(([name, keys]) => ({ name, keys }))
      .sort((a, b) => byKey(a.name, b.name)),
  };
}

/** A fingerprint of the inventory, to notice that it changed between steps. */
export async function inventoryDigest(desired) {
  const lines = desired.map((d) => JSON.stringify([d.scopeKey, d.value])).sort();
  const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(lines.join('\n')));
  return [...new Uint8Array(hash)].map((b) => b.toString(16).padStart(2, '0')).join('');
}

const count = (value) => (Number.isInteger(value) && value >= 0 ? value : 0);
const strings = (value) => (Array.isArray(value) ? value.filter((v) => typeof v === 'string') : []);

/**
 * Read the POST body: the cursor a previous step returned, or a new run.
 * Returns null when it is neither.
 */
export function readRun(body) {
  if (body === null || typeof body !== 'object' || Array.isArray(body)) return null;
  const { next } = body;
  if (next === undefined || next === null) {
    return {
      first: true, phase: 'put', after: null, digest: null, changed: false,
      host: typeof body.workspace === 'string' ? body.workspace : null,
      upserted: 0, deleted: 0, failed: [], removeFolders: strings(body.removeFolders),
    };
  }
  if (typeof next !== 'object') return null;
  if (next.phase !== 'put' && next.phase !== 'delete') return null;
  if (next.after !== null && typeof next.after !== 'string') return null;
  return {
    first: false,
    phase: next.phase,
    after: next.after,
    digest: typeof next.digest === 'string' ? next.digest : null,
    changed: next.changed === true,
    host: typeof next.host === 'string' ? next.host : null,
    upserted: count(next.upserted),
    deleted: count(next.deleted),
    failed: (Array.isArray(next.failed) ? next.failed : [])
      .filter((f) => f && typeof f.key === 'string')
      .map((f) => ({ key: f.key, error: String(f.error || 'unknown') })),
    removeFolders: strings(next.removeFolders),
  };
}
