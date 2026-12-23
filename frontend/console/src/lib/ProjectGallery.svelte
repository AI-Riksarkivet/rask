<script lang="ts">
	// The projects the reader can reach, as cards or a table, and the way to create one.
	import { resolve } from '$app/paths';
	import { enter, stagger } from '@ui-kit/core/motion';
	import { LayoutGrid, List, Plus } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import { Button } from '@ui-kit/core/button';
	import { cardVariants } from '@ui-kit/core/card';
	import * as ToggleGroup from '@ui-kit/core/toggle-group';
	import { capitalised } from '#lib/capitalised.ts';
	import { GatedAction } from '@ui-kit/core/gated-action';
	import * as Table from '@ui-kit/core/table';
	import { refreshAll } from '$app/navigation';
	import ProjectCreateDialog from '#lib/ProjectCreateDialog.svelte';
	import { Skeleton } from '@ui-kit/core/skeleton';
	import { KIND_ICONS } from '#lib/kind-icons.ts';
	import PageHead from '#lib/PageHead.svelte';
	import { page } from '$app/state';
	import { galleryOf } from '#lib/gallery.ts';
	import { readReachable } from '#lib/projects.ts';

	const me = $derived(page.data.me ?? null);
	const reach = $derived(me === null ? null : readReachable(me));
	const gallery = $derived(galleryOf(me, page.data.hasSession ?? false, reach?.state ?? null));
	const listingLoads = $derived(gallery.pending);
	const failed = $derived(gallery.failed);
	const authEnabled = $derived(page.data.authEnabled ?? false);
	const signedIn = $derived(gallery.signedIn);
	const identityUnavailable = $derived(gallery.identityUnavailable);
	const estateAdmin = $derived(gallery.estateAdmin);
	const canCreateProject = $derived(gallery.canCreateProject);
	const meSubject = $derived(gallery.meSubject);
	const projects = $derived(gallery.projects);

	/** `refreshAll` re-reads the identity, whose memberships now name the project. */
	function created(): void {
		void refreshAll();
		reach?.retry();
	}

	let creating = $state(false);

	type ProjectsView = 'gallery' | 'table';

	let view = $state<ProjectsView>('gallery');

	function choose(next: ProjectsView): void {
		view = next;
	}

	const here = resolve('/projects');
	const loginHref = resolve(`auth/login?redirect=${encodeURIComponent(here)}`);

	// The cards animate once per mount: the view toggle destroys the grid, and coming back from the table must
	// not animate them again.
	let entered = false;
	const staggerCards = stagger({ y: 16, keepVisible: true });
	function cardsEnter(el: HTMLElement) {
		if (entered) return;
		entered = true;
		return staggerCards(el);
	}

	const emptyEnter = enter({ y: 0, duration: 0.4, keepVisible: true });
</script>

<div class="px-6 py-6">
	<div class="flex w-full flex-col gap-6">
		<PageHead icon={KIND_ICONS.project} name="Projects">
			{#snippet actions()}
				{#if projects.length > 0}
					<ToggleGroup.Root
						size="sm"
						label="Project list view"
						bind:value={() => view, (next) => choose(next === 'table' ? 'table' : 'gallery')}
					>
						{#each [{ id: 'gallery', label: 'Gallery', icon: LayoutGrid }, { id: 'table', label: 'Table', icon: List }] as const as option (option.id)}
							<ToggleGroup.Item value={option.id} aria-label={option.label} title={option.label}>
								<option.icon aria-hidden="true" />
							</ToggleGroup.Item>
						{/each}
					</ToggleGroup.Root>
				{/if}
				<GatedAction
					allowed={canCreateProject}
					action="New project"
					reason="needs estate-admin access"
				>
					<Button size="sm" onclick={() => (creating = true)}>
						<Plus /> New project
					</Button>
				</GatedAction>
			{/snippet}
			{estateAdmin ? 'Every project in the estate.' : 'The projects you can reach.'}
		</PageHead>

		{#if failed.length > 0}
			<Alert.Root variant="destructive" data-testid="projects-failed">
				<Alert.Title>
					{#each failed as f (f.listing)}
						The {f.listing} listing did not answer: {f.reason}.
					{/each}
					The projects shown may not be all you can reach.
				</Alert.Title>
				<Alert.Description>
					<Button size="sm" variant="secondary" onclick={() => reach?.retry()}>Retry</Button>
				</Alert.Description>
			</Alert.Root>
		{/if}

		{#if listingLoads}
			<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-3" data-testid="gallery-loading">
				{#each [0, 1, 2] as slot (slot)}
					<Skeleton class="h-24 rounded-lg" />
				{/each}
			</div>
		{:else if projects.length > 0 && view === 'table'}
			<Table.Root>
				<Table.Header>
					<Table.Row>
						<Table.Head>Project</Table.Head>
						<Table.Head>Role</Table.Head>
						<Table.Head class="text-right">Warehouses</Table.Head>
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each projects as p (p.project)}
						<Table.Row>
							<Table.Cell>
								<a
									href={resolve('/projects/[project]', { project: encodeURIComponent(p.project) })}
									class="hover:underline"
								>
									{p.project}
								</a>
							</Table.Cell>
							<Table.Cell>
								{#if p.role}
									<Badge variant={p.role === 'admin' ? 'default' : 'secondary'}
										>{capitalised(p.role)}</Badge
									>
								{:else}
									<span class="text-muted-foreground">—</span>
								{/if}
							</Table.Cell>
							<Table.Cell class="text-muted-foreground text-right">
								{p.warehouses ?? '—'}
							</Table.Cell>
						</Table.Row>
					{/each}
				</Table.Body>
			</Table.Root>
		{:else if projects.length > 0}
			<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-3" {@attach cardsEnter}>
				{#each projects as p (p.project)}
					<a
						href={resolve('/projects/[project]', { project: encodeURIComponent(p.project) })}
						class={cardVariants({ interactive: true, class: 'flex h-full flex-col gap-2 p-5' })}
					>
						<div class="flex items-start justify-between gap-2">
							<div class="truncate text-lg">{p.project}</div>
							{#if p.role}
								<Badge variant={p.role === 'admin' ? 'default' : 'secondary'}
									>{capitalised(p.role)}</Badge
								>
							{/if}
						</div>
						<div class="text-muted-foreground text-sm">
							{#if p.warehouses !== null}
								{p.warehouses}
								{p.warehouses === 1 ? 'warehouse' : 'warehouses'}
							{:else}
								project
							{/if}
						</div>
					</a>
				{/each}
			</div>
		{:else}
			<Empty.Root variant="outline" {@attach emptyEnter}>
				{#if signedIn && failed.length > 0}
					<Empty.Description>
						Which projects you can reach is not known while a listing does not answer.
					</Empty.Description>
				{:else if signedIn}
					<Empty.Description>
						You can reach no project yet. Ask a project admin for access.
					</Empty.Description>
				{:else if identityUnavailable}
					<Empty.Description>
						You are signed in, but the catalog could not confirm your identity, so your projects
						cannot be listed. This is a backend fault, not a sign-in problem — retry, or check that
						the catalog is reachable.
					</Empty.Description>
					<Empty.Content><Button href={here}>Retry</Button></Empty.Content>
				{:else if authEnabled}
					<Empty.Description>Sign in to see your projects.</Empty.Description>
					<Empty.Content><Button href={loginHref}>Sign in</Button></Empty.Content>
				{:else}
					<Empty.Description>
						No projects to show — sign-in is not configured on this stack.
					</Empty.Description>
				{/if}
			</Empty.Root>
		{/if}
	</div>
</div>

<ProjectCreateDialog bind:open={creating} defaultAdmin={meSubject} oncreated={created} />
