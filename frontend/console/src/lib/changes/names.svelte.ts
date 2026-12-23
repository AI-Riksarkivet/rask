import { roleIdInShort } from '#lib/access/way-words.ts';
import { fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
import { fetchStoredRole } from '#lib/remote/access.api.ts';
import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
import type { Scope } from '#lib/scope.ts';
import type { Change, Thing } from './change.ts';
import type { Names } from './words.ts';

const rolesWithoutName = (changes: readonly Change[]): string[] => [
	...new Set(
		changes
			.flatMap((c) => [c.of, c.within])
			.filter((it): it is Thing => it?.kind === 'role' && it.name === null)
			.map((it) => it.ref.slice('role:'.length)),
	),
];

/** The names that `changes` leave out, asked for as they are needed. Make it while a component starts. `home` is the
 *  project of a warehouse that the reader's list does not hold. */
export function changeNames(changes: () => readonly Change[], home: Scope = null): Names {
	const warehouses = fetchWarehouses();
	const scopes = $derived(
		new Map(
			warehouses.current?.ok ? warehouses.current.data.map((w) => [w.id, w.project ?? null]) : [],
		),
	);
	const asked = $derived(rolesWithoutName(changes()).join(' '));
	const reads = $derived(
		asked === '' ? [] : asked.split(' ').map((id) => [id, fetchStoredRole(id)] as const),
	);
	const roles = $derived(new Map(reads.map(([id, read]) => [id, read.current?.name ?? null])));
	return {
		person: principalLabel,
		role: (id) => roles.get(id) ?? roleIdInShort(id),
		scopeOf: (warehouse) => scopes.get(warehouse) ?? home,
	};
}
