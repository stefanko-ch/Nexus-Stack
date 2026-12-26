/**
 * Workspace examples API (#932)
 * GET  /api/workspace-seeds - Which examples the workspace gets
 * POST /api/workspace-seeds - Choose all, none, or some folders
 *
 * Stored in the D1 `config` table as one value, so that mode and selection
 * cannot disagree: `all`, `none`, or folder names joined by commas. No row
 * means `all`. The spin-up reads it (.github/scripts/read-seed-groups.sh)
 * and the seeder filters examples/workspace-seeds/ by it.
 *
 * This endpoint cannot see the repository, so it checks the shape of the
 * names, not whether the folders exist. The page offers only folders that
 * existed when it was built, and the seeder reports one it cannot find.
 *
 * Open to the user role like the stack selection: both decide what the
 * next spin-up sets up. Guests are refused.
 */
import { logApiCall, logError } from './_utils/logger.js';
import { requireOperator } from './_utils/require-operator.js';
import { requireSameOrigin } from './_utils/require-same-origin.js';

const CONFIG_KEY = 'seed_groups';
const MAX_GROUPS = 50;

// `all`, `none` and `unreadable` mean something else in the stored value.
const RESERVED = new Set(['all', 'none', 'unreadable']);

function isGroupName(name) {
  return typeof name === 'string' && /^[a-z0-9_-]{1,63}$/.test(name) && !RESERVED.has(name);
}

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

/** The stored value as the page wants it. */
function describe(value) {
  if (value === 'all' || value === 'none') return { mode: value, groups: [] };
  return { mode: 'selected', groups: value.split(',') };
}

export async function onRequestGet(context) {
  const { env, request } = context;
  const denial = await requireOperator(env, request);
  if (denial) return denial;

  const db = env.NEXUS_DB;
  if (!db) return json({ success: false, error: 'D1 database not configured' }, 500);

  try {
    const row = await db.prepare('SELECT value FROM config WHERE key = ?').bind(CONFIG_KEY).first();
    return json({ success: true, ...describe(row ? row.value : 'all') });
  } catch (error) {
    // Not reported as the default: the page would show "all" over a stored
    // "none", and the next save would make that true.
    await logError(db, '/api/workspace-seeds', 'GET', error);
    return json({ success: false, error: 'Could not read the examples setting' }, 500);
  }
}

export async function onRequestPost(context) {
  const { env, request } = context;
  const crossSite = requireSameOrigin(request);
  if (crossSite) return crossSite;
  const denial = await requireOperator(env, request);
  if (denial) return denial;

  const db = env.NEXUS_DB;
  if (!db) return json({ success: false, error: 'D1 database not configured' }, 500);

  let body;
  try {
    body = await request.json();
  } catch {
    return json({ success: false, error: 'The request body must be JSON' }, 400);
  }

  let value;
  if (body?.mode === 'all' || body?.mode === 'none') {
    value = body.mode;
  } else if (body?.mode === 'selected') {
    const { groups } = body;
    if (!Array.isArray(groups) || groups.length === 0) {
      return json({ success: false, error: 'Choose at least one example folder, or none at all' }, 400);
    }
    if (groups.length > MAX_GROUPS || !groups.every(isGroupName)) {
      return json({ success: false, error: 'groups must be a list of example folder names' }, 400);
    }
    value = [...new Set(groups)].sort().join(',');
  } else {
    return json({ success: false, error: 'mode must be all, none or selected' }, 400);
  }

  try {
    await db
      .prepare('INSERT OR REPLACE INTO config (key, value, updated_at) VALUES (?, ?, datetime("now"))')
      .bind(CONFIG_KEY, value)
      .run();
  } catch (error) {
    await logError(db, '/api/workspace-seeds', 'POST', error);
    return json({ success: false, error: 'Could not save the examples setting' }, 500);
  }

  await logApiCall(db, '/api/workspace-seeds', 'POST', { action: 'set_workspace_seeds', value });
  return json({ success: true, ...describe(value) });
}
