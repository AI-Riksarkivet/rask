<script lang="ts">
	/**
	 * THE LAKEHOUSE WORKBENCH — a dock beside the catalog's areas rather than inside one, because it
	 * composes them.
	 *
	 * The panels are the console's own components: Events reads the workbench's one commit feed,
	 * Tables is the very registry a project's Tables tab renders. Nothing here is a mirror.
	 *
	 * The arrangement is restored once, autosaved after every change, and can be saved as a named
	 * view; where both are kept is `#lib/dock/store.ts`'s decision alone (this browser).
	 */
	import { onMount } from 'svelte';
	import type { LayoutConfig } from 'horizon-layout';
	import { Button } from '@riksarkivet/ui/button';
	import * as Alert from '@riksarkivet/ui/alert';
	import { auth } from '#lib/auth.svelte.ts';
	import Dock from '#lib/dock/Dock.svelte';
	import ViewSidebar from '#lib/dock/ViewSidebar.svelte';
	import { eventFeed } from '#lib/dock/bench.svelte.ts';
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
					// Saving was off over an unreadable layout and what is stored is readable now (another
					// tab reset it): show that instead of this page's default, rather than save over it.
					if (wasRefused && read.status === 'ok') {
						last = JSON.stringify(read.layout);
						layout = read.layout;
					}
				},
				started: (started) => {
					const read = started.restored;
					// An unreadable layout shows the default and is never saved over until the person resets it.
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

	// Every change after the restore: the named view re-checks its modified marker, and the draft is
	// saved. The restored value itself is not written back.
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

	/** Apply a saved view; one this workbench cannot show leaves the arrangement as it is, and says why. */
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

	/** The person's explicit choice to replace a stored layout that could not be read. */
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
<!-- Leaving or reloading the page writes a save the debounce still holds. -->
<svelte:window onpagehide={() => autosave?.flush()} />

<!-- The page's own heading: the dock's panels head themselves one level under it. Not drawn, since
     the breadcrumb already names the page and the dock needs the height. -->
<h1 class="sr-only">Workbench</h1>
<!-- Below a tablet's width the views rail moves above the dock, so the panels keep the full width
     rather than a sliver beside a fixed-width rail. -->
<div class="flex min-h-0 w-full flex-[1_1_0] max-md:flex-col">
	{#if views}
		<ViewSidebar {views} onselect={applyView} />
	{/if}
	<!-- The dock fills a sized flex item; `min-h-0` lets it shrink below its content. The stacking
	     context keeps anything the dock positions from painting over the shared navbar's dropdowns. -->
	<div class="relative isolate z-0 flex min-h-0 min-w-0 flex-[1_1_0] flex-col">
		{#if unreadable}
			<Alert.Root variant="destructive" size="sm" class="text-[0.8125rem]">
				<Alert.Title>
					Your saved layout could not be read ({unreadable}). It has not been changed; the default
					is shown and changes are not saved.
				</Alert.Title>
				<Alert.Description>
					<Button variant="outline" size="xs" onclick={resetLayout}>Reset layout</Button>
				</Alert.Description>
			</Alert.Root>
		{:else if store && !store.persistent}
			<Alert.Root variant="info" size="sm" class="text-[0.8125rem]">
				<Alert.Title>
					This browser keeps no storage for this site: the layout and views last until the tab
					closes.
				</Alert.Title>
			</Alert.Root>
		{/if}
		{#if layout}
			<Dock bind:layout />
		{/if}
	</div>
</div>
