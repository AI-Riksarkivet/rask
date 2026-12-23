// The maintenance policy's wire schemas, and a policy form's draft made into a request body.
import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';
import { catalogPath } from '#lib/catalog-trail.ts';
import { plural } from '#lib/plural.ts';

/** The body of a `policy/set`, for a table, a namespace or a project. The catalog keeps the stored value of a
 *  field that is left out, erases a number sent as `null` and refuses a switch sent as `null`, so none has a
 *  default here and only a number may be `null`. */
export const PolicySetSchema = v.object({
	compact_enabled: v.optional(v.boolean()),
	cleanup_enabled: v.optional(v.boolean()),
	optimize_indices_enabled: v.optional(v.boolean()),
	compact_interval_hours: v.optional(v.nullable(v.number())),
	retain_versions: v.optional(v.nullable(v.number())),
	retention_days: v.optional(v.nullable(v.number())),
	target_rows_per_fragment: v.optional(v.nullable(v.number())),
});
export type PolicySetBody = v.InferOutput<typeof PolicySetSchema>;

const PolicyKindSchema = v.picklist(['table', 'namespace', 'project']);

/** What maintenance applies to a table now, the estate's default standing in for what its policy leaves out,
 *  except for the days where the policy sets only `retain_versions`. */
const EffectivePolicySchema = mirrors<components['schemas']['EffectivePolicy']>()(
	v.object({
		/** Whose policy it is; absent when only the estate's defaults apply. */
		kind: v.optional(v.nullable(PolicyKindSchema)),
		id: v.optional(v.nullable(v.string())),
		/** Absent when only `retain_versions` bounds the versions. */
		retention_days: v.optional(v.nullable(v.number())),
		retain_versions: v.optional(v.nullable(v.number())),
		compact_enabled: v.optional(v.boolean(), true),
		compact_interval_hours: v.optional(v.nullable(v.number())),
		target_rows_per_fragment: v.optional(v.nullable(v.number())),
		cleanup_enabled: v.optional(v.boolean(), true),
		optimize_indices_enabled: v.optional(v.boolean(), true),
	}),
);
export type EffectivePolicy = v.InferOutput<typeof EffectivePolicySchema>;

/** One stored policy record. The catalog leaves a null field out of its answer. */
export const PolicyResponseSchema = mirrors<components['schemas']['PolicyResponse']>()(
	v.object({
		kind: PolicyKindSchema,
		id: v.string(),
		/** Absent on a project's record. */
		uuid: v.optional(v.nullable(v.string())),
		set: v.literal(true),
		buckets: v.optional(v.nullable(v.array(v.string()))),
		retention_days: v.optional(v.nullable(v.number())),
		retain_versions: v.optional(v.nullable(v.number())),
		compact_enabled: v.optional(v.boolean(), true),
		compact_interval_hours: v.optional(v.nullable(v.number())),
		target_rows_per_fragment: v.optional(v.nullable(v.number())),
		cleanup_enabled: v.optional(v.boolean(), true),
		optimize_indices_enabled: v.optional(v.boolean(), true),
		/** Answered only where one table's policy is described. */
		effective: v.optional(v.nullable(EffectivePolicySchema)),
	}),
);

/** A describe's answer for an object that holds no policy. */
const PolicyUnsetSchema = mirrors<components['schemas']['PolicyUnset']>()(
	v.object({
		kind: PolicyKindSchema,
		id: v.string(),
		uuid: v.optional(v.nullable(v.string())),
		set: v.literal(false),
		/** Answered only for a table. */
		effective: v.optional(v.nullable(EffectivePolicySchema)),
	}),
);

export const PolicyDescribeSchema = v.variant('set', [PolicyResponseSchema, PolicyUnsetSchema]);

/** Every policy in force inside a project: its own, and those of the namespaces and tables whose names
 *  begin with one of `warehouses`. */
export const ProjectPoliciesSchema = mirrors<components['schemas']['ProjectPoliciesResponse']>()(
	v.object({
		project: v.string(),
		buckets: v.array(v.string()),
		warehouses: v.array(v.string()),
		policies: v.array(PolicyResponseSchema),
	}),
);

export const PolicyDeleteSchema = mirrors<components['schemas']['PolicyDeleteResponse']>()(
	v.object({
		status: v.literal('deleted'),
		kind: v.picklist(['table', 'namespace', 'project']),
		id: v.string(),
	}),
);

export type Policy = v.InferOutput<typeof PolicyResponseSchema>;
export type ProjectPolicies = v.InferOutput<typeof ProjectPoliciesSchema>;
export type PolicyDelete = v.InferOutput<typeof PolicyDeleteSchema>;

/** Which policy governs a table, as a sentence. */
export function governedBy({ kind, id }: EffectivePolicy): string {
	if (kind === 'table') return 'Its own policy applies.';
	if (kind === 'namespace') return `The policy of namespace ${catalogPath(id ?? '')} applies.`;
	if (kind === 'project') return `The policy of project ${id} applies.`;
	return 'No policy covers it, so the estate’s defaults apply.';
}

/** Which old versions a policy keeps, as a sentence. */
export function keptInWords({
	cleanup_enabled: cleanup,
	retention_days: days,
	retain_versions: newest,
}: Pick<EffectivePolicy, 'cleanup_enabled' | 'retention_days' | 'retain_versions'>): string {
	if (!cleanup || (!days && !newest)) return 'Every version is kept.';
	if (!days)
		return newest === 1
			? 'Only the newest version is kept.'
			: `Only the newest ${plural(newest ?? 1, 'version')} are kept.`;
	const age = `A version is kept for ${plural(days, 'day')}`;
	return newest ? `${age}, and the newest ${newest} whatever their age.` : `${age}.`;
}

/** What a policy never removes, whatever it says of age and number. */
export const ALWAYS_KEPT =
	'The newest version stays, and so does one that a tag names or a branch starts from.';

/** A policy form's fields; null, which Svelte binds for an empty number field, is one left empty. `interval` is in
 *  hours, `target` in rows per fragment. */
export interface PolicyDraft {
	retention_days: number | null;
	retain_versions: number | null;
	interval: number | null;
	target: number | null;
	enabled: boolean;
}

/** The form as it opens on the stored policy, or on none. A default is not filled in, because saving would store it as
 *  if the person had set it. */
export function policyDraftOf(stored: Policy | null): PolicyDraft {
	return {
		retention_days: stored?.retention_days ?? null,
		retain_versions: stored?.retain_versions ?? null,
		interval: stored?.compact_interval_hours ?? null,
		target: stored?.target_rows_per_fragment ?? null,
		enabled: stored?.compact_enabled ?? true,
	};
}

/**
 * The form's draft as a request body. A field the person emptied is sent as null, which erases its stored value.
 * One that was empty when the form `opened` is left out, so that a value someone else stored meanwhile is kept.
 *
 * The three step flags all follow `enabled`. Cleanup deletes old versions, so it must not run where
 * maintenance is turned off.
 */
export function policyRequestFrom(draft: PolicyDraft, opened: PolicyDraft): PolicySetBody {
	const body: PolicySetBody = {
		compact_enabled: draft.enabled,
		cleanup_enabled: draft.enabled,
		optimize_indices_enabled: draft.enabled,
	};
	const sent = (now: number | null, before: number | null): boolean =>
		now != null || before != null;
	if (sent(draft.retention_days, opened.retention_days))
		body.retention_days = draft.retention_days ?? null;
	if (sent(draft.retain_versions, opened.retain_versions))
		body.retain_versions = draft.retain_versions ?? null;
	if (sent(draft.interval, opened.interval)) body.compact_interval_hours = draft.interval ?? null;
	if (sent(draft.target, opened.target)) body.target_rows_per_fragment = draft.target ?? null;
	return body;
}
