import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';

const ProvenanceInputSchema = mirrors<components['schemas']['ProvenanceInput']>()(
	v.object({
		uuid: v.string(),
		name: v.string(),
		standing: v.boolean(),
		version: v.number(),
		branch: v.optional(v.nullable(v.string())),
	}),
);

/** The commit behind one version of a table, and the tables it says it read. An input the reader may not see is
 *  left out, and `complete` is then false. */
export const VersionProvenanceSchema = mirrors<components['schemas']['VersionProvenance']>()(
	v.object({
		table: v.string(),
		uuid: v.string(),
		version: v.number(),
		branch: v.optional(v.nullable(v.string())),
		operation: v.string(),
		author: v.optional(v.nullable(v.string())),
		job: v.optional(v.nullable(v.string())),
		job_namespace: v.optional(v.nullable(v.string())),
		run_id: v.optional(v.nullable(v.string())),
		committed_at: v.string(),
		inputs: v.array(ProvenanceInputSchema),
		complete: v.boolean(),
	}),
);
export type VersionProvenance = v.InferOutput<typeof VersionProvenanceSchema>;

/** The problem type of a version whose commit the catalog did not record. */
const NO_RECORDED_COMMIT = 'https://lance.org/problems/tableversionnotfounderror';

export function noRecordedCommit(failure: { status: number; type?: string }): boolean {
	return failure.status === 404 && failure.type === NO_RECORDED_COMMIT;
}

/** The spec's code for a branch that the table does not have. */
const NO_SUCH_BRANCH = 22;

export const branchIsGone = ({ code }: { code?: number }): boolean => code === NO_SUCH_BRANCH;

/** `v7`, or `v7 on exp` for a version of a branch, which counts its versions on its own. */
export const versionName = (version: number, branch?: string | null): string =>
	`v${version}${branch ? ` on ${branch}` : ''}`;

/** The commit a table's address names, `null` where it names none; `branch` is absent for main. */
export function commitIn(
	params: Pick<URLSearchParams, 'get'>,
): { version: number; branch?: string } | null {
	const version = params.get('version');
	const branch = params.get('branch');
	if (version === null || !/^\d+$/.test(version)) return null;
	return { version: Number(version), ...(branch ? { branch } : {}) };
}

/** The query, without its `?`, that opens a table's page with `version` selected; leave `branch` out for main. */
export function versionSearch(version: number, branch?: string | null): string {
	const params = new URLSearchParams({ tab: 'versions', version: String(version) });
	if (branch) params.set('branch', branch);
	return params.toString();
}
