<script lang="ts">
	// The workbench: one table's rows, versions and lineage beside each other, in panels that the reader arranges. The arrangement is saved in this browser after every change and can
	// also be kept as a named view.
	import { onMount } from 'svelte';
	import type { LayoutConfig } from 'horizon-layout';
	import { Button } from '@ui-kit/core/button';
	import * as Alert from '@ui-kit/core/alert';
	import { auth } from '#lib/auth.svelte.ts';
	import BenchTable from '#lib/dock/BenchTable.svelte';
	import Dock from '#lib/dock/Dock.svelte';
	import ViewSidebar from '#lib/dock/ViewSidebar.svelte';
	import { eventFeed, putOnBench, tableOnBench } from '#lib/dock/bench.svelte.ts';
	import { defaultLayout } from '#lib/dock/layout.ts';
	import { startWorkbench, type WorkbenchSession } from '#lib/dock/session.ts';
	import { openWorkbenchStore } from '#lib/dock/store.ts';

	let layout = $state<LayoutConfig | null>(null);
	let session = $state.raw<WorkbenchSession | null>(null);
	/** Why the stored layout could not be read; while set, nothing is saved over it. */
	let unreadable = $state<string | null>(null);

	/** The layout as last restored or saved, so the restored value is not written back. */
	let last: string | null = null;

	const store = $derived(session?.store ?? null);
	const autosave = $derived(session?.autosave ?? null);
	const views = $derived(session?.views ?? null);

	const table = $derived(tableOnBench());
	// The address names the table, so that a link brings another reader to the same one. Without a name in it, the last
	// visit's table is opened.
	$effect(() => {
		if (store === null) return;
		if (table !== null) {
			store.saveTable(table);
			return;
		}
		const last = store.loadTable();
		if (last !== null) putOnBench(last, { replace: true });
	});

	onMount(() => {
		void eventFeed.poll();
		let left = false;
		const opening = openWorkbenchStore(auth.enabled ? (auth.session?.sub ?? null) : null);
		void startWorkbench(
			opening,
			{
				snapshot: () => (layout ? $state.snapshot(layout) : null),
				onLayout: (read, wasRefused) => {
					unreadable = read.status === 'unreadable' ? read.detail : null;
					// Another tab reset the unreadable layout: show what is stored now, so that this page's default is
					// not saved over it.
					if (wasRefused && read.status === 'ok') {
						last = JSON.stringify(read.layout);
						layout = read.layout;
					}
				},
				started: (started) => {
					const read = started.restored;
					unreadable = read.status === 'unreadable' ? read.detail : null;
					layout = read.status === 'ok' ? read.layout : defaultLayout();
					session = started;
				},
			},
			() => left,
		);
		return () => {
			left = true;
			session?.stop();
		};
	});

	$effect(() => {
		if (layout === null || autosave === null) return;
		const snapshot = $state.snapshot(layout);
		const serialized = JSON.stringify(snapshot);
		if (last === null || serialized === last) {
			last = serialized;
			return;
		}
		last = serialized;
		views?.touch();
		autosave.schedule(snapshot);
	});

	/** A view that cannot be read leaves the arrangement as it is. */
	function applyView(id: string): void {
		const read = views?.select(id);
		if (read === undefined) return;
		if (read.status === 'unreadable') {
			views?.report(`This view could not be applied: ${read.detail}.`);
			return;
		}
		if (read.status !== 'ok') return;
		layout = read.layout;
		views?.activate(id);
	}

	/** The only way to overwrite a stored layout that could not be read. */
	function resetLayout(): void {
		const fresh = defaultLayout();
		autosave?.reset(fresh);
		unreadable = null;
		last = JSON.stringify(fresh);
		layout = fresh;
		void views?.refresh();
	}
</script>

<svelte:head><title>Workbench · rask</title></svelte:head>
<!-- Writes a save that is still waiting. -->
<svelte:window onpagehide={() => autosave?.flush()} />

<h1 class="sr-only">Workbench</h1>
<div class="flex min-h-0 w-full flex-[1_1_0]">
	{#if views}
		<ViewSidebar {views} onselect={applyView} />
	{/if}
	<!-- `min-h-0` lets the dock become smaller than its content. `isolate` keeps it from painting over the top bar's
	     menus. -->
	<div class="relative isolate z-0 flex min-h-0 min-w-0 flex-[1_1_0] flex-col">
		{#if unreadable}
			<Alert.Root variant="destructive" size="sm" class="text-sm">
				<Alert.Title>
					Your saved layout could not be read ({unreadable}). It has not been changed; the default
					is shown and changes are not saved.
				</Alert.Title>
				<Alert.Description>
					<Button variant="secondary" size="xs" onclick={resetLayout}>Reset layout</Button>
				</Alert.Description>
			</Alert.Root>
		{:else if store && !store.persistent}
			<Alert.Root variant="info" size="sm" class="text-sm">
				<Alert.Title>
					This browser keeps no storage for this site: the layout and views last until the tab
					closes.
				</Alert.Title>
			</Alert.Root>
		{/if}
		<BenchTable {table} />
		{#if layout}
			<Dock bind:layout />
		{/if}
	</div>
</div>
