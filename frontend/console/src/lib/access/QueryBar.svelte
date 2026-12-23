<script lang="ts">
	// Asks who can, whether someone can, or what they can. What is picked here becomes the address once it is asked.
	import type { Snippet } from 'svelte';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Select } from '@ui-kit/core/select';
	import * as ToggleGroup from '@ui-kit/core/toggle-group';
	import { page } from '$app/state';
	import { capitalised } from '#lib/capitalised.ts';
	import PrincipalField from '#lib/people/PrincipalField.svelte';
	import { fetchStoredRole } from '#lib/remote/access.api.ts';
	import { roleIdOf } from '#lib/remote/people.api.ts';
	import { parseModelTypes } from '../access';
	import ActionField from './ActionField.svelte';
	import { kindWords, objectWords } from './asked-words.ts';
	import { definedRelations } from './model-graph';
	import ObjectField from './ObjectField.svelte';
	import { ASKS, questionIn, type Ask, type Question } from './question.ts';

	let {
		dsl,
		onask,
		children,
	}: {
		/** The authorization model's text; `null` until it is read. */
		dsl: string | null;
		onask: (question: Question) => void;
		/** Stands at the end of the row of questions. */
		children?: Snippet;
	} = $props();

	const LABELS: Readonly<Record<Ask, string>> = {
		why: 'Can they, and why?',
		who: 'Who can?',
		what: 'What can they do it to?',
	};

	const params = $derived(page.url.searchParams);
	// Each part is the address's until someone picks another, and every navigation sets it again.
	let ask = $derived<Ask>(ASKS.find((a) => a === params.get('q')) ?? 'why');
	let user = $derived(params.get('user') ?? page.data.me?.sub ?? '');
	let relation = $derived(params.get('relation') ?? '');
	let object = $derived(params.get('object') ?? '');
	let type = $derived(params.get('type') ?? 'table');

	const kind = $derived(ask === 'what' ? type : object.split(':')[0] || 'table');
	/** The types that something can be asked about: those with an action of their own. */
	const kinds = $derived(
		dsl === null
			? ['table']
			: parseModelTypes(dsl).filter((name) =>
					definedRelations(dsl, name).some((r) => r.startsWith('can_')),
				),
	);
	const unknown = $derived(
		dsl !== null && relation !== '' && !definedRelations(dsl, kind).includes(relation),
	);
	const question = $derived(
		questionIn(new URLSearchParams({ q: ask, user, relation, object, type })),
	);

	const role = $derived(roleIdOf(user));
	const roleRead = $derived(role === null ? null : fetchStoredRole(role));
	const roleName = $derived(roleRead?.current?.name ?? null);
</script>

<form
	class="flex flex-col gap-3"
	aria-label="Ask who can do what"
	onsubmit={(event) => {
		event.preventDefault();
		if (question !== null && !unknown) onask(question);
	}}
>
	<div class="flex flex-wrap items-center justify-between gap-1.5">
		<ToggleGroup.Root
			label="The question"
			bind:value={() => ask, (next) => (ask = ASKS.find((a) => a === next) ?? ask)}
		>
			{#each ASKS as one (one)}
				<ToggleGroup.Item value={one}>{LABELS[one]}</ToggleGroup.Item>
			{/each}
		</ToggleGroup.Root>
		{@render children?.()}
	</div>
	<div
		class={[
			'grid items-end gap-3',
			ask === 'who'
				? 'grid-cols-[repeat(2,minmax(0,1fr))_auto]'
				: 'grid-cols-[repeat(3,minmax(0,1fr))_auto]',
		]}
	>
		{#if ask !== 'who'}
			<Field.Root label="Person or role" class="min-w-0">
				{#snippet children({ id })}
					<PrincipalField
						{id}
						bind:value={user}
						label="Person or role"
						name={roleName === null ? null : `role ${roleName}`}
						searchable
					/>
				{/snippet}
			</Field.Root>
		{/if}
		<Field.Root label="What they do" class="min-w-0">
			{#snippet children({ id })}
				<ActionField {id} bind:value={relation} label="What they do" {dsl} {kind} />
			{/snippet}
		</Field.Root>
		{#if ask === 'what'}
			<Field.Root label="Kind of object" class="min-w-0">
				{#snippet children({ id })}
					<Select
						{id}
						bind:value={type}
						ariaLabel="Kind of object"
						options={kinds.map((name) => ({ value: name, label: capitalised(kindWords(name)) }))}
					/>
				{/snippet}
			</Field.Root>
		{:else}
			<Field.Root label="Object" class="min-w-0">
				{#snippet children({ id })}
					<ObjectField {id} bind:value={object} label="Object" shown={objectWords(object)} />
				{/snippet}
			</Field.Root>
		{/if}
		<Button type="submit" disabled={question === null || unknown}>Ask</Button>
	</div>
	{#if unknown}
		<p class="text-muted-foreground m-0" role="status">
			There is no <span class="font-mono">{relation}</span> on a {kindWords(kind)}. Pick what they
			do again.
		</p>
	{/if}
</form>
