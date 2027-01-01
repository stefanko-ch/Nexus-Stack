/**
 * "Tear down N hours after the spin-up" instead of at a fixed time (#144).
 *
 * D1 config keys:
 * - teardown_after_hours: N. Absent means the fixed daily time.
 * - teardown_due_at: when this stack is due, without any delay. Written by the
 *   Worker at its delay check, every 15 minutes by default, because only it
 *   asks the forge when the last spin-up ended. Absent while nothing runs.
 * - teardown_warned_for: the due time the warning mail went out for. Cleared
 *   when the schedule changes, so that the new one gets its own warning.
 *
 * Twelve hours at most: where the teardown may not be switched off, picking a
 * very long duration must not be a way around that.
 *
 * worker/src/index.js carries its own copy of the parser, for the reason given
 * at its top. Change both together.
 */
export const AFTER_HOURS_KEY = 'teardown_after_hours';
export const DUE_AT_KEY = 'teardown_due_at';
export const WARNED_KEY = 'teardown_warned_for';
export const MAX_AFTER_HOURS = 12;

/** The configured hours, or null for the fixed daily time. */
export function parseAfterHours(value) {
  const hours = Number(value);
  return Number.isInteger(hours) && hours >= 1 && hours <= MAX_AFTER_HOURS ? hours : null;
}

/** The moment of the next teardown, or null while none is due. */
export function nextTeardownAfterHours(dueAt, delayUntil) {
  const due = Date.parse(dueAt ?? '');
  if (!Number.isFinite(due)) return null;
  const delay = Date.parse(delayUntil ?? '');
  return new Date(Number.isFinite(delay) ? Math.max(due, delay) : due);
}

/** What the page shows as time left; never negative. */
export function timeRemainingUntil(date, now = new Date()) {
  const totalMinutes = Math.max(0, Math.floor((date - now) / 60000));
  return { hours: Math.floor(totalMinutes / 60), minutes: totalMinutes % 60, totalMinutes };
}
