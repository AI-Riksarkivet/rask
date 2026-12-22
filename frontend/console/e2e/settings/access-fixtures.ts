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
	[TABLE]: 'db1$t',
	[OTHER_TABLE]: 'db1$u',
	[NAMESPACE]: 'db1',
};

/** `TABLE` for `table:db1$t`. An object without a uuid here stays as it is written. */
export const held = (obj: string): string => {
	const type = obj.slice(0, obj.indexOf(':'));
	const id = obj.slice(obj.indexOf(':') + 1);
	return Object.keys(NAMES).find((o) => o.startsWith(`${type}:`) && NAMES[o] === id) ?? obj;
};

/** The tuple as the catalog answers it, with the object's name added. */
export const answered = (t: FixtureTuple): FixtureTuple => {
	const object = held(t.object);
	return { ...t, user: held(t.user), object, name: NAMES[object] ?? null };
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
			context: { grant_time: '2026-07-29T09:00:00Z', grant_duration: '4h' },
		},
	},
];

export const DSL = `model
  schema 1.1

type user

type namespace
  relations
    define parent: [warehouse, namespace]
    define owner: [user, role#assignee] or owner from parent
    define reader: [user, role#assignee] or owner

type table
  relations
    define parent: [namespace]
    define owner: [user, role#assignee] or owner from parent
    define reader: [user, role#assignee] or owner
    define can_read_data: reader
`;

export const MODEL_CONDITIONS = {
	non_expired_grant: {
		current_time: 'timestamp',
		grant_time: 'timestamp',
		grant_duration: 'duration',
	},
};

const leaf = (over: Record<string, unknown> = {}) => ({
	users: null,
	computed: null,
	tuple_to_userset: null,
	expanded: null,
	continues: null,
	...over,
});

const node = (name: string, over: Record<string, unknown> = {}) => ({
	name,
	leaf: null,
	union: null,
	intersection: null,
	difference: null,
	truncated: null,
	cycle: null,
	...over,
});

// The catalog's answer at a depth of 2 or more: the `expanded` child of a `tuple_to_userset` leaf is the tree of the parent
// object.
export const EXPAND_TREE = node(`${TABLE}#can_read_data`, {
	union: [
		node('from-parent', {
			leaf: leaf({
				tuple_to_userset: { tupleset: `${TABLE}#parent`, computed: ['owner'] },
				expanded: [node(`${NAMESPACE}#owner`, { leaf: leaf({ users: ['user:alice'] }) })],
			}),
		}),
	],
});
