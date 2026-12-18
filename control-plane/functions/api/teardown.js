/**
 * Trigger Teardown workflow
 * POST /api/teardown
 *
 * Triggers the teardown.yml workflow.
 * Includes validation and error handling.
 */

import { logApiCall, logError } from './_utils/logger.js';
import { dispatchWorkflow, forgeErrorMessage, forgeErrorStatus } from './_utils/forge.js';
import { requireOperator } from './_utils/require-operator.js';
import { TEARDOWN_WORKFLOW } from './_utils/workflow-selection.js';
import { requireSameOrigin } from './_utils/require-same-origin.js';
import { markDispatched } from './_utils/dispatch-marker.js';

export async function onRequestPost(context) {
  const { env, request } = context;
  // Origin before identity: a cross-site submission carries a perfectly
  // valid Access session, so authenticating it first proves nothing.
  const crossSite = requireSameOrigin(request);
  if (crossSite) return crossSite;
  // Operator-level, not admin-only. Users must be able to stop the stack
  // they can start — the asymmetry this replaces let a student begin
  // paying for a server and then wait for somebody else to release it.
  // Guests still cannot: tearing down a stack somebody is working on is
  // not a spectator's call.
  const denial = await requireOperator(env, request);
  if (denial) return denial;

  // Validate environment variables
  if (!env.GITHUB_TOKEN || !env.GITHUB_OWNER || !env.GITHUB_REPO) {
    return new Response(JSON.stringify({
      success: false,
      error: 'Missing required environment variables'
    }), {
      status: 500,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  // Log the API call
  await logApiCall(env.NEXUS_DB, '/api/teardown', 'POST', {
    action: 'trigger_teardown',
    source: 'control-plane-ui',
  });

  try {
    const response = await dispatchWorkflow(env, TEARDOWN_WORKFLOW, { confirm: 'TEARDOWN' });

    if (response.status === 204) {
      // `tracked: false` — marker not stored, so the client keeps its own
      // latch. See spin-up.js for the reasoning.
      const tracked = await markDispatched(env.NEXUS_DB, 'teardown');
      return new Response(JSON.stringify({
        success: true,
        tracked,
        message: 'Teardown workflow triggered successfully'
      }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }

    const errorMessage = await forgeErrorMessage(response, 'Failed to trigger workflow');

    console.error(`Teardown trigger failed: ${response.status} - ${errorMessage}`);

    return new Response(JSON.stringify({
      success: false,
      error: errorMessage
    }), {
      status: forgeErrorStatus(response),
      headers: { 'Content-Type': 'application/json' },
    });
  } catch (error) {
    console.error('Teardown endpoint error:', error);
    return new Response(JSON.stringify({
      success: false,
      error: 'Network error while triggering workflow'
    }), {
      status: 500,
      headers: { 'Content-Type': 'application/json' },
    });
  }
}
