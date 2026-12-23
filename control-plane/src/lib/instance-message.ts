/**
 * The message a stack shows on every page when none is set in Settings
 * (#1046). Baked in at build time from the STACK_MESSAGE repository
 * variable, the same way as STACK_LABEL (see stack-identity.ts).
 *
 * This is the path for someone who runs many stacks: one repository
 * variable per stack, no sign-in to each panel. A message saved in
 * Settings lives in D1 and wins, because it is the more specific one and
 * takes effect at once.
 */

// Keep equal to MAX_MESSAGE_LENGTH in functions/api/instance-message.js.
export const MAX_MESSAGE_LENGTH = 300;

const raw = (process.env.STACK_MESSAGE ?? '').replace(/\r\n?/g, '\n').trim();

if (raw.length > MAX_MESSAGE_LENGTH) {
	// Cut rather than refused: failing here would fail the deploy over a
	// notice.
	console.warn(
		`STACK_MESSAGE has ${raw.length} characters; only the first ${MAX_MESSAGE_LENGTH - 1} are shown.`,
	);
}

/** Empty means "no default message". */
export const defaultMessage: string =
	raw.length > MAX_MESSAGE_LENGTH
		? // The second step drops half an emoji that the cut may leave behind.
			`${raw.slice(0, MAX_MESSAGE_LENGTH - 1).replace(/[\uD800-\uDBFF]$/, '')}…`
		: raw;
