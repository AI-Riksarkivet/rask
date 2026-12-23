<script lang="ts">
	// The workbench's panels, laid out by `horizon-layout`, with the controls to close, open, maximize and pop out one.
	//
	// The library mounts a panel anew when its tab is shown, moved, maximized or popped out, so a panel must keep what
	// has to survive that outside the component, as `bench.svelte.ts` does.
	import { HorizonLayout, type Id, type LayoutConfig, type View } from 'horizon-layout';
	import type { Component } from 'svelte';
	import { on } from 'svelte/events';
	import { SvelteMap } from 'svelte/reactivity';
	import { goto } from '$app/navigation';
	import { ExternalLink, Maximize2, Minimize2, Plus, X } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import * as DropdownMenu from '@ui-kit/core/dropdown-menu';
	import * as Empty from '@ui-kit/core/empty';
	import EventsPanel from './panels/EventsPanel.svelte';
	import LineagePanel from './panels/LineagePanel.svelte';
	import RowsPanel from './panels/RowsPanel.svelte';
	import TablesPanel from './panels/TablesPanel.svelte';
	import VersionsPanel from './panels/VersionsPanel.svelte';
	import {
		PANELS,
		closePanel,
		closedPanels,
		isPanelId,
		openPanel,
		popOut,
		type PanelId,
	} from './layout.ts';

	let { layout = $bindable() }: { layout: LayoutConfig } = $props();

	const titleOf = (id: Id): string => PANELS.find((p) => p.id === id)?.title ?? id;

	const closed = $derived(closedPanels(layout));
	const maximized = $derived(layout.maximizedView);

	function close(id: Id): void {
		layout = closePanel(layout, id);
	}

	function open(id: PanelId, beside?: Id): void {
		layout = openPanel(layout, id, beside);
	}

	function maximize(id: Id): void {
		layout = { ...layout, maximizedView: id };
	}

	function restore(): void {
		const next = { ...layout };
		delete next.maximizedView;
		layout = next;
	}

	const views = new SvelteMap<Id, View>([
		['rows', { title: titleOf('rows'), snippet: rows, tabControls: [closeTab] }],
		['versions', { title: titleOf('versions'), snippet: versions, tabControls: [closeTab] }],
		['lineage', { title: titleOf('lineage'), snippet: lineage, tabControls: [closeTab] }],
		['tables', { title: titleOf('tables'), snippet: tables, tabControls: [closeTab] }],
		['events', { title: titleOf('events'), snippet: events, tabControls: [closeTab] }],
	]);

	/** Has the page follow the links of a panel in a window of its own, where the router does not see a click. */
	function pageFollowsLinks(panel: HTMLElement): (() => void) | undefined {
		if (panel.ownerDocument === document) return;
		return on(panel, 'click', (event) => {
			// Another window's elements are no instances of this one's classes.
			const link = (event.target as Element).closest('a');
			if (link === null || link.target !== '' || link.origin !== location.origin) return;
			if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
			event.preventDefault();
			// eslint-disable-next-line svelte/no-navigation-without-resolve -- the panel's own link, already resolved
			void goto(link.href);
		});
	}

	/** Puts a panel back in the dock when its window is closed. It is closed first, because `layout` may still list it
	 *  among the popouts. */
	function returnFromPopout(id: Id): void {
		if (isPanelId(id)) layout = openPanel(closePanel(layout, id), id);
	}
</script>

{#snippet framed(Panel: Component)}
	<div class="size-full overflow-auto" {@attach pageFollowsLinks}><Panel /></div>
{/snippet}
{#snippet rows()}{@render framed(RowsPanel)}{/snippet}
{#snippet versions()}{@render framed(VersionsPanel)}{/snippet}
{#snippet lineage()}{@render framed(LineagePanel)}{/snippet}
{#snippet tables()}{@render framed(TablesPanel)}{/snippet}
{#snippet events()}{@render framed(EventsPanel)}{/snippet}

{#snippet closeTab(id: Id)}
	<Button
		variant="ghost"
		size="icon-xs"
		class="size-4 opacity-60 hover:opacity-100 focus-visible:opacity-100"
		aria-label="Close {titleOf(id)}"
		title="Close {titleOf(id)}"
		onclick={(e: MouseEvent) => {
			e.stopPropagation();
			close(id);
		}}
	>
		<X class="size-3" />
	</Button>
{/snippet}

{#snippet panelPicker(beside?: Id)}
	<DropdownMenu.Root>
		<DropdownMenu.Trigger disabled={closed.length === 0}>
			{#snippet child({ props })}
				<Button
					{...props}
					variant="ghost"
					size="icon-xs"
					aria-label="Open a panel"
					title={closed.length === 0 ? 'Every panel is open' : 'Open a panel'}
				>
					<Plus />
				</Button>
			{/snippet}
		</DropdownMenu.Trigger>
		<DropdownMenu.Content class="min-w-36" align="end">
			<DropdownMenu.Label class="text-muted-foreground text-xs">Open a panel</DropdownMenu.Label>
			{#each closed as id (id)}
				<DropdownMenu.Item onSelect={() => open(id, beside)}>{titleOf(id)}</DropdownMenu.Item>
			{/each}
		</DropdownMenu.Content>
	</DropdownMenu.Root>
{/snippet}

{#snippet groupActions(active: Id)}
	<div class="flex items-center gap-0.5">
		{@render panelPicker(active)}
		<Button
			variant="ghost"
			size="icon-xs"
			aria-label="Maximize {titleOf(active)}"
			title="Maximize {titleOf(active)}"
			onclick={() => maximize(active)}
		>
			<Maximize2 />
		</Button>
		<Button
			variant="ghost"
			size="icon-xs"
			aria-label="Pop out {titleOf(active)}"
			title="Pop out {titleOf(active)} into its own window"
			onclick={() => (layout = popOut(layout, active))}
		>
			<ExternalLink />
		</Button>
	</div>
{/snippet}

{#if maximized}
	<div
		class="border-border bg-background flex items-center justify-between gap-2 border-b px-2 py-1"
	>
		<span class="text-sm">{titleOf(maximized)}</span>
		<Button variant="ghost" size="xs" onclick={restore}>
			<Minimize2 /> Restore
		</Button>
	</div>
{/if}

<div class="relative flex min-h-0 min-w-0 flex-[1_1_0]">
	<!-- Kept mounted even when the dock is empty: the library closes every popped-out window when it unmounts. -->
	<HorizonLayout
		bind:config={layout}
		{views}
		tabgroupControls={[groupActions]}
		onPopoutClose={returnFromPopout}
	/>
	{#if !layout.root && !maximized}
		<Empty.Root class="absolute inset-0">
			<Empty.Description>
				{layout.popouts?.length ? 'Every open panel is in its own window.' : 'No panel is open.'}
			</Empty.Description>
			<Empty.Content>
				{#each closed as id (id)}
					<Button variant="secondary" size="sm" onclick={() => open(id)}>
						<Plus />
						{titleOf(id)}
					</Button>
				{/each}
			</Empty.Content>
		</Empty.Root>
	{/if}
</div>
