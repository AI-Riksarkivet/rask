<script lang="ts">
	// Protects and deletes a project. The catalog deletes none that is protected or still has a warehouse.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { GatedAction } from '@ui-kit/core/gated-action';
	import { goto } from '$app/navigation';
	import { resolve } from '$app/paths';
	import type { ProjectSummary } from '#lib/catalog.ts';
	import ProtectedSwitch from '#lib/data/ProtectedSwitch.svelte';
	import { ProtectionOf } from '#lib/data/protection.svelte.ts';
	import { plural } from '#lib/plural.ts';
	import ProjectDeleteDialog from '#lib/ProjectDeleteDialog.svelte';
	import { fetchProject, setProjectProtection } from '#lib/remote/warehouses.api.ts';

	let { detail }: { detail: ProjectSummary } = $props();

	const project = $derived(detail.project);
	const warehouses = $derived(detail.warehouses.length);

	const recordRead = $derived(fetchProject(project));
	const protection = new ProtectionOf(
		() => ({
			current: {
				ok: true,
				data: { id: project, protected: detail.protected === true, set_by: detail.protected_by },
			},
			refresh: () => recordRead.refresh(),
		}),
		(protect) => setProjectProtection({ project, protect }),
		{ kind: 'project', rule: 'only an admin of it may' },
	);

	let deleting = $state(false);
</script>

<section class="flex flex-col gap-6">
	<ProtectedSwitch {protection} kind="project" name={project} path={project} stops="delete" may />
	<div class="flex items-start justify-between gap-4">
		<div class="flex min-w-0 flex-col gap-1">
			<h3 class="text-sm">Delete it</h3>
			<p class="text-muted-foreground text-sm">
				{#if warehouses > 0}
					It still has {plural(warehouses, 'warehouse')}. Delete {warehouses === 1
						? 'it'
						: 'each of them'} first: a project is deleted only once it has none.
				{:else}
					Its roles, its labels, its maintenance policy and who may reach it go with it. It has no
					warehouse, so no data does.
				{/if}
			</p>
		</div>
		<GatedAction
			allowed={warehouses === 0 && !protection.on}
			reason={warehouses > 0
				? 'The project still has a warehouse.'
				: 'The project is protected. Clear its protection first.'}
		>
			<Button variant="destructive" size="sm" onclick={() => (deleting = true)}>
				<Trash2 aria-hidden="true" /> Delete project
			</Button>
		</GatedAction>
	</div>
</section>

<ProjectDeleteDialog
	bind:open={deleting}
	{project}
	onprotected={() => protection.readAgain()}
	ondeleted={() => {
		goto(resolve('/projects'), { replace: true, refreshAll: true });
	}}
/>
