/** What happened in the estate, whichever read told it: a governance event, or a commit of a project's table. */
import type { components } from '#lib/api/generated/catalog.ts';
import { DELIMITER, parentNamespaceOrNull } from '#lib/api/identifiers.ts';
import { grantDetail, type ControlEvent } from '#lib/admin/control.ts';
import { MANAGED_SWITCH } from '#lib/access.ts';
import { principalKey } from '#lib/access/principal.ts';
import type { Commit } from '#lib/api/commit-feed.ts';
import type { RefusedEvent } from '#lib/admin/refused-events.api.ts';
import { roleIdOf } from '#lib/remote/people.api.ts';
import type { ProjectCommit } from './project-commits.api.ts';

type Action = components['schemas']['ControlAction'];

/** The filters, in the order they stand. */
export const KINDS = ['write', 'table', 'access', 'namespace', 'project', 'other'] as const;
export type Kind = (typeof KINDS)[number];

export type ThingKind =
	| 'project'
	| 'warehouse'
	| 'namespace'
	| 'table'
	| 'role'
	| 'label'
	| 'tag'
	| 'branch'
	| 'classification'
	| 'person'
	| 'estate'
	| 'object';

/** Something a change names. */
export type Thing = {
	kind: ThingKind;
	/** Tells it from everything else, by its id where it has one, so a renamed table keeps its own. */
	ref: string;
	/** Its `$` path, its id, its name or its principal key; `null` where the change does not say it. */
	name: string | null;
	/** The project of a role or a warehouse, where the change says it. */
	project: string | null;
	/** The name its page has today; `null` when it has no page, or none any more. */
	page: string | null;
};

/** A principal by its key, the catalog itself, or somebody whom the read does not name. */
export type Actor = { key: string } | 'catalog' | 'unknown';

export type Change = {
	/** One per change, also when several events tell it. */
	key: string;
	/** Milliseconds, for sorting and counting. */
	at: number;
	moment: string;
	kind: Kind;
	actor: Actor;
	/** Changes with the same `act`, by one actor in one place, may be one line. */
	act: string;
	/** What was done, up to the object: `created`. */
	did: string;
	of: Thing;
	/** Whether the object is named with its kind: `the table acme › raw › pages`. */
	the: boolean;
	/** The word between the object and what holds it, where the sentence names both: `the tag v1 on the table …`. */
	join: string | null;
	/** What holds the object. */
	within: Thing | null;
	/** What only the sentence of a single change says, after the object. */
	detail: readonly (string | Thing | { at: string })[];
	/** What every sentence of this act ends with. */
	tail: string;
	/** The version a commit wrote. */
	version: { number: number; branch: string | null } | null;
	/** Set on a grant, whose receiver stands in `within`. */
	relation: string | null;
	/** What it tells others, `<action> <ref>`. */
	told: string;
	/** Each a `told` of another change that this one only follows from, or tells again. */
	follows: readonly string[];
	/** Whether the object is gone for good after it. */
	ends: boolean;
};

const thing = (
	kind: ThingKind,
	ref: string,
	name: string | null,
	project: string | null = null,
): Thing => ({ kind, ref, name, project, page: name });

const ESTATE = thing('estate', 'estate', null);

/** The project a role, a label or a warehouse is in. */
const projectThing = (id: unknown): Thing | null =>
	typeof id === 'string' ? thing('project', `project:${id}`, id) : null;

const text = (value: unknown): string | null =>
	typeof value === 'string' && value !== '' ? value : null;

const OBJECT_KINDS: Readonly<Record<string, ThingKind>> = {
	project: 'project',
	warehouse: 'warehouse',
	namespace: 'namespace',
	table: 'table',
	role: 'role',
	label: 'label',
	classification: 'classification',
	estate: 'estate',
};

/** The object an event is about. A policy and a grant name theirs by its own kind. */
function objectOf(e: ControlEvent): Thing {
	const cut = e.object_id.indexOf(':');
	const id = e.object_id.slice(cut + 1);
	const kind = OBJECT_KINDS[e.object_id.slice(0, Math.max(cut, 0))] ?? 'object';
	const project = text(e.extra['project']);
	switch (kind) {
		case 'project':
			return thing(kind, e.object_id, id);
		case 'warehouse':
			return thing(kind, e.object_id, id, project);
		case 'role':
		case 'label':
			return thing(kind, e.object_id, text(e.extra['name']), project);
		default:
			// These are named by a uuid, which says nothing to a reader.
			return thing(
				kind,
				e.object_id,
				e.object_name ?? (id.includes(DELIMITER) ? id : null),
				project,
			);
	}
}

/** What a table, a namespace, a warehouse, a role or a label lies in. */
function holderOf(it: Thing): Thing | null {
	if (it.kind !== 'table' && it.kind !== 'namespace') return projectThing(it.project);
	const above = it.name === null ? null : parentNamespaceOrNull(it.name);
	if (above === null) return null;
	const kind = above.includes(DELIMITER) ? 'namespace' : 'warehouse';
	return thing(kind, `${kind}:${above}`, above);
}

type Wording = {
	/** The object's own kind when it is absent. */
	kind?: Kind;
	did: string;
	tail?: string;
	/** What the change is about when that is a part of the object: the field of `extra` that names it, and the word
	 *  before the object. */
	part?: { kind: 'tag' | 'branch' | 'label'; join: string };
	ends?: true;
};

const tag = (did: string): Wording => ({ kind: 'table', did, part: { kind: 'tag', join: 'on' } });
const branch = (did: string): Wording => ({
	kind: 'table',
	did,
	part: { kind: 'branch', join: 'on' },
});
const created: Wording = { did: 'created' };
const dropped: Wording = { did: 'dropped' };
const restored: Wording = { did: 'restored' };
const deleted: Wording = { did: 'deleted', ends: true };
const purged: Wording = { did: 'deleted', tail: ' for good', ends: true };
const protectedOn: Wording = { did: 'turned deletion protection on for' };
const protectedOff: Wording = { did: 'turned deletion protection off for' };
const labelPut: Wording = { did: 'put', part: { kind: 'label', join: 'on' } };
const labelTaken: Wording = { did: 'took', part: { kind: 'label', join: 'off' } };
const role = (did: string): Wording => ({ kind: 'access', did });

/** Every action the catalog announces. The two of a grant are worded by `grantChange` where the event says who and
 *  what. */
const WORDINGS = {
	grant_added: { kind: 'access', did: 'gave access to' },
	grant_revoked: { kind: 'access', did: 'took away access to' },
	project_created: created,
	project_deleted: deleted,
	project_protected: protectedOn,
	project_unprotected: protectedOff,
	warehouse_created: created,
	warehouse_updated: { did: 'changed the settings of' },
	warehouse_activated: { did: 'activated' },
	warehouse_deactivated: { did: 'deactivated' },
	warehouse_deleted: deleted,
	warehouse_protected: protectedOn,
	warehouse_unprotected: protectedOff,
	policy_set: { did: 'set the maintenance policy of' },
	policy_deleted: { did: 'removed the maintenance policy of' },
	namespace_created: created,
	namespace_dropped: dropped,
	namespace_protected: protectedOn,
	namespace_unprotected: protectedOff,
	namespace_undropped: restored,
	namespace_purged: purged,
	namespace_labelled: labelPut,
	namespace_unlabelled: labelTaken,
	table_created: created,
	table_dropped: dropped,
	table_renamed: { did: 'renamed' },
	table_registered: { did: 'registered' },
	table_deregistered: { did: 'deregistered', ends: true },
	table_declared: { did: 'declared' },
	table_protected: protectedOn,
	table_unprotected: protectedOff,
	table_undropped: restored,
	table_purged: purged,
	table_branch_created: branch('created'),
	table_branch_deleted: branch('deleted'),
	table_tag_created: tag('created'),
	table_tag_updated: tag('moved'),
	table_tag_deleted: tag('deleted'),
	table_labelled: labelPut,
	table_unlabelled: labelTaken,
	table_contract_set: { did: 'set the data contract of' },
	table_contract_deleted: { did: 'removed the data contract of' },
	erasure_release_scheduled: {
		did: 'set a date to delete the tags and branches that still hold erased rows of',
	},
	principal_deleted: role('took'),
	role_created: role('created'),
	role_updated: role('changed the description of'),
	role_deleted: { ...role('deleted'), ends: true },
	label_defined: { did: 'defined' },
	label_deleted: deleted,
} as const satisfies Record<Action, Wording>;

const isKnown = (action: string): action is Action => Object.hasOwn(WORDINGS, action);

function kindOf(it: Thing): Kind {
	switch (it.kind) {
		case 'table':
		case 'namespace':
			return it.kind;
		case 'project':
		case 'warehouse':
		case 'label':
			return 'project';
		case 'role':
		case 'person':
			return 'access';
		default:
			return 'other';
	}
}

/** Why a grant changed when nobody asked for that change itself, and what told of the change it follows from. */
function reasonOf(e: ControlEvent, to: string): { tail: string; follows: string[] } {
	const reason = text(e.extra['reason']);
	const ofRole = [`role_deleted ${e.object_id}`, `role_deleted role:${roleIdOf(to) ?? ''}`];
	switch (reason) {
		case null:
			return { tail: '', follows: [] };
		case 'project_created':
			return {
				tail: ', because the project was created',
				follows: [`project_created ${e.object_id}`],
			};
		case 'project_deleted':
			return {
				tail: ', because the project was deleted',
				// The project's roles end before it, each with the grants on it and to it.
				follows: [`project_deleted ${e.object_id}`, ...ofRole],
			};
		case 'role_deleted':
			return {
				tail: ', because the role was deleted',
				follows: ofRole,
			};
		case 'trash_expired':
			return {
				tail: ', because the time in the trash ran out',
				follows: [`table_purged ${e.object_id}`, `namespace_purged ${e.object_id}`],
			};
		case 'declared':
			return { tail: ', because git declares it', follows: [] };
		case 'undeclared':
			return { tail: ', because git no longer declares it', follows: [] };
		default:
			return { tail: `, because of “${reason.replaceAll('_', ' ')}”`, follows: [] };
	}
}

/** Who a grant is for. */
function receiver(subject: string): Thing {
	const roleId = roleIdOf(subject);
	if (roleId !== null) return thing('role', `role:${roleId}`, null);
	return thing('person', subject, principalKey(subject));
}

type Said = Pick<Change, 'act' | 'did' | 'of' | 'the' | 'within'> & Partial<Change>;

function grantChange(e: ControlEvent): Said | null {
	const grant = grantDetail(e);
	if (grant === null) return null;
	const given = e.action === 'grant_added';
	const of = objectOf(e);
	const { tail, follows } = reasonOf(e, grant.subject);
	const ends = e.extra['reason'] === 'trash_expired';
	const said = { act: `${e.action} ${tail}`, of, the: true, tail, follows, ends };
	if (ends)
		// Every grant on it ends at once, each in an event of its own.
		return {
			...said,
			key: `expired:${e.object_id}`,
			did: 'took away everyone’s access to',
			within: holderOf(of),
		};
	if (grant.relation === MANAGED_SWITCH)
		return {
			...said,
			act: `${e.action} ${MANAGED_SWITCH} ${tail}`,
			did: `turned managed access ${given ? 'on' : 'off'} for`,
			within: holderOf(of),
		};
	const to = receiver(grant.subject);
	const detail = given && grant.condition !== null ? [', for a limited time'] : [];
	if (of.kind === 'role' && grant.relation === 'assignee')
		return {
			...said,
			act: `${e.action} member ${tail}`,
			did: given ? 'added' : 'took',
			of: to,
			the: to.kind === 'role',
			join: given ? 'to' : 'out of',
			within: of,
			detail,
		};
	return {
		...said,
		did: given ? 'gave' : 'took',
		within: to,
		relation: grant.relation,
		detail,
	};
}

/** What one event says beyond its action's wording. */
function special(e: ControlEvent, of: Thing): Partial<Change> {
	const { extra } = e;
	switch (e.action) {
		case 'table_dropped':
		case 'namespace_dropped': {
			const all = extra['cascade'] === true ? ' and everything in it' : '';
			return extra['recoverable'] === false
				? { act: `${e.action} for good`, detail: [all], tail: ' for good', ends: true }
				: { detail: [all] };
		}
		case 'table_renamed': {
			const from = text(extra['from']);
			return from === null ? {} : { of: { ...of, name: from }, detail: [' to ', of] };
		}
		case 'table_tag_created':
		case 'table_tag_updated': {
			const version = extra['version'];
			if (typeof version !== 'number') return {};
			return { detail: [e.action === 'table_tag_updated' ? ` to v${version}` : ` at v${version}`] };
		}
		case 'table_branch_created':
			return extra['restored'] === true ? { act: 'table_branch_restored', did: 'restored' } : {};
		case 'role_updated': {
			const after = text(extra['after']);
			return after === null
				? { act: 'role_described', did: 'removed the description of' }
				: { detail: [` to “${after}”`] };
		}
		case 'label_defined': {
			const from = text(extra['renamed_from']);
			return from === null
				? {}
				: {
						act: 'label_renamed',
						did: 'renamed',
						of: { ...of, name: from },
						detail: [` to ${of.name ?? 'a new name'}`],
					};
		}
		case 'erasure_release_scheduled': {
			// One release tells each person it concerns, each in an event of its own.
			const release = text(extra['release_id']);
			const due = text(extra['due_at']);
			return {
				...(release === null ? {} : { key: `release:${release}` }),
				...(due === null ? {} : { detail: [', for ', { at: due }] }),
			};
		}
		default:
			return {};
	}
}

/** The catalog acts for itself, and for what git declares, under no person's name. */
const actorOf = (actor: string | null): Actor =>
	actor === null || actor === 'system:declaration' ? 'catalog' : { key: principalKey(actor) };

const EMPTY = {
	join: null,
	detail: [],
	tail: '',
	version: null,
	relation: null,
	follows: [],
	ends: false,
} as const satisfies Partial<Change>;

export function changeOf(e: ControlEvent): Change {
	const of = objectOf(e);
	const base = {
		...EMPTY,
		key: e.event_id,
		at: Date.parse(e.occurred_at),
		moment: e.occurred_at,
		actor: actorOf(e.actor),
		told: `${e.action} ${e.object_id}`,
	};
	if (!isKnown(e.action))
		return {
			...base,
			kind: kindOf(of),
			act: e.action,
			did: `: ${e.action.replaceAll('_', ' ')},`,
			of,
			the: false,
			within: holderOf(of),
		};
	const grant = grantChange(e);
	if (grant !== null && e.action.startsWith('grant_')) return { ...base, kind: 'access', ...grant };
	const wording: Wording = WORDINGS[e.action];
	const { part } = wording;
	const said = {
		...base,
		kind: wording.kind ?? kindOf(of),
		act: e.action,
		did: wording.did,
		tail: wording.tail ?? '',
		ends: wording.ends ?? false,
	};
	if (e.action === 'principal_deleted') {
		const person = thing('person', e.object_id, principalKey(e.object_id));
		return { ...said, of: person, the: false, join: 'off', within: ESTATE };
	}
	if (part !== undefined) {
		const name = text(e.extra[part.kind]);
		const value = text(e.extra['value']);
		return {
			...said,
			of: thing(
				part.kind,
				`${part.kind}:${e.object_id}:${name ?? ''}`,
				name === null || value === null ? name : `${name} (${value})`,
			),
			the: true,
			join: part.join,
			within: of,
			...special(e, of),
		};
	}
	const named = of.kind === 'role' || of.kind === 'label';
	return {
		...said,
		of,
		the: true,
		join: named ? 'in' : null,
		within: holderOf(of),
		...special(e, of),
	};
}

const CONTROL_TYPE = /^rask\.catalog\.control\.(.+)\.v\d+$/;

/** What an event tells that never reached the bus, from its envelope alone, which does not say who did it. `null` for one
 *  whose envelope the catalog cannot read. */
export function changeOfRefused(refused: RefusedEvent): Change | null {
	const { event_id, type, subject, owed_at } = refused;
	if (!type) return null;
	const action = CONTROL_TYPE.exec(type)?.[1];
	const event: ControlEvent = {
		event_id,
		occurred_at: owed_at,
		action: action ?? 'write',
		object_type: '',
		object_id: subject ?? '',
		actor: null,
		extra: {},
	};
	const change: Change = { ...changeOf(event), actor: 'unknown' };
	if (action !== undefined) return change;
	// Only a run wrote rows. A dataset event is a drop, a rename or another change, and its envelope does not say which.
	const did = type.startsWith('rask.lineage.run.') ? 'wrote to' : 'changed';
	return { ...change, kind: 'write', did, the: true };
}

/** What each operation of a commit did, up to the table. */
const OPERATIONS: Readonly<Record<string, string>> = {
	insert: 'added rows to',
	overwrite_table: 'replaced the rows of',
	merge_insert: 'changed rows in',
	update: 'changed rows in',
	delete: 'deleted rows from',
	add_columns: 'added columns to',
	alter_columns: 'changed columns of',
	drop_columns: 'removed columns from',
	restore_table: 'went back to an earlier version of',
	create_index: 'built an index on',
	drop_index: 'removed an index from',
	compact_table: 'compacted',
	expire_versions: 'removed old versions of',
	update_field_metadata: 'changed the properties of',
	update_schema_metadata: 'changed the properties of',
};

/** The operations that an event tells of too, by the event's action. */
const TOLD_BY_EVENT: Readonly<Record<string, Action>> = {
	create_table: 'table_created',
	declare_table: 'table_declared',
	deregister_table: 'table_deregistered',
	drop_table: 'table_dropped',
	register_table: 'table_registered',
	rename_table: 'table_renamed',
};

type Written = Omit<ProjectCommit, 'version'> & {
	version: number | null;
	failed?: boolean;
	renamedFrom?: string | null;
};

export function changeOfCommit(c: Written): Change {
	const of = thing('table', `table:${c.uuid}`, c.table);
	const base = {
		...EMPTY,
		key: `commit:${c.uuid}:${c.branch ?? ''}:${c.version ?? c.operation}:${c.committed_at}`,
		at: Date.parse(c.committed_at),
		moment: c.committed_at,
		kind: 'write',
		actor: c.author ? { key: principalKey(c.author) } : 'unknown',
		of,
		told: `${c.operation} ${of.ref}`,
	} as const;
	// The commit is told in the event's words, and not at all to a reader who has both.
	const action = TOLD_BY_EVENT[c.operation];
	if (action !== undefined) {
		const { did, ends }: Wording = WORDINGS[action];
		return {
			...base,
			act: action,
			did,
			ends: ends ?? false,
			the: true,
			within: holderOf(of),
			follows: [`${action} ${of.ref}`],
			...(c.renamedFrom ? { of: { ...of, name: c.renamedFrom }, detail: [' to ', of] } : {}),
		};
	}
	const did = c.failed ? 'could not finish its work on' : OPERATIONS[c.operation];
	const on = c.branch ? thing('branch', `branch:table:${c.uuid}:${c.branch}`, c.branch) : null;
	return {
		...base,
		act: `${did ?? c.operation} ${on?.ref ?? ''}`,
		did: did ?? `: ${c.operation.replaceAll('_', ' ')},`,
		the: false,
		within: of,
		detail: on === null ? [] : [' on the branch ', on],
		version: c.version === null ? null : { number: c.version, branch: c.branch ?? null },
	};
}

/** A commit of the feed, or `null` for one that does not say which table it changed and when. */
export function changeOfFeed({ uuid, tables, at, ...c }: Commit): Change | null {
	const [table] = tables;
	if (uuid === null || table === undefined || at === null) return null;
	return changeOfCommit({ ...c, uuid, table, committed_at: at });
}
