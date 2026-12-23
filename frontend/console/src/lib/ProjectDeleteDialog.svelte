<script lang="ts">
	// Confirms the delete of a project, for which its name must be typed. The catalog deletes no project that still has a
	// warehouse, so a refusal links to each of those.
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { toast } from '@ui-kit/core/toast';
	import { holdOf, protectedObject } from '#lib/api/client.ts';
	import ConfirmByName from '#lib/ConfirmByName.svelte';
	import { deleteProject } from '#lib/remote/warehouses.api.ts';
	import { warehouseHref } from '#lib/scope.ts';
	import { listed } from '#lib/sentence.ts';
	import Sentence from '#lib/Sentence.svelte';
	import { onThisPage } from '#lib/this-page.ts';
	import { writeFailed } from '#lib/write-failed.ts';

	let {
		open = $bindable(false),
		project,
		ondeleted,
	}: {
		open?: boolean;
		project: string;
		/** The project is gone, and the reader is still on its page, which has nothing to show. */
		ondeleted?: () => void;
	} = $props();

	let busy = $state(false);
	let problem = $state<string | null>(null);
	/** The warehouses that the last refusal named. */
	let held = $state.raw<string[]>([]);
	/** Overrides the project's protection and nothing else, so it is offered once that has refused the delete. */
	let force = $state(false);
	let isProtected = $state(false);

	// Left over, an old refusal would stand in the next opening with `force` still chosen.
	function onOpenChange(next: boolean): void {
		if (next) return;
		problem = null;
		held = [];
		force = false;
		isProtected = false;
	}

	async function confirm(): Promise<void> {
		if (busy) return;
		busy = true;
		problem = null;
		held = [];
		const stillHere = onThisPage();
		try {
			const res = await deleteProject(force ? { project, force: true } : { project });
			if (res.ok) {
				toast.success(`Deleted the project ${res.data.project}`);
				open = false;
				if (stillHere()) ondeleted?.();
				return;
			}
			const hold = holdOf(res);
			if (hold !== null) {
				held = hold.names;
				problem = 'Not deleted: the project still has warehouses.';
			} else if (protectedObject(res) !== null) {
				isProtected = true;
				problem = 'Not deleted: the project is protected.';
			} else if (res.status === 404)
				// The catalog answers both alike, so that it does not tell which projects exist.
				problem =
					'Not deleted: the project is gone, or you may not delete it. Only an admin of it may.';
			else
				problem = writeFailed(res, {
					act: 'delete this project',
					maybe: 'it may have been deleted',
					rule: 'only an admin of it may',
				});
		} finally {
			busy = false;
		}
	}
</script>

<ConfirmByName
	bind:open
	{onOpenChange}
	title="Delete the project {project}"
	name={project}
	actionLabel="Delete project"
	{busy}
	error={problem}
	onconfirm={confirm}
>
	The project goes for good, with its roles, its labels, its maintenance policy and who may reach
	it.
	{#if held.length > 0}
		<span class="text-foreground mt-3 block" data-testid="delete-hold">
			<Sentence
				pieces={[
					'Delete these first: ',
					...listed(held.map((id) => ({ words: id, href: warehouseHref(project, id) }))),
					'.',
				]}
			/>
		</span>
	{/if}
	<!-- It stays once it is chosen, because the next try can fail for another reason. -->
	{#if isProtected || force}
		<label class="text-foreground mt-3 flex items-center gap-2">
			<Checkbox bind:checked={force} disabled={busy} />
			<span>Delete it although it is protected</span>
		</label>
	{/if}
</ConfirmByName>
