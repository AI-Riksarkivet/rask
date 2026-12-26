import * as v from 'valibot';
import { query } from '#lib/reads.svelte.ts';
import type { ApiFailure, ApiResult } from '#lib/api/client.ts';
import {
	fetchAccess,
	fetchAccessGraph,
	fetchDeclaredGrants,
	fetchManagedAccess,
	hasDeclaredGrants,
} from '#lib/data/remote/access-objects.api.ts';
import type { AccessGraph, AccessList, GrantKind } from '#lib/data/namespace.ts';
import { fetchWarehouse } from '#lib/data/remote/warehouses.api.ts';
import { fetchRights, REFUSED, rightsOn } from '#lib/remote/my-permissions.svelte.ts';
import { fetchProjectRole, roleIdOf } from '#lib/remote/people.api.ts';
import { CONTAINED_BY } from '../access.ts';
import { levelName, levelsOf, refusalReason, type Level } from './levels.ts';
import { isGrantee, principalKey } from './principal.ts';
import { roleIdInShort } from './way-words.ts';
import type { AccessFacts, Listed, RoleFacts, StoredGrant } from './ways.ts';

/** Something that could not be read, and why. */
export type Unread = { what: string; why: string };

/** Who can reach one object, as its Access page shows it. */
export type Reach = {
	/** `null` when no project owns the object, or its project could not be read. */
	project: string | null;
	facts: AccessFacts;
	/** Who may do each action, by the action's name. */
	holders: ApiResult<ReadonlyMap<string, Listed>>;
	/** The catalog cut one of those lists short, so there may be more people. */
	truncated: boolean;
	/** Whoever has access to something in the object sees the object too, and is not among `holders`. */
	seenFromInside: boolean;
	/** What the reader may do on the object, by the action's name. */
	mine: ApiResult<Readonly<Record<string, boolean>>>;
	/** What could hide a reason why someone can reach the object. */
	unread: readonly Unread[];
	/** The requests behind this that failed, for the data layer, which looks for one that got no answer. */
	failed: readonly ApiFailure[];
};

/** A role can hold a role, and the catalog refuses a longer chain. */
export const MOST_NESTED = 10;

/** The right that a kind's `access/list` and `access/graph` ask. */
const REVIEWS = {
	table: 'can_review_access',
	namespace: 'can_review_access',
	warehouse: 'can_read_assignments',
	project: 'can_read_assignments',
} as const satisfies Record<GrantKind, string>;

/** The rights that `readLevel` asks for on a container. */
const ABOVE: Readonly<Record<GrantKind, readonly string[]>> = {
	table: [],
	namespace: ['can_get_metadata', 'can_review_access', 'can_read_assignments'],
	warehouse: ['can_get_metadata', 'can_read_assignments'],
	project: ['can_read_assignments'],
};

function grantsIn(graph: AccessGraph, at: number, declared: ReadonlySet<string>): StoredGrant[] {
	return graph.edges
		.filter(
			(e) =>
				e.target === graph.object &&
				e.source !== graph.object &&
				!CONTAINED_BY.has(e.relation) &&
				isGrantee(e.source),
		)
		.map((e): StoredGrant => {
			const subject = principalKey(e.source);
			return {
				at,
				subject,
				rung: e.relation,
				since: e.since ?? null,
				expiresAt: e.expires_at ?? null,
				declared: declared.has(`${subject} ${e.relation}`),
			};
		});
}

/** Takes the answer to a request, and keeps it where it is a failure. */
type Note = (answer: ApiResult<unknown> | null) => void;

type LevelRead = { grants: StoredGrant[]; managed: boolean; unread: Unread[] };

/** Whether to ask a door that wants the right on the object. */
type May = (level: Level, right: string) => boolean;

async function readLevel(level: Level, at: number, may: May, note: Note): Promise<LevelRead> {
	const where = at === 0 ? `this ${level.kind}` : `${level.kind} ${levelName(level)}`;
	const { kind, id } = level;
	const [graph, switched, git] = await Promise.all([
		may(level, REVIEWS[kind]) ? fetchAccessGraph(level) : REFUSED,
		kind !== 'namespace' && kind !== 'warehouse'
			? null
			: may(level, 'can_get_metadata')
				? fetchManagedAccess({ kind, id })
				: REFUSED,
		// A reader who may not read the declaration sees a declared grant as any other.
		hasDeclaredGrants(kind) && may(level, 'can_read_assignments')
			? fetchDeclaredGrants({ kind, id })
			: null,
	]);
	for (const answer of [graph, switched, git]) note(answer);
	const declared = new Set(
		(git?.ok ? git.data : []).map((g) => `${principalKey(g.grantee)} ${g.relation}`),
	);
	const unread: Unread[] = [];
	if (!graph.ok)
		unread.push({
			what: `the grants on ${where}`,
			why: refusalReason(graph.status, graph.detail),
		});
	else if (switched?.ok === false)
		unread.push({
			what: `whether owners in ${where} may give access`,
			why: refusalReason(switched.status, switched.detail),
		});
	return {
		grants: graph.ok ? grantsIn(graph.data, at, declared) : [],
		// The switch can be read by many who may not read the grants.
		managed: switched?.ok === true && switched.data.managed_access,
		unread,
	};
}

const rolesNamed = (subjects: readonly string[]): string[] => [
	...new Set(subjects.map(roleIdOf).filter((role) => role !== null)),
];

/** The roles that some subjects are and the roles in those, each read once. */
export async function rolesBehind(
	subjects: readonly string[],
	read: (role: string) => Promise<RoleFacts>,
): Promise<Map<string, RoleFacts>> {
	const roles = new Map<string, RoleFacts>();
	let wanted = rolesNamed(subjects);
	for (let depth = 0; wanted.length > 0 && depth < MOST_NESTED; depth++) {
		// oxlint-disable-next-line no-await-in-loop -- the roles of one depth name those of the next
		const facts = await Promise.all(wanted.map(read));
		const found = wanted.map((role, i): [string, RoleFacts] => [
			role,
			facts[i] ?? { name: null, members: null },
		]);
		for (const [role, one] of found) roles.set(role, one);
		wanted = rolesNamed(found.flatMap(([, one]) => one.members ?? [])).filter(
			(role) => !roles.has(role),
		);
	}
	return roles;
}

const holdersIn = (list: AccessList): Map<string, Listed> =>
	new Map(
		list.grants.map((g) => [
			g.relation,
			{
				people: new Set(g.users.map(principalKey).filter((user) => user !== '*')),
				cut: g.truncated === true,
			},
		]),
	);

type ProjectRead = { project: string | null; unread: Unread[] };

async function readProject(chain: readonly Level[], note: Note): Promise<ProjectRead> {
	const [object] = chain;
	if (object?.kind === 'project') return { project: object.id, unread: [] };
	// Only the warehouse's record names the project.
	const warehouse = chain.find((level) => level.kind === 'warehouse');
	if (warehouse === undefined) return { project: null, unread: [] };
	const record = await fetchWarehouse(warehouse.id);
	note(record);
	return record.ok
		? { project: record.data.project, unread: [] }
		: {
				project: null,
				unread: [
					{
						what: 'the project it belongs to, and the grants on that',
						why: refusalReason(record.status, record.detail),
					},
				],
			};
}

export const fetchReach = query(
	v.object({ kind: v.picklist(['table', 'namespace', 'warehouse', 'project']), id: v.string() }),
	async ({ kind, id }): Promise<Reach> => {
		const failed: ApiFailure[] = [];
		const note: Note = (answer) => {
			if (answer?.ok === false) failed.push(answer);
		};
		const chain = levelsOf(kind, id);
		const { project, unread: unreadProject } = await readProject(chain, note);
		const levels: Level[] =
			project === null || kind === 'project' ? chain : [...chain, { kind: 'project', id: project }];
		const rights = await fetchRights(
			levels.map((level, at) => (at === 0 ? level : { ...level, relations: ABOVE[level.kind] })),
		);
		note(rights);
		// Where the rights could not be read, each door answers for itself.
		const may: May = (level, right) => !rights.ok || rightsOn(rights.data, level)[right] === true;
		const [list, reads] = await Promise.all([
			may({ kind, id }, REVIEWS[kind]) ? fetchAccess({ kind, id }) : REFUSED,
			Promise.all(levels.map((level, at) => readLevel(level, at, may, note))),
		]);
		const grants = reads.flatMap((read) => read.grants);
		const unreadRoles: Unread[] = [];
		const roles = await rolesBehind(
			grants.map((g) => g.subject),
			async (role): Promise<RoleFacts> => {
				// Only a role's project answers who is in it.
				const answer = project === null ? null : await fetchProjectRole({ project, role });
				note(answer);
				if (answer?.ok) {
					const { name, assignees } = answer.data;
					return { name, members: (assignees ?? []).map((a) => principalKey(a.user)) };
				}
				unreadRoles.push({
					what: `who is in the role ${roleIdInShort(role)}`,
					why: answer === null ? 'not visible to you' : refusalReason(answer.status, answer.detail),
				});
				return { name: null, members: null };
			},
		);
		const facts: AccessFacts = {
			levels,
			grants,
			roles,
			managed: reads.map((read) => read.managed),
		};
		return {
			project,
			facts,
			holders: list.ok ? { ok: true, data: holdersIn(list.data) } : list,
			truncated: list.ok && list.data.truncated === true,
			seenFromInside: list.ok && list.data.grants.some((g) => g.also_held_beneath === true),
			mine: rights.ok ? { ok: true, data: rightsOn(rights.data, { kind, id }) } : rights,
			unread: [...reads.flatMap((read) => read.unread), ...unreadProject, ...unreadRoles],
			failed,
		};
	},
);
