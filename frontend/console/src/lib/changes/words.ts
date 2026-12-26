/** The sentence of a line, in pieces for `#lib/Sentence.svelte`. */
import { rungNoun } from '#lib/access/rungs.ts';
import { roleIdInShort } from '#lib/access/way-words.ts';
import { catalogPath } from '#lib/catalog-trail.ts';
import { leafSegment, warehouseOf } from '#lib/api/identifiers.ts';
import { versionSearch } from '#lib/data/provenance.ts';
import { figure, plural } from '#lib/plural.ts';
import {
	namespaceHref,
	projectHref,
	roleHref,
	tableHref,
	warehouseHref,
	type Scope,
} from '#lib/scope.ts';
import { listed, type Piece } from '#lib/sentence.ts';
import type { Actor, Change, Thing, ThingKind } from './change.ts';

/** What the changes do not say themselves. */
export type Names = {
	person: (key: string) => { text: string; title: string | null };
	role: (id: string) => string;
	/** The project a warehouse is in. */
	scopeOf: (warehouse: string) => Scope;
	/** Where a table's name leads, when not to its page. */
	toTable?: typeof tableHref;
};

const PLURALS: Partial<Record<ThingKind, string>> = { person: 'people', branch: 'branches' };

const ofKind = (n: number, kind: ThingKind): string => plural(n, kind, PLURALS[kind] ?? `${kind}s`);

const idOf = (ref: string): string => ref.slice(ref.indexOf(':') + 1);

const tableAt = (table: string, { scopeOf, toTable = tableHref }: Names, query?: string): string =>
	toTable(scopeOf(warehouseOf(table)), table, query);

function hrefOf({ kind, ref, page, project }: Thing, names: Names): string | undefined {
	if (kind === 'role')
		return page === null || project === null ? undefined : roleHref(project, idOf(ref));
	if (page === null) return undefined;
	switch (kind) {
		case 'project':
			return projectHref(page);
		case 'warehouse':
			return warehouseHref(project ?? names.scopeOf(page), page);
		case 'namespace':
			return namespaceHref(names.scopeOf(warehouseOf(page)), page);
		case 'table':
			return tableAt(page, names);
		default:
			return undefined;
	}
}

/** A thing by its name, as a link where it has a page. */
function named(it: Thing, names: Names): Piece {
	const id = idOf(it.ref);
	switch (it.kind) {
		case 'person': {
			if (it.name === 'user:*' || it.name === '*') return { words: 'everyone' };
			const { text, title } = names.person(it.name ?? id);
			return { words: text, title: title ?? it.name };
		}
		case 'estate':
			return 'the estate';
		case 'role': {
			const words = it.name ?? names.role(id);
			return { words, title: id, href: hrefOf(it, names) };
		}
		default:
			return it.name === null
				? { words: roleIdInShort(id), title: id }
				: { words: catalogPath(it.name), href: hrefOf(it, names) };
	}
}

/** With its kind before it, except for whoever needs none: a person and the estate. */
const kindAndName = (it: Thing, names: Names): Piece[] =>
	it.kind === 'person' || it.kind === 'estate'
		? [named(it, names)]
		: [`the ${it.kind} `, named(it, names)];

function byWhom(actor: Actor, names: Names): Piece {
	if (actor === 'catalog') return 'The catalog';
	if (actor === 'unknown') return 'Someone';
	const { text, title } = names.person(actor.key);
	return { words: text, title: title ?? actor.key };
}

const distinct = (things: readonly Thing[]): Thing[] => [
	...new Map(things.map((it) => [it.ref, it])).values(),
];

const counted = (things: readonly Thing[]): string => {
	const kind = things[0]?.kind ?? 'object';
	return ofKind(things.length, things.every((it) => it.kind === kind) ? kind : 'object');
};

const times = (n: number): string => `, ${figure(n)} times`;

/** More levels than this are counted and not named. */
const LEVELS_NAMED = 3;

function grantSentence(c: Change, changes: readonly Change[], names: Names): Piece[] {
	const on = distinct(changes.map((x) => x.of));
	const levels = [...new Set(changes.map((x) => x.relation ?? ''))];
	const [object] = on;
	const to = c.within;
	return [
		` ${c.did} `,
		...(levels.length > LEVELS_NAMED
			? [plural(levels.length, 'level of access', 'levels of access')]
			: listed(levels.map((level) => ({ words: rungNoun(level) })))),
		c.did === 'gave' ? ' to ' : ' from ',
		...(to === null ? [] : kindAndName(to, names)),
		' on ',
		...(on.length === 1 && object ? kindAndName(object, names) : [counted(on)]),
		...(changes.length === 1 ? c.detail.map((d) => detailPiece(d, names)) : []),
	];
}

const detailPiece = (d: Change['detail'][number], names: Names): Piece =>
	typeof d === 'string' || 'at' in d ? d : named(d, names);

/** What `changes`, which are one line and newest first, did, and who did it. */
export function sentenceOf(changes: readonly Change[], names: Names): Piece[] {
	const [c] = changes;
	if (c === undefined) return [];
	const who = byWhom(c.actor, names);
	if (c.relation !== null) return [who, ...grantSentence(c, changes, names), c.tail];
	const did = c.did.startsWith(':') ? c.did : ` ${c.did}`;
	const things = distinct(changes.map((x) => x.of));
	const [only] = things;
	const holder =
		c.within === null ? [] : [` ${c.join ?? 'in'} `, ...kindOrPath(c, c.within, names)];
	if (things.length > 1 || only === undefined)
		return [
			who,
			`${did} ${counted(things)}`,
			...holder,
			c.tail,
			things.length === changes.length ? '' : times(changes.length),
		];
	const renamed = c.detail.some((d) => typeof d !== 'string' && 'ref' in d && d.ref === only.ref);
	return [
		who,
		c.the ? `${did} the ${only.kind} ` : `${did} `,
		named(renamed ? { ...only, page: null } : only, names),
		...(c.join === null ? [] : holder),
		...(changes.length === 1 ? c.detail.map((d) => detailPiece(d, names)) : []),
		c.tail,
		changes.length === 1 ? '' : times(changes.length),
	];
}

/** One change of a line, by what it does not share with the others: a version, a level of access, or its object. */
export function itemOf(c: Change, names: Names): Piece[] {
	if (c.version !== null && c.of.page !== null) {
		const { number, branch } = c.version;
		const href = tableAt(c.of.page, names, versionSearch(number, branch));
		return [{ words: `v${number}`, href }];
	}
	if (c.version !== null) return [`v${c.version.number}`];
	const detail = c.detail.map((d) => detailPiece(d, names));
	if (c.relation !== null)
		return [{ words: rungNoun(c.relation) }, ' on ', ...kindAndName(c.of, names), ...detail];
	const it = named(c.of, names);
	const inShort =
		c.within !== null && c.of.name !== null && typeof it !== 'string' && 'words' in it
			? { ...it, words: leafSegment(c.of.name), title: it.words }
			: it;
	return [c.of.kind === 'person' ? it : inShort, ...detail];
}

/** What holds the objects: by its path alone, or with its kind where a word of the sentence's own stands before it. */
const kindOrPath = (c: Change, holder: Thing, names: Names): Piece[] =>
	c.join === null && (holder.kind === 'namespace' || holder.kind === 'warehouse')
		? [named(holder, names)]
		: kindAndName(holder, names);

/** A sentence as plain text, for a search and for what a screen reader is told. */
export const textOf = (pieces: readonly Piece[]): string =>
	pieces.map((p) => (typeof p === 'string' ? p : 'at' in p ? p.at : p.words)).join('');

/** Everything a person may search a change by: its sentence, and the ids behind its names. */
export function searchable(c: Change, names: Names): string {
	const ids = [c.of, c.within].map((it) => it?.name ?? '');
	const key = typeof c.actor === 'string' ? '' : c.actor.key;
	return [textOf(sentenceOf([c], names)), key, ...ids].join('\n').toLowerCase();
}
