<script lang="ts">
	// Why a person or role may (or may not) do something here: the catalog's answer for the subject and
	// action the reader picks (`access/check` on the object), and the graph around the object that holds
	// the path, read one hop at a time. The check clears the same bar as the object's grant listing, so
	// it is offered only where that listing was answered.
	import { Button } from '@riksarkivet/ui/button';
	import { Select } from '@riksarkivet/ui/select';
	import AccessGraph from '#lib/data/AccessGraph.svelte';
	import { checkAccess } from '#lib/data/remote/access-objects.api.ts';
	import PrincipalField from '#lib/people/PrincipalField.svelte';
	import Subject from '../identity/subject.svelte';
	import { refusalReason, type Level } from '../levels.ts';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Spinner } from '@riksarkivet/ui/spinner';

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
		<PrincipalField {project} label="Check for" bind:value={user} />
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
		<Spinner label="Asking the catalog…" showLabel />
	{:else if answer && !answer.ok}
		<Alert.Root variant="destructive" size="sm">
			<Alert.Title
				>The check was refused: {refusalReason(answer.status, answer.detail)}.</Alert.Title
			>
		</Alert.Root>
	{:else if answer?.ok}
		<Alert.Root variant={answer.data.allowed ? 'success' : 'warning'} size="sm" role="status">
			<Alert.Title data-testid="access-verdict">
				<Subject value={answer.data.user} />
				{answer.data.allowed ? 'can' : 'cannot'}
				<span class="font-mono">{answer.data.relation}</span> on this {focus?.kind}.
			</Alert.Title>
		</Alert.Root>
		<AccessGraph {levels} {project} subject={answer.data.user} />
	{/if}
</div>
