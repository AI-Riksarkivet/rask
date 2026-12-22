<script lang="ts">
	// Whether a subject the reader picks may do an action here, and the graph that shows why. The check needs
	// the same permission as the object's `access/list`, so render this only where that was answered.
	import { Button } from '@ui-kit/core/button';
	import { Select } from '@ui-kit/core/select';
	import AccessGraph from '#lib/data/AccessGraph.svelte';
	import { checkAccess } from '#lib/data/remote/access-objects.api.ts';
	import PrincipalField from '#lib/people/PrincipalField.svelte';
	import Subject from '../identity/subject.svelte';
	import { refusalReason, type Level } from '../levels.ts';
	import * as Alert from '@ui-kit/core/alert';
	import { Spinner } from '@ui-kit/core/spinner';

	let {
		levels,
		project,
		relations,
	}: {
		/** The object first, then each container above it. */
		levels: readonly Level[];
		project: string | null;
		/** The `can_*` actions that may be asked. */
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
