<script lang="ts">
	// Asks one of the access view's three questions. Each field takes free text and suggests what the model and
	// the graph hold.
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { Search } from '@lucide/svelte';
	import type { QueryKind } from './graph';

	type Props = {
		kind: QueryKind;
		user: string;
		relation: string;
		object: string;
		objectType: string;
		depth: number;
		busy: boolean;
		/** These four are the fields' suggestions. */
		types: readonly string[];
		relations: readonly string[];
		subjects: readonly string[];
		objects: readonly string[];
		/** What the object suggestions leave out. */
		objectsNote: string | null;
		onrun: (next: {
			kind: QueryKind;
			user: string;
			relation: string;
			object: string;
			objectType: string;
			depth: number;
		}) => void;
	};

	let {
		kind = $bindable(),
		user = $bindable(),
		relation = $bindable(),
		object = $bindable(),
		objectType = $bindable(),
		depth = $bindable(),
		busy,
		types,
		relations,
		subjects,
		objects,
		objectsNote,
		onrun,
	}: Props = $props();

	const SHAPES: { kind: QueryKind; label: string; hint: string }[] = [
		{ kind: 'what', label: 'What can…', hint: 'every object a subject reaches (ListObjects)' },
		{ kind: 'who', label: 'Who can…', hint: 'every subject holding a permission (ListUsers)' },
		{ kind: 'why', label: 'Why…', hint: 'the derivation, hop by hop (Check + Expand)' },
	];

	const ready = $derived.by(() => {
		if (kind === 'what') return !!user.trim() && !!relation.trim() && !!objectType.trim();
		if (kind === 'who') return !!object.trim() && !!relation.trim();
		return !!user.trim() && !!relation.trim() && !!object.trim();
	});

	const hint = $derived(SHAPES.find((s) => s.kind === kind)?.hint ?? '');

	function submit(event: SubmitEvent): void {
		event.preventDefault();
		if (!ready || busy) return;
		onrun({ kind, user, relation, object, objectType, depth });
	}
</script>

<form class="flex flex-col gap-2" onsubmit={submit}>
	<div class="flex flex-wrap items-center gap-1.5">
		{#each SHAPES as shape (shape.kind)}
			<Button
				type="button"
				size="sm"
				variant={kind === shape.kind ? 'default' : 'outline'}
				onclick={() => (kind = shape.kind)}
			>
				{shape.label}
			</Button>
		{/each}
		<span class="text-muted-foreground ml-1 text-[0.8125rem]">{hint}</span>
	</div>

	<div class="flex flex-wrap items-end gap-2">
		{#if kind === 'what' || kind === 'why'}
			<Field.Root label="Subject" class="w-56">
				{#snippet children(control)}
					<Input
						{...control}
						bind:value={user}
						list="access-subjects"
						class="font-mono text-[0.8125rem]"
						placeholder="user:alice, role:<id>#assignee"
					/>
				{/snippet}
			</Field.Root>
		{/if}

		<Field.Root label="Permission" class="w-44">
			{#snippet children(control)}
				<Input
					{...control}
					bind:value={relation}
					list="access-relations"
					class="font-mono text-[0.8125rem]"
					placeholder="can_read_data"
				/>
			{/snippet}
		</Field.Root>

		{#if kind === 'what'}
			<Field.Root label="Object type" class="w-40">
				{#snippet children(control)}
					<Input
						{...control}
						bind:value={objectType}
						list="access-types"
						class="font-mono text-[0.8125rem]"
						placeholder="table"
					/>
				{/snippet}
			</Field.Root>
		{:else}
			<Field.Root label="Object" class="w-64">
				{#snippet children(control)}
					<Input
						{...control}
						bind:value={object}
						list="access-objects"
						class="font-mono text-[0.8125rem]"
						placeholder="table:bronze$pages"
					/>
				{/snippet}
			</Field.Root>
		{/if}

		{#if kind === 'why'}
			<Field.Root label="Derivation depth" class="w-28">
				{#snippet children(control)}
					<Input
						{...control}
						type="number"
						min="1"
						max="6"
						bind:value={depth}
						class="font-mono text-[0.8125rem]"
					/>
				{/snippet}
			</Field.Root>
		{/if}

		<Button type="submit" size="sm" disabled={!ready || busy}>
			<Search size={13} />
			{busy ? 'Running…' : 'Run'}
		</Button>
	</div>

	{#if objectsNote !== null && kind !== 'what'}
		<p class="text-muted-foreground text-[0.8125rem]">{objectsNote}</p>
	{/if}

	<datalist id="access-types">
		{#each types as t (t)}<option value={t}></option>{/each}
	</datalist>
	<datalist id="access-relations">
		{#each relations as r (r)}<option value={r}></option>{/each}
	</datalist>
	<datalist id="access-subjects">
		{#each subjects as s (s)}<option value={s}></option>{/each}
	</datalist>
	<datalist id="access-objects">
		{#each objects as o (o)}<option value={o}></option>{/each}
	</datalist>
</form>
