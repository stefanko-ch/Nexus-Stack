/**
 * Which folder names the examples setting can store (#932).
 *
 * Shared by the API, which refuses other names, and the Settings page's
 * build (src/lib/workspace-seeds.ts), which does not offer them.
 */

// `all`, `none` and `unreadable` mean something else in the stored value.
const RESERVED = new Set(['all', 'none', 'unreadable']);

export function isGroupName(name) {
  return typeof name === 'string' && /^[a-z0-9_-]{1,63}$/.test(name) && !RESERVED.has(name);
}
