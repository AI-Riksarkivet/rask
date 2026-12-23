<script lang="ts">
	// Picks an object of the catalog by its name, and with `people` a person or an account too.
	import { parentNamespaceOrNull, warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { fetchTables } from '#lib/data/remote/catalog.api.ts';
	import { fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
	import PickField, { type PickGroup, type PickRow } from '#lib/PickField.svelte';
	import { searchPrincipals } from '#lib/remote/people.api.ts';
	import { fetchVisibleProjects } from '#lib/remote/warehouses.api.ts';
	import { SettledText } from '#lib/settled-text.svelte.ts';
	import { storeSubject } from './principal.ts';

	let {
		value = $bindable(''),
		label,
		shown,
		people = false,
		id,
	}: {
		/** `<type>:<name>`, such as `table:acme$bronze$pages`, or an object as the store names it. */
		value?: string;
		label: string;
		/** The value in words. */
		shown: string;
		/** Offers people and accounts from the directory. */
		people?: boolean;
		/** The field's id, by which a visible label names it. */
		id?: string;
	} = $props();

	/** How many tables one read answers. */
	const OFFERED = 50;

	const text = new SettledText();
	const wanted = $derived(text.settled);

	const tablesRead = $derived(
		fetchTables(wanted === '' ? { enough: OFFERED } : { q: wanted, enough: OFFERED }),
	);
	const tables = $derived(tablesRead.current);
	const names = $derived(tables?.ok ? tables.data.tables.map((t) => t.name) : []);
	const warehousesRead = fetchWarehouses();
	const projectsRead = fetchVisibleProjects();
	const directoryRead = $derived(people && wanted.length >= 2 ? searchPrincipals(wanted) : null);
	const directory = $derived(directoryRead?.current);

	const found = (rows: readonly PickRow[]): PickRow[] =>
		rows.filter((r) =>
			`${r.label} ${r.value}`.toLowerCase().includes(text.typed.trim().toLowerCase()),
		);
	const row = (kind: string, name: string): PickRow => ({
		value: `${kind}:${name}`,
		label: kind === 'project' ? name : catalogPath(name),
	});
	/** The namespaces that hold a table found. One segment is a warehouse. */
	const namespaces = $derived([
		...new Set(
			names
				.map(parentNamespaceOrNull)
				.filter((name) => name !== null)
				.filter((name) => name !== warehouseOf(name)),
		),
	]);

	const groups = $derived<PickGroup[]>([
		{
			heading: 'People and accounts',
			rows: (directory?.ok ? directory.data : []).map((hit) => ({
				value: storeSubject(hit.principal),
				label: hit.display_name ?? hit.email ?? hit.principal,
				detail: hit.display_name ? (hit.email ?? undefined) : undefined,
				code: hit.principal,
			})),
		},
		{ heading: 'Tables', rows: found(names.map((name) => row('table', name))) },
		{ heading: 'Namespaces', rows: found(namespaces.map((name) => row('namespace', name))) },
		{
			heading: 'Warehouses',
			rows: found(
				(warehousesRead.current?.ok ? warehousesRead.current.data : []).map((w) =>
					row('warehouse', w.id),
				),
			),
		},
		{
			heading: 'Projects',
			rows: found(
				(projectsRead.current?.ok ? projectsRead.current.data : []).map((p) =>
					row('project', p.project),
				),
			),
		},
	]);
</script>

<PickField
	{id}
	bind:value
	bind:typed={() => text.typed, (next) => (next === '' ? text.clear() : text.type(next))}
	{label}
	{shown}
	{groups}
	noun={{ one: 'object', other: 'objects' }}
	placeholder={people ? 'Pick a person or an object' : 'Pick an object'}
	searchPlaceholder={people ? 'a name, an email, or part of a path' : 'part of a name or a path'}
	empty="Type a part of its name."
	loading={!text.current || tables === undefined}
/>
