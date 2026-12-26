/**
 * The example folders the Settings page offers (#932).
 *
 * Read from the repository at build time, so a new folder under
 * examples/workspace-seeds/ appears without a change here. The build runs
 * in control-plane/ of a full checkout (spin-up.yml and
 * setup-control-plane.yaml).
 */
import { existsSync, readdirSync } from 'node:fs';
import { resolve } from 'node:path';

import { isGroupName } from '../../functions/api/_utils/seed-group-name.js';

export interface SeedGroup {
	name: string;
	files: number;
}

const root = resolve(process.cwd(), '..', 'examples', 'workspace-seeds');

function countFiles(dir: string): number {
	return readdirSync(dir, { withFileTypes: true, recursive: true }).filter(
		// `.gitkeep` and the like are placeholders, not examples.
		(entry) => entry.isFile() && !entry.name.startsWith('.'),
	).length;
}

function readGroups(): SeedGroup[] {
	if (!existsSync(root)) {
		// A fork may have dropped its examples. The page then offers all
		// or none, which is still correct.
		console.warn(`${root} not found; Settings offers no example folders to choose from.`);
		return [];
	}
	return readdirSync(root, { withFileTypes: true })
		.filter((entry) => entry.isDirectory())
		.filter((entry) => {
			// The API would refuse to save it, so do not offer it.
			const usable = isGroupName(entry.name);
			if (!usable) console.warn(`Example folder "${entry.name}" cannot be chosen: its name must be 1-63 of a-z, 0-9, - and _, and not all, none or unreadable.`);
			return usable;
		})
		.map((entry) => ({ name: entry.name, files: countFiles(resolve(root, entry.name)) }))
		.sort((a, b) => a.name.localeCompare(b.name));
}

export const seedGroups: SeedGroup[] = readGroups();
