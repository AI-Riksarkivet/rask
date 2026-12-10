/**
 * A VERSION'S RUN (ADR 0231): the commit the catalog recorded behind one version of a table, as its
 * `provenance` door answers the reader: who made it, under which job and run, when, and the tables it
 * declared it read, each at the version and on the branch it read. An input the reader may not see is
 * left out by the catalog, which then answers `complete: false`.
 */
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

export const VersionProvenanceSchema = mirrors<components['schemas']['VersionProvenance']>()(
	v.object({
		table: v.string(),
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

/** The problem the door answers for a version it recorded no commit of: one written before the catalog
 *  kept provenance, or through no door that records it. */
const NO_RECORDED_COMMIT = 'https://lance.org/problems/tableversionnotfounderror';

/** Whether a failed provenance read means the catalog recorded no commit of that version. */
export function noRecordedCommit(failure: { status: number; type?: string }): boolean {
	return failure.status === 404 && failure.type === NO_RECORDED_COMMIT;
}

/** The search (after its `?`) that opens a table's page on its Versions tab with `version` (on
 *  `branch`, absent for main) selected: the commit log reads its selection from these parameters. */
export function versionSearch(version: number, branch?: string | null): string {
	const params = new URLSearchParams({ tab: 'versions', version: String(version) });
	if (branch) params.set('branch', branch);
	return params.toString();
}
