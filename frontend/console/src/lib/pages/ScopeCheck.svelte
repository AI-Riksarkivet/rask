<script lang="ts">
	// Goes to an object's page under the project that holds it, when the address names another one. A warehouse the
	// reader cannot see leaves the page where it is, as a missing one does, so that the reader does not learn that it
	// exists.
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
	// The estate's own warehouse has no record: it is one that is served but not registered.
	const listings = $derived(
		record.current?.ok === false
			? { served: fetchServedWarehouses(), registered: fetchWarehouses() }
			: null,
	);

	/** The object's project, `null` in the estate's own warehouse, and `undefined` while it is not known or the reader
	 *  cannot see the warehouse. */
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
