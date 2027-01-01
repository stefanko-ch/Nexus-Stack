/**
 * Get infrastructure information
 * GET /api/info
 *
 * Returns server info, time information, scheduled teardown details, and workflow details
 * Configuration stored in Cloudflare D1 database
 */
import { listWorkflowRunsUntil } from './_utils/forge.js';
import { SPINUP_WORKFLOW, TEARDOWN_WORKFLOW } from './_utils/workflow-selection.js';
import { timeInTimezoneToUTC } from './_utils/timezone.js';
import {
  AFTER_HOURS_KEY,
  DUE_AT_KEY,
  nextTeardownAfterHours,
  parseAfterHours,
  timeRemainingUntil,
} from './_utils/teardown-after-hours.js';
import { requireViewer } from './_utils/require-viewer.js';

// D1 Helper Functions
async function getConfig(db, key, defaultValue = null) {
  try {
    const result = await db.prepare('SELECT value FROM config WHERE key = ?').bind(key).first();
    return result ? result.value : defaultValue;
  } catch {
    return defaultValue;
  }
}

export async function onRequestGet(context) {
  const { env, request } = context;

  // Server type, location, teardown schedule and workflow detail are
  // deployment state: readable by anyone on the Access whitelist — the
  // dashboard needs it on first paint — and by nobody else.
  const denial = await requireViewer(env, request);
  if (denial) return denial;

  // Validate environment variables
  const missing = [];
  if (!env.GITHUB_TOKEN) missing.push('GITHUB_TOKEN');
  if (!env.GITHUB_OWNER) missing.push('GITHUB_OWNER');
  if (!env.GITHUB_REPO) missing.push('GITHUB_REPO');

  if (missing.length > 0) {
    return new Response(JSON.stringify({
      success: false,
      error: `Missing required environment variables: ${missing.join(', ')}`
    }), {
      status: 500,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  try {
    const info = {
      server: {},
      time: {},
      scheduledTeardown: {},
      workflows: {},
    };

    // Get server info from D1 config (primary) or env vars (fallback)
    let serverType = null;
    let serverLocation = null;
    let domain = null;
    let lastSpinUp = null;
    let lastTeardown = null;
    let hostOs = null;
    let hostDiskGb = null;
    let hostDocker = null;

    if (env.NEXUS_DB) {
      serverType = await getConfig(env.NEXUS_DB, 'server_type', null);
      serverLocation = await getConfig(env.NEXUS_DB, 'server_location', null);
      domain = await getConfig(env.NEXUS_DB, 'domain', null);
      lastSpinUp = await getConfig(env.NEXUS_DB, 'last_spin_up', null);
      lastTeardown = await getConfig(env.NEXUS_DB, 'last_teardown', null);
      // Host facts, collected over ssh during the last spin-up. Absent
      // when that lookup failed or on a stack deployed before this
      // existed — the UI renders those as "—" rather than guessing.
      hostOs = await getConfig(env.NEXUS_DB, 'host_os', null);
      hostDiskGb = await getConfig(env.NEXUS_DB, 'host_disk_gb', null);
      hostDocker = await getConfig(env.NEXUS_DB, 'host_docker', null);
    }

    // Fallback to env vars if D1 doesn't have values
    if (!serverType) serverType = env.SERVER_TYPE || null;
    if (!serverLocation) serverLocation = env.SERVER_LOCATION || null;
    if (!domain) domain = env.DOMAIN || null;

    // Validate domain as a hostname to prevent HTML/attribute injection
    // when the UI interpolates it into hrefs. Allows alphanumerics, dots,
    // and hyphens (standard DNS label characters); rejects scheme, slash,
    // whitespace, quotes, or any other structural characters.
    if (domain && !/^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$/i.test(domain)) {
      domain = null;
    }

    // Allowlist subdomain separator to prevent HTML/attribute injection
    // when the UI concatenates this value into stack link hrefs.
    const rawSeparator = env.SUBDOMAIN_SEPARATOR;
    const subdomainSeparator = (rawSeparator === '.' || rawSeparator === '-') ? rawSeparator : '.';

    info.server = {
      type: serverType,
      location: serverLocation,
      domain: domain,
      subdomainSeparator,
      lastSpinUp: lastSpinUp,
      lastTeardown: lastTeardown,
      // Read from the box itself rather than derived from the server
      // type: what is running, not what the type is documented to have.
      os: hostOs,
      diskGb: hostDiskGb,
      docker: hostDocker,
    };

    // Get scheduled teardown config from D1
    if (env.NEXUS_DB) {
      const enabled = await getConfig(env.NEXUS_DB, 'teardown_enabled', 'true');
      const timezone = await getConfig(env.NEXUS_DB, 'teardown_timezone', 'Europe/Zurich');
      const teardownTime = await getConfig(env.NEXUS_DB, 'teardown_time', '22:00');
      const delayUntil = await getConfig(env.NEXUS_DB, 'delay_until', null);

      info.scheduledTeardown = {
        enabled: enabled === 'true',
        timezone,
        teardownTime,
        delayUntil,
      };

      const teardownAfterHours = parseAfterHours(await getConfig(env.NEXUS_DB, AFTER_HOURS_KEY, null));
      info.scheduledTeardown.teardownAfterHours = teardownAfterHours;

      // Calculate next teardown time
      if (enabled === 'true' && teardownAfterHours) {
        const dueAt = await getConfig(env.NEXUS_DB, DUE_AT_KEY, null);
        const next = nextTeardownAfterHours(dueAt, delayUntil);
        info.scheduledTeardown.nextTeardown = next ? next.toISOString() : null;
        info.scheduledTeardown.delayed = next !== null && next > new Date(dueAt);
        info.scheduledTeardown.timeRemaining = next ? timeRemainingUntil(next) : null;
      } else if (enabled === 'true') {
        // Validate teardownTime format
        const timeFormatRegex = /^([0-1][0-9]|2[0-3]):[0-5][0-9]$/;
        if (!timeFormatRegex.test(teardownTime)) {
          // Log warning for invalid format
          console.warn(`Invalid teardown_time format in D1: "${teardownTime}". Expected HH:MM format. Skipping next teardown calculation.`);
          // Skip calculation if invalid format
          info.scheduledTeardown.nextTeardown = null;
          info.scheduledTeardown.timeRemaining = null;
        } else {
          const now = new Date();

          // Convert configured time in timezone to UTC
          let nextTeardown = timeInTimezoneToUTC(teardownTime, timezone);

          // If the time has already passed today, move to tomorrow
          if (nextTeardown <= now) {
            const tomorrow = new Date(nextTeardown);
            tomorrow.setUTCDate(tomorrow.getUTCDate() + 1);
            nextTeardown = timeInTimezoneToUTC(teardownTime, timezone, tomorrow);
          }

          // Apply delay if exists
          if (delayUntil) {
            const delayDate = new Date(delayUntil);
            if (delayDate > nextTeardown) {
              info.scheduledTeardown.nextTeardown = delayDate.toISOString();
              info.scheduledTeardown.delayed = true;
            } else {
              info.scheduledTeardown.nextTeardown = nextTeardown.toISOString();
              info.scheduledTeardown.delayed = false;
            }
          } else {
            info.scheduledTeardown.nextTeardown = nextTeardown.toISOString();
            info.scheduledTeardown.delayed = false;
          }

          // Calculate time remaining
          const timeRemaining = new Date(info.scheduledTeardown.nextTeardown) - now;
          const hoursRemaining = Math.floor(timeRemaining / (1000 * 60 * 60));
          const minutesRemaining = Math.floor((timeRemaining % (1000 * 60 * 60)) / (1000 * 60));
          info.scheduledTeardown.timeRemaining = {
            hours: hoursRemaining,
            minutes: minutesRemaining,
            totalMinutes: Math.floor(timeRemaining / (1000 * 60)),
          };
        }
      }
    }

    // Get workflow details from the forge's Actions API
    // Read on until a successful spin-up turns up. Twenty runs, the old
    // window, are used up by the CI of two or three pull requests.
    const isSpinUp = (r) =>
      (r.path && r.path.includes(SPINUP_WORKFLOW)) ||
      (r.name && (r.name.includes('Spin Up') || r.name.includes('Spin-Up')));
    const listed = await listWorkflowRunsUntil(env, {
      maxPages: 5,
      enough: (runs) => runs.some((r) => isSpinUp(r) && r.conclusion === 'success'),
    });

    if (listed.ok) {
      const runs = listed.runs;

      // Find last successful spin-up (preferred) or setup
      const lastSpinUp = runs.find((r) => isSpinUp(r) && r.conclusion === 'success');

      const lastSetup = runs.find(r =>
        ((r.path && r.path.includes('setup-control-plane.yaml')) ||
         (r.name && r.name.includes('Setup'))) &&
        r.conclusion === 'success'
      );

      // Find last successful teardown
      const lastTeardown = runs.find(r =>
        ((r.path && r.path.includes(TEARDOWN_WORKFLOW)) ||
         (r.name && r.name.includes('Teardown'))) &&
        r.conclusion === 'success'
      );

      const deploySource = lastSpinUp || lastSetup;

      if (deploySource) {
        const deployTime = new Date(deploySource.updated_at);
        const now = new Date();
        const uptimeMs = now - deployTime;
        const uptimeHours = Math.floor(uptimeMs / (1000 * 60 * 60));
        const uptimeDays = Math.floor(uptimeHours / 24);
        const uptimeMinutes = Math.floor((uptimeMs % (1000 * 60 * 60)) / (1000 * 60));

        info.time = {
          lastDeploy: deploySource.updated_at,
          lastTeardown: lastTeardown ? lastTeardown.updated_at : null,
          uptime: {
            days: uptimeDays,
            hours: uptimeHours % 24,
            minutes: uptimeMinutes,
            totalHours: uptimeHours,
          },
        };

        info.workflows = {
          lastDeploy: deploySource ? {
            time: deploySource.updated_at,
            status: deploySource.status,
            conclusion: deploySource.conclusion,
            url: deploySource.html_url,
          } : null,
          lastSetup: lastSetup ? {
            time: lastSetup.updated_at,
            status: lastSetup.status,
            conclusion: lastSetup.conclusion,
            url: lastSetup.html_url,
          } : null,
          lastSpinUp: lastSpinUp ? {
            time: lastSpinUp.updated_at,
            status: lastSpinUp.status,
            conclusion: lastSpinUp.conclusion,
            url: lastSpinUp.html_url,
          } : null,
          lastTeardown: lastTeardown ? {
            time: lastTeardown.updated_at,
            status: lastTeardown.status,
            conclusion: lastTeardown.conclusion,
            url: lastTeardown.html_url,
          } : null,
        };
      }
    }

    return new Response(JSON.stringify({
      success: true,
      info,
    }), {
      headers: {
        'Content-Type': 'application/json',
        'Cache-Control': 'no-cache, no-store, must-revalidate',
      },
    });
  } catch (error) {
    console.error('Info endpoint error:', error);
    return new Response(JSON.stringify({
      success: false,
      error: 'Internal server error'
    }), {
      status: 500,
      headers: { 'Content-Type': 'application/json' },
    });
  }
}
