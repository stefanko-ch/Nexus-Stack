/**
 * Instance message API (#1046)
 * GET  /api/instance-message - The message this stack shows on every page
 * POST /api/instance-message - Set or clear it
 *
 * Stored in the D1 `config` table, which a teardown keeps. No row means
 * "nothing set here", and the panel then shows the STACK_MESSAGE it was
 * built with, if any (src/lib/instance-message.ts).
 *
 * Read by every role: the notice is on every page, and a guest sees those
 * pages too. Written by the admin only. In a class the admin runs the
 * stacks and the message is addressed to the stack's user, so the user
 * must not be able to change or remove it.
 */
import { getAccessUserEmail } from './_utils/cf-access-email.js';
import { logApiCall, logError } from './_utils/logger.js';
import { requireAdmin } from './_utils/require-admin.js';
import { requireSameOrigin } from './_utils/require-same-origin.js';
import { requireViewer } from './_utils/require-viewer.js';
import { roleFor } from './me.js';

const CONFIG_KEY = 'instance_message';

// Keep equal to MAX_MESSAGE_LENGTH in src/lib/instance-message.ts, which
// limits the build-time default and the text box.
// test/instance-message.test.mjs compares the two.
export const MAX_MESSAGE_LENGTH = 300;

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      'Content-Type': 'application/json',
      // `canEdit` is about the caller, so no shared cache may keep it.
      'Cache-Control': 'private, no-store',
    },
  });
}

export async function onRequestGet(context) {
  const { env, request } = context;
  const denial = await requireViewer(env, request);
  if (denial) return denial;

  const db = env.NEXUS_DB;
  if (!db) return json({ success: false, error: 'D1 database not configured' }, 500);

  try {
    const { email } = await getAccessUserEmail(request, env);
    const row = await db.prepare('SELECT value FROM config WHERE key = ?').bind(CONFIG_KEY).first();
    return json({
      success: true,
      message: row ? row.value : '',
      canEdit: roleFor(env, email) === 'admin',
    });
  } catch (error) {
    // Not reported as "no message": the page would then drop a notice that
    // is still set.
    await logError(db, '/api/instance-message', 'GET', error);
    return json({ success: false, error: 'Could not read the message' }, 500);
  }
}

export async function onRequestPost(context) {
  const { env, request } = context;
  const crossSite = requireSameOrigin(request);
  if (crossSite) return crossSite;
  const denial = await requireAdmin(env, request);
  if (denial) return denial;

  const db = env.NEXUS_DB;
  if (!db) return json({ success: false, error: 'D1 database not configured' }, 500);

  let body;
  try {
    body = await request.json();
  } catch {
    return json({ success: false, error: 'The request body must be JSON' }, 400);
  }
  if (typeof body?.message !== 'string') {
    return json({ success: false, error: 'message must be a string' }, 400);
  }

  const message = body.message.replace(/\r\n?/g, '\n').trim();
  if (message.length > MAX_MESSAGE_LENGTH) {
    return json({
      success: false,
      error: `The message has ${message.length} characters, the limit is ${MAX_MESSAGE_LENGTH}`,
    }, 400);
  }

  try {
    if (message) {
      await db
        .prepare('INSERT OR REPLACE INTO config (key, value, updated_at) VALUES (?, ?, datetime("now"))')
        .bind(CONFIG_KEY, message)
        .run();
    } else {
      await db.prepare('DELETE FROM config WHERE key = ?').bind(CONFIG_KEY).run();
    }
  } catch (error) {
    await logError(db, '/api/instance-message', 'POST', error);
    return json({ success: false, error: 'Could not save the message' }, 500);
  }

  await logApiCall(db, '/api/instance-message', 'POST', {
    action: message ? 'set_instance_message' : 'clear_instance_message',
  });
  return json({ success: true, message });
}
