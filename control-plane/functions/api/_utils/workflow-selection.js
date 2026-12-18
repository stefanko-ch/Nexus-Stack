/**
 * The lifecycle workflows the Control Plane dispatches.
 *
 * There is one pair: teardown.yml destroys the stack, spin-up.yml rebuilds
 * it from ubuntu-26.04, and the R2 persistence layer carries the covered
 * data across. A second pair built on Hetzner disk snapshots
 * (teardown-snapshot.yml / spin-up-snapshot.yml, selected by the D1 key
 * `lifecycle_mode`) was removed; `schema.sql` deletes that key, and nothing
 * reads it any more, so a stack whose row still says `snapshot` is handled
 * exactly like every other stack.
 *
 * WHY CONSTANTS: the names are interpolated into a GitHub API URL path
 * (`/actions/workflows/<name>/dispatches`). Keeping them as literals here
 * means no database value ever reaches that path.
 */

export const TEARDOWN_WORKFLOW = 'teardown.yml';
export const SPINUP_WORKFLOW = 'spin-up.yml';
