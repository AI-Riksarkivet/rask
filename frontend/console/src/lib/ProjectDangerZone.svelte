<script lang="ts">
	// Deleting a project, and the confirm it opens; for a reader the catalog lets delete it.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { resolve } from '$app/paths';
	import { goto } from '$app/navigation';
	import { DECLARED_IN_GIT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import ProjectDeleteDialog from '#lib/ProjectDeleteDialog.svelte';
	import { plural } from '#lib/plural.ts';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';

	let {
		project,
		warehouses,
		declared,
	}: {
		project: string;
		/** How many warehouses the project still has. */
		warehouses: number;
		/** Git declares the project, so its delete door answers 403. */
		declared: boolean;
	} = $props();

	const gates = gatesFor(() => ({ kind: 'project', id: project }), ['can_administer']);

	// Held by project, so the question never stays open over another project's page.
	let deletingFor = $state<string | null>(null);
</script>

<WriteGateNote gates={gates.all} />
{#if gates.may('can_administer')}
	<section class="border-border mb-6 flex flex-col items-start gap-2 border-t pt-4">
		<h2 class="text-base">Delete this project</h2>
		<p class="text-muted-foreground max-w-[78ch] text-sm" id="project-delete-reason">
			{#if declared}
				{DECLARED_IN_GIT_REASON}
			{:else if warehouses > 0}
				It still has {plural(warehouses, 'warehouse')}. Delete {warehouses === 1
					? 'it'
					: 'each of them'} first: a project is deleted only once it has none.
			{:else}
				Its roles, its labels, its maintenance policy and who may reach it go with it. It has no
				warehouse, so no data does.
			{/if}
		</p>
		<Button
			variant="destructive"
			size="sm"
			disabled={declared || warehouses > 0}
			aria-describedby="project-delete-reason"
			onclick={() => (deletingFor = project)}
		>
			<Trash2 size={14} /> Delete project
		</Button>
	</section>
{/if}

{#key project}
	<ProjectDeleteDialog
		bind:open={() => deletingFor === project, (open) => (deletingFor = open ? project : null)}
		{project}
		ondeleted={() => {
			goto(resolve('/projects'), { replace: true, refreshAll: true });
		}}
	/>
{/key}
