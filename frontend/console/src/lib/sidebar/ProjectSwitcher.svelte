<script lang="ts">
	import Link from '#lib/Link.svelte';
	// The top of the sidebar: which project is open, and the projects the reader can reach to switch to
	// (`#lib/projects.ts`). Which project is open is the URL alone (ADR 0236): picking one navigates
	// there, and nothing about the choice is kept in a cookie or storage, so a reload, a shared link and
	// Back all agree with the address.
	import { Check, ChevronsUpDown, FolderKanban } from '@lucide/svelte';
	import * as DropdownMenu from '@riksarkivet/ui/dropdown-menu';
	import * as Sidebar from '@riksarkivet/ui/sidebar';
	import { resolve } from '$app/paths';
	import type { Me } from '#lib/api/me.ts';
	import { readReachable } from '#lib/projects.ts';
	import { projectHref } from '#lib/scope.ts';

	let { me, project }: { me: Me | null; project: string | null } = $props();

	// Read only for a resolved identity: an unresolved one is refused by both doors. The answer is the
	// one `/` and the picker read, so the three never disagree.
	const reach = $derived(me === null ? null : readReachable(me));
	const state = $derived(reach?.state ?? null);
	const projects = $derived(state?.kind === 'read' ? state.projects.map((p) => p.project) : []);
	const failed = $derived(state?.kind === 'read' ? state.failed : []);
</script>

<Sidebar.Menu>
	<Sidebar.MenuItem>
		<DropdownMenu.Root>
			<DropdownMenu.Trigger>
				{#snippet child({ props })}
					<Sidebar.MenuButton
						{...props}
						size="lg"
						tooltipContent={project ? `Project ${project}` : 'Choose a project'}
						aria-label={project ? `Project ${project}: switch project` : 'Choose a project'}
						data-testid="project-switcher"
					>
						<span
							class="bg-sidebar-primary text-sidebar-primary-foreground flex aspect-square size-8 items-center justify-center rounded-lg"
						>
							<FolderKanban class="size-4" />
						</span>
						<span class="grid flex-1 text-left text-sm leading-tight">
							<span class="text-sidebar-foreground/70 truncate text-xs">Project</span>
							<span class="truncate font-medium">{project ?? 'Choose a project'}</span>
						</span>
						<ChevronsUpDown class="ml-auto size-4" />
					</Sidebar.MenuButton>
				{/snippet}
			</DropdownMenu.Trigger>
			<DropdownMenu.Content class="min-w-56 rounded-lg" side="bottom" align="start" sideOffset={4}>
				<DropdownMenu.Label class="text-muted-foreground text-xs">Projects</DropdownMenu.Label>
				{#each projects as name (name)}
					<DropdownMenu.Item>
						{#snippet child({ props })}
							<Link
								{...props}
								href={projectHref(name)}
								aria-current={name === project ? 'page' : undefined}
							>
								<span class="truncate font-mono">{name}</span>
								{#if name === project}<Check class="ml-auto size-4" />{/if}
							</Link>
						{/snippet}
					</DropdownMenu.Item>
				{:else}
					{#if state?.kind === 'pending'}
						<DropdownMenu.Item disabled>Loading…</DropdownMenu.Item>
					{:else if state !== null && failed.length === 0}
						<DropdownMenu.Item disabled>No project you can reach</DropdownMenu.Item>
					{/if}
				{/each}
				{#each failed as f (f.listing)}
					<DropdownMenu.Item disabled data-testid="switcher-failed">
						The {f.listing} listing did not answer: {f.reason}.
					</DropdownMenu.Item>
				{/each}
				{#if failed.length > 0}
					<DropdownMenu.Item onSelect={() => reach?.retry()}>Retry</DropdownMenu.Item>
				{/if}
				<DropdownMenu.Separator />
				<DropdownMenu.Item>
					{#snippet child({ props })}
						<a {...props} href={resolve('/projects')}>All projects</a>
					{/snippet}
				</DropdownMenu.Item>
			</DropdownMenu.Content>
		</DropdownMenu.Root>
	</Sidebar.MenuItem>
</Sidebar.Menu>
