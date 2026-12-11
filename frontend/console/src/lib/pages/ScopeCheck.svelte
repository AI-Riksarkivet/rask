<script lang="ts">
	// A catalog object's page is under the project that holds it (ADR 0236). The project is that of the
	// warehouse the object's id opens with (ADR 0206), so this reads the warehouse's record and, when it
	// names another project than the URL does, goes to the page where the object is, replacing the
	// address: a pasted or stale link lands right. The estate's own warehouse has no record; it is known
	// by its id, as the warehouse the root listing answers and the registry does not
	// (`estateWarehouseIds`), never by a refused or missing record, which would tell a reader a warehouse
	// exists. A warehouse the reader cannot read leaves the page where it is, and the page says there is
	// no such object that they can see, in the words it uses for a missing one.
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { estateWarehouseIds } from '#lib/data/project-of.ts';
	import {
		fetchServedWarehouses,
		fetchWarehouse,
		fetchWarehouses,
	} from '#lib/data/remote/warehouses.api.ts';
	import { objectHref, type ObjectKind, type Scope } from '#lib/scope.ts';

	let { scope, kind, id }: { scope: Scope; kind: ObjectKind; id: string } = $props();

	const warehouse = $derived(warehouseOf(id));
	const record = $derived(fetchWarehouse(warehouse));
	// The two listings only when the registry answers no record: whether the warehouse is the estate's.
	const listings = $derived(
		record.current?.ok === false
			? { served: fetchServedWarehouses(), registered: fetchWarehouses() }
			: null,
	);

	/** Where the object is: its warehouse's project, `null` for the estate's own warehouse, `undefined`
	 *  while that is not known or the reader cannot see the warehouse. */
	const home = $derived.by((): Scope | undefined => {
		const answer = record.current;
		if (answer === undefined) return undefined;
		if (answer.ok) return answer.data.project;
		const estate = estateWarehouseIds(listings?.served.current, listings?.registered.current);
		return estate?.includes(warehouse) ? null : undefined;
	});

	$effect(() => {
		if (home === undefined || home === scope) return;
		const search = page.url.search;
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved, with this page's own query
		void goto(`${objectHref(home, kind, id)}${search}`, { replace: true });
	});
</script>
