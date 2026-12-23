/** Parts of a table's aggregate, which can each fail alone. Such a part is `null`, never empty. */
import { partErrored, type TableDetail, type TableTag } from './catalog.ts';

export type Branch = [string, { createAt?: number; manifestSize?: number | null }];

export function tagsIn(detail: TableDetail | null): TableTag[] | null {
	return partErrored(detail?.tags)
		? null
		: Object.entries((detail?.tags?.tags ?? {}) as Record<string, TableTag[1]>);
}

/** `createAt` is in seconds, `manifestSize` in bytes. */
export function branchesIn(detail: TableDetail | null): Branch[] | null {
	return partErrored(detail?.branches)
		? null
		: Object.entries((detail?.branches?.branches ?? {}) as Record<string, Branch[1]>);
}
