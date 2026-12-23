// The grants that `../mock-catalog.ts` answers and `access.spec.ts` expects.

export type FixtureTuple = {
	user: string;
	relation: string;
	object: string;
	condition?: { name: string; context: Record<string, unknown> };
	name?: string | null;
};

// OpenFGA knows a table or a namespace by its uuid. The catalog takes a name as well, and answers the uuid with the
// current name beside it.
export const TABLE = 'table:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d01';
export const OTHER_TABLE = 'table:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d02';
const NAMESPACE = 'namespace:6f0c2f3e-1b7a-4c41-9d3e-0a6f2b8c1d03';
export const NAMES: Readonly<Record<string, string>> = {
	[TABLE]: 'acme$gold$orders',
	[OTHER_TABLE]: 'acme$gold$returns',
	[NAMESPACE]: 'acme$gold',
};

/** `TABLE` for `table:acme$gold$orders`. An object without a uuid here stays as it is written. */
export const held = (obj: string): string => {
	const type = obj.slice(0, obj.indexOf(':'));
	const id = obj.slice(obj.indexOf(':') + 1);
	return Object.keys(NAMES).find((o) => o.startsWith(`${type}:`) && NAMES[o] === id) ?? obj;
};

/** The tuple as the catalog answers it: a bare id is a person, and the object's name is added. */
export const answered = (t: FixtureTuple): FixtureTuple => {
	const object = held(t.object);
	const user = t.user.includes(':') ? held(t.user) : `user:${t.user}`;
	return { ...t, user, object, name: NAMES[object] ?? null };
};

export const TUPLES: FixtureTuple[] = [
	{ user: 'user:alice', relation: 'owner', object: TABLE },
	{ user: 'user:bob', relation: 'reader', object: TABLE },
	{ user: NAMESPACE, relation: 'parent', object: TABLE },
	// A grant that expires, which the graph draws as a dashed line.
	{
		user: 'user:contractor',
		relation: 'reader',
		object: TABLE,
		condition: {
			name: 'non_expired_grant',
			context: { grant_time: '2023-07-29T09:00:00Z', grant_duration: '4h' },
		},
	},
];

export const DSL = `model
  schema 1.1

type user

type role
  relations
    define project: [project]
    define assignee: [user, role#assignee]

type project
  relations
    define admin: [user, role#assignee]

type warehouse
  relations
    define owner: [user, role#assignee]
    define writer: [user, role#assignee, user with non_expired_grant] or owner

type namespace
  relations
    define parent: [warehouse, namespace]
    define child: [namespace, table]
    define owner: [user, role#assignee] or owner from parent
    define reader: [user, role#assignee] or owner
    define tagger: [user, role#assignee] or owner
    define can_get_metadata: reader or can_get_metadata from child

type table
  relations
    define parent: [namespace]
    define owner: [user, role#assignee] or owner from parent
    define reader: [user, role#assignee, user with non_expired_grant] or owner
    define tagger: [user, role#assignee] or owner
    define can_get_metadata: reader
    define can_read_data: reader
`;

export const MODEL_CONDITIONS = {
	non_expired_grant: {
		current_time: 'timestamp',
		grant_time: 'timestamp',
		grant_duration: 'duration',
	},
};

/** Whether these grants alone let someone do it, by the model in `DSL`. The timed grants of the tests have all ended. */
export function allows(
	tuples: readonly FixtureTuple[],
	{ user, relation, object }: Pick<FixtureTuple, 'user' | 'relation' | 'object'>,
): boolean {
	const holds = (level: string, on: string): boolean =>
		tuples.some((t) => t.user === user && t.relation === level && t.object === on && !t.condition);
	const owns = (on: string): boolean =>
		holds('owner', on) ||
		tuples.some((t) => t.relation === 'parent' && t.object === on && owns(t.user));
	const reads = (on: string): boolean => holds('reader', on) || owns(on);
	/** The model reads what is in a container from its `child` tuples; the tests store only the `parent` of each. */
	const sees = (on: string): boolean =>
		reads(on) || tuples.some((t) => t.relation === 'parent' && t.user === on && sees(t.object));
	if (relation === 'can_get_metadata') return sees(object);
	if (relation === 'reader' || relation === 'can_read_data') return reads(object);
	return holds(relation, object) || owns(object);
}
