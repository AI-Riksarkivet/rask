import * as v from 'valibot';
import type { components } from '#lib/api/generated/catalog.ts';
import { mirrors } from '#lib/api/mirrors.ts';

type Wire = components['schemas'];

// The wire schemas of the catalog's `/management/v1/access` doors, which `remote/access.api.ts` calls.

/** The condition stored with a grant. For `non_expired_grant` its context is `grant_time` and
 *  `grant_duration`; `current_time` is supplied by each check. */
export const TupleConditionSchema = mirrors<Wire['TupleCondition']>()(
	v.object({
		name: v.string(),
		context: v.optional(v.record(v.string(), v.unknown()), {}),
	}),
);

/** One stored tuple, as a write or a revoke echoes it. */
export const AccessTupleSchema = mirrors<Wire['AccessTuple']>()(
	v.object({
		user: v.string(), // e.g. user:alice, role:<id>#assignee, namespace:db1
		relation: v.string(), // e.g. owner, can_read_data, parent
		object: v.string(), // e.g. table:<uuid>, warehouse:acme-wh, project:acme
		/** Set when the grant is time-boxed; `null` is a permanent grant. */
		condition: v.optional(v.nullable(TupleConditionSchema), null),
	}),
);
export type AccessTuple = v.InferOutput<typeof AccessTupleSchema>;

/** A tuple as reads and verdicts answer it. */
export const TupleSchema = mirrors<Wire['NamedAccessTuple']>()(
	v.object({
		...AccessTupleSchema.entries,
		/** The current name of a table or namespace, which `object` names by uuid; `null` for any other
		 *  object. */
		name: v.optional(v.nullable(v.string()), null),
		/** When the store took it; absent for one that is no stored tuple. */
		since: v.optional(v.nullable(v.string())),
	}),
);
export type Tuple = v.InferOutput<typeof TupleSchema>;

/** The catalog's own bookkeeping relations. The tuple doors refuse to write or delete one (403), so the
 *  console offers no revoke of it. */
export const BOOKKEEPING_RELATIONS: ReadonlySet<string> = new Set([
	'admin_revision',
	'tuple_migration',
]);

/** The relations that name, on an object, what contains it. */
export const CONTAINED_BY: ReadonlySet<string> = new Set(['parent', 'project']);

/** Takes the right to give access from the owners below it. It is granted to everyone and lets nobody in. */
export const MANAGED_SWITCH = 'managed_access';

/** An object as a person reads it: `<type>:<name>` when the catalog named it, else as written. */
export const namedObject = (object: string, name: string | null | undefined): string =>
	name ? `${object.slice(0, object.indexOf(':'))}:${name}` : object;

export const TuplesPageSchema = mirrors<Wire['AccessTuplesPage']>()(
	v.object({
		tuples: v.array(TupleSchema),
		continuation: v.nullable(v.string()),
	}),
);

export const AccessModelSchema = mirrors<Wire['AccessModelResponse']>()(
	v.object({
		dsl: v.string(), // the checked-in model.fga text
		authorization_model_id: v.string(),
		/** `{condition: {parameter: type}}`, from the compiled model. */
		conditions: v.optional(v.record(v.string(), v.record(v.string(), v.string())), {}),
	}),
);
export type AccessModel = v.InferOutput<typeof AccessModelSchema>;

/** The type names the model declares. An OpenFGA Read needs an object type, so reading everything one user
 *  holds takes one request per type. */
export const parseModelTypes = (dsl: string): string[] => [
	...new Set(
		dsl
			.split('\n')
			.map((line) => /^\s*type\s+(\S+)\s*$/.exec(line)?.[1])
			.filter((t): t is string => t !== undefined),
	),
];

export const CheckVerdictSchema = mirrors<Wire['AccessCheckResult']>()(
	v.object({
		allowed: v.boolean(),
		checked: TupleSchema, // the triple the catalog evaluated
	}),
);
export type CheckVerdict = v.InferOutput<typeof CheckVerdictSchema>;

export const ListObjectsResultSchema = mirrors<Wire['AccessListObjectsResponse']>()(
	v.object({
		objects: v.array(v.string()),
		user: v.string(), // the subject as the catalog resolved it
		relation: v.string(),
		type: v.string(),
		/** The current name of each table or namespace in `objects`, by object. */
		names: v.optional(v.record(v.string(), v.string()), {}),
		/** `objects` may be missing some: the store reached its limit or ran out of time. */
		truncated: v.optional(v.boolean(), false),
	}),
);
export type ListObjectsResult = v.InferOutput<typeof ListObjectsResultSchema>;

export const ListUsersResultSchema = mirrors<Wire['AccessListUsersResponse']>()(
	v.object({
		users: v.array(v.string()), // fully qualified: user:alice, role:validators#assignee, user:*
		object: v.string(),
		/** The current name of `object`, when it is a table or a namespace. */
		name: v.optional(v.nullable(v.string()), null),
		relation: v.string(),
		user_type: v.string(),
		user_relation: v.optional(v.nullable(v.string()), null),
		/** `users` may be missing some: the store reached its limit or ran out of time. */
		truncated: v.boolean(),
		/** Whoever holds a grant on something in the object holds the relation too, and is not in `users`. */
		also_held_beneath: v.optional(v.boolean(), false),
	}),
);
export type ListUsersResult = v.InferOutput<typeof ListUsersResultSchema>;

export const SimulateResultSchema = mirrors<Wire['AccessSimulateResult']>()(
	v.object({
		/** With the hypothetical tuples applied. */
		allowed: v.boolean(),
		/** Without them; equal to `allowed` when they change nothing. */
		baseline: v.boolean(),
		checked: TupleSchema,
		hypothetical: v.array(AccessTupleSchema),
	}),
);
export type SimulateResult = v.InferOutput<typeof SimulateResultSchema>;
