<script lang="ts">
	// Deleting a project, and the confirm it opens. It renders for anyone who can read the project; the
	// catalog refuses a caller without `can_administer`, and the dialog shows the refusal.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { resolve } from '$app/paths';
	import { goto } from '$app/navigation';
	import { DECLARED_IN_GIT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import ProjectDeleteDialog from '#lib/ProjectDeleteDialog.svelte';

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

	// Held by project, so a typed confirmation never carries into another project's page.
	let deletingFor = $state<string | null>(null);
</script>

<section class="border-border mb-6 flex flex-col items-start gap-2 border-t pt-4">
	<h2 class="text-destructive-ink text-sm">Danger zone</h2>
	<p class="text-muted-foreground max-w-[78ch] text-[0.8125rem]">
		Retiring <code class="font-mono">{project}</code> revokes every grant on it and removes its
		record. No data is touched: there is deliberately no cascade here, so its
		{warehouses === 1 ? 'warehouse' : 'warehouses'} — and the buckets behind
		{warehouses === 1 ? 'it' : 'them'} — have to be retired one level at a time first.
	</p>
	{#if declared}
		<p class="text-muted-foreground text-[0.8125rem]" id="project-git-reason">
			{DECLARED_IN_GIT_REASON}
		</p>
	{/if}
	<Button
		variant="destructive"
		size="sm"
		disabled={declared}
		aria-describedby={declared ? 'project-git-reason' : undefined}
		onclick={() => (deletingFor = project)}
	>
		<Trash2 size={14} /> Delete project
	</Button>
</section>

{#key project}
	<ProjectDeleteDialog
		bind:open={() => deletingFor === project, (open) => (deletingFor = open ? project : null)}
		{project}
		ondeleted={() => {
			goto(resolve('/projects'), { refreshAll: true });
		}}
	/>
{/key}
