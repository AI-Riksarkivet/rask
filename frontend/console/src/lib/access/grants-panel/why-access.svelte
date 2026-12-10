<script lang="ts">
	// Why a person or role may (or may not) do something here: the catalog's answer for the subject and
	// action the reader picks (`access/check` on the object), and the graph around the object that holds
	// the path, read one hop at a time. The check clears the same bar as the object's grant listing, so
	// it is offered only where that listing was answered.
	import { Button } from '@riksarkivet/ui/button';
	import { Select } from '@riksarkivet/ui/select';
	import AccessGraph from '#lib/data/AccessGraph.svelte';
	import { checkAccess } from '#lib/data/remote/access-objects.api.ts';
	import { PrincipalPicker } from '../principal-picker/index.ts';
	import Subject from '../identity/subject.svelte';
	import { refusalReason, type Level } from '../levels.ts';

	let {
		levels,
		project,
		relations,
	}: {
		/** The object first, then each container above it. */
		levels: readonly Level[];
		project: string | null;
		/** Every can_* action the model defines on the object, held or not: what may be asked. */
		relations: readonly string[];
	} = $props();

	const focus = $derived(levels[0]);

	let user = $state('');
	let relation = $state('');
	let asked = $state<{ user: string; relation: string } | null>(null);
	const answerRead = $derived(
		focus && asked ? checkAccess({ kind: focus.kind, id: focus.id, ...asked }) : null,
	);
	const answer = $derived(answerRead?.current);

	function ask(): void {
		const who = user.trim();
		if (!who || !relation) return;
		asked = { user: who, relation };
	}
</script>

<div class="flex flex-col gap-2">
	<div class="flex flex-wrap items-center gap-1.5">
		<PrincipalPicker {project} label="Check for" bind:value={user} />
		<Select
			bind:value={relation}
			ariaLabel="Action to check"
			placeholder="action…"
			options={relations.map((r) => ({ value: r, label: r }))}
		/>
		<Button variant="outline" size="sm" disabled={!user.trim() || !relation} onclick={ask}>
			Check
		</Button>
	</div>
	{#if asked && answer === undefined}
		<p class="text-muted-foreground m-0 text-xs">Asking the catalog…</p>
	{:else if answer && !answer.ok}
		<p class="text-muted-foreground m-0 text-xs">
			The check was refused: {refusalReason(answer.status, answer.detail)}.
		</p>
	{:else if answer?.ok}
		<p
			class={['m-0 text-xs', answer.data.allowed ? 'text-success' : 'text-destructive']}
			data-testid="access-verdict"
		>
			<Subject value={answer.data.user} />
			{answer.data.allowed ? 'can' : 'cannot'}
			<span class="font-mono">{answer.data.relation}</span> on this {focus?.kind}.
		</p>
		<AccessGraph {levels} {project} subject={answer.data.user} />
	{/if}
</div>
