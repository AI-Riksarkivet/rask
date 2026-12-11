<script lang="ts">
	// The open project's warehouses, as a tree the reader expands: each warehouse opens into its
	// namespaces, and each namespace into its own namespaces and its tables. Each level is read when it
	// opens, one listing per expand, from the doors the pages already use (the project's record, the
	// spec's ListNamespaces and ListTables), so a closed tree costs one read and a deep project is never
	// walked whole. A level holding the page on screen opens by itself.
	import { ChevronRight, Warehouse } from '@lucide/svelte';
	import * as Collapsible from '@riksarkivet/ui/collapsible';
	import * as Sidebar from '@riksarkivet/ui/sidebar';
	import { page } from '$app/state';
	import { fetchProject } from '#lib/remote/warehouses.api.ts';
	import ProjectTreeNode from './ProjectTreeNode.svelte';
	import { failedRead } from './tree.ts';

	let { project, active }: { project: string; active: boolean } = $props();

	const read = $derived(fetchProject(project));
	const answer = $derived(read.current);
	/** The object the page shows, which every level above it opens to. */
	const current = $derived(
		page.params['table'] ?? page.params['namespace'] ?? page.params['warehouse'] ?? null,
	);

	let chosen = $state<boolean | null>(null);
	const open = $derived(chosen ?? true);
</script>

<!-- The row is the list's item and holds the collapsible, so every child of the sidebar's list is an
     `li`. -->
<Sidebar.MenuItem>
	<Collapsible.Root {open} onOpenChange={(next) => (chosen = next)} class="group/tree">
		<Collapsible.Trigger>
			{#snippet child({ props })}
				<Sidebar.MenuButton {...props} tooltipContent="Warehouses" isActive={active}>
					<Warehouse />
					<span>Warehouses</span>
					<ChevronRight
						class="ms-auto transition-transform group-data-[state=open]/tree:rotate-90"
					/>
				</Sidebar.MenuButton>
			{/snippet}
		</Collapsible.Trigger>
		<Collapsible.Content>
			<Sidebar.MenuSub
				class="me-0 pe-1"
				aria-label="Warehouses of {project}"
				data-testid="project-tree"
			>
				{#if answer === undefined}
					<li class="text-sidebar-foreground/70 px-2 py-1 text-xs">Loading…</li>
				{:else if !answer.ok}
					<li class="text-sidebar-foreground/70 px-2 py-1 text-xs">
						The warehouses could not be listed: {failedRead(answer)}.
					</li>
				{:else}
					{#each answer.data.warehouses as warehouse (warehouse.id)}
						<ProjectTreeNode {project} kind="warehouse" id={warehouse.id} {current} />
					{:else}
						<li class="text-sidebar-foreground/70 px-2 py-1 text-xs">No warehouse yet.</li>
					{/each}
				{/if}
			</Sidebar.MenuSub>
		</Collapsible.Content>
	</Collapsible.Root>
</Sidebar.MenuItem>
