<script lang="ts">
	/**
	 * A table's or namespace's labels, with the controls to attach and remove one for a reader who may. What can be
	 * attached is read from the object, because someone who may label it need not be a member of its project.
	 */
	import { X } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import * as Field from '@ui-kit/core/field';
	import { Button } from '@ui-kit/core/button';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import type { ApiFailure } from '#lib/api/client.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import { definitionsFor, type LabelDefinition, type LabelScope } from './labels.ts';
	import LabelChip from './LabelChip.svelte';
	import { fetchObjectLabels, removeObjectLabel, setObjectLabel } from './remote/labels.api.ts';
	import { fetchWarehouses } from './remote/warehouses.api.ts';
	import NothingHere from '#lib/NothingHere.svelte';

	let {
		kind,
		id,
		changeable = true,
	}: {
		kind: LabelScope;
		id: string;
		/** False where the labels are only shown. */
		changeable?: boolean;
	} = $props();
	const heading = $props.id();

	/** The object's project, whose lists a write reads again; undefined where the caller cannot see the warehouse. */
	const warehousesRead = fetchWarehouses();
	const project = $derived.by((): string | undefined => {
		const res = warehousesRead.current;
		if (!res?.ok) return undefined;
		return res.data.find((w) => w.id === warehouseOf(id))?.project;
	});

	const labelsRead = $derived(fetchObjectLabels({ kind, id }));
	const carried = $derived(labelsRead.current);
	/** The catalog answers 400 for an object in no project, which can carry no label. */
	const shown = $derived(carried !== undefined && (carried.ok || carried.status !== 400));

	const gates = gatesFor(() => (shown && changeable ? { kind, id } : null), ['can_label']);
	const mayLabel = $derived(gates.may('can_label'));

	const offered = $derived<LabelDefinition[]>(
		carried?.ok ? definitionsFor(carried.data.available ?? [], kind) : [],
	);

	let chosen = $state('');
	let value = $state('');
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);

	formInPanel({ typed: () => chosen !== '', busy: () => busy });

	const definition = $derived(offered.find((d) => d.name === chosen) ?? null);
	const valueMissing = $derived(
		definition !== null && definition.kind !== 'marker' && !value.trim(),
	);

	function choose(name: string): void {
		chosen = name;
		value = '';
		message = null;
	}

	function fail(failure: ApiFailure, done: 'attached' | 'removed'): void {
		message = {
			ok: false,
			text: writeFailed(failure, {
				act: `change the labels of this ${kind}`,
				maybe: `the label may have been ${done}`,
				rule: MODIFIERS_ONLY,
			}),
		};
	}

	async function attach(): Promise<void> {
		if (busy || definition === null || valueMissing) return;
		busy = true;
		message = null;
		// Another label can be picked before this one is answered.
		const { name } = definition;
		try {
			const res = await setObjectLabel({
				kind,
				id,
				project,
				name,
				value: definition.kind === 'marker' ? undefined : value.trim(),
			});
			if (res.ok) {
				message = { ok: true, text: `Labelled ${name}.` };
				chosen = '';
				value = '';
			} else fail(res, 'attached');
		} finally {
			busy = false;
		}
	}

	async function remove(name: string): Promise<void> {
		if (busy) return;
		busy = true;
		message = null;
		try {
			const res = await removeObjectLabel({ kind, id, project, name });
			if (res.ok) message = { ok: true, text: `Removed ${name}.` };
			else fail(res, 'removed');
		} finally {
			busy = false;
		}
	}
</script>

{#if shown}
	<section aria-labelledby={heading} data-testid="object-labels">
		<h2 id={heading} class="mb-2 text-base">Labels</h2>
		{#if carried && !carried.ok}
			<ReadFailed what="The labels" failure={carried} onretry={() => void labelsRead.refresh()} />
		{:else if carried?.ok}
			{@const names = Object.keys(carried.data.labels).sort()}
			{#if names.length === 0}
				<NothingHere>This {kind} carries no label.</NothingHere>
			{:else}
				<ul class="flex flex-wrap gap-1.5" aria-label="Labels on this {kind}">
					{#each names as name (name)}
						<li class="inline-flex items-center gap-0.5">
							<LabelChip
								{name}
								value={carried.data.labels[name] ?? null}
								attachment={carried.data.attachments[name]}
							/>
							{#if mayLabel}
								<Button
									variant="ghost"
									size="icon-xs"
									class="text-muted-foreground hover:text-foreground size-5"
									aria-label="Remove label {name}"
									disabled={busy}
									onclick={() => void remove(name)}
								>
									<X size={12} />
								</Button>
							{/if}
						</li>
					{/each}
				</ul>
			{/if}
		{/if}

		{#if !mayLabel || !carried?.ok}
			<!-- No control: the reader may not label it, or its labels are not known. -->
		{:else if offered.length === 0}
			<p class="text-muted-foreground mt-2 text-sm">
				Its project defines no label for a {kind}.
			</p>
		{:else}
			<form
				class="mt-2 flex flex-wrap items-center gap-2"
				aria-label="Add a label"
				onsubmit={(e) => {
					e.preventDefault();
					void attach();
				}}
			>
				<Select
					value={chosen}
					ariaLabel="Label to add"
					placeholder="Pick a label"
					options={offered.map((d) => ({ value: d.name, label: d.name }))}
					onValueChange={choose}
				/>
				{#if definition?.kind === 'enumerated'}
					<Select
						bind:value
						ariaLabel="Label value"
						placeholder="Pick a value"
						options={(definition.allowed_values ?? []).map((v) => ({ value: v, label: v }))}
					/>
				{:else if definition?.kind === 'free_text'}
					<Field.Root label="Label value" inline>
						{#snippet children(control)}
							<Input {...control} class="w-56" bind:value maxlength={256} />
						{/snippet}
					</Field.Root>
				{/if}
				<Button type="submit" disabled={busy || definition === null || valueMissing}>
					Add label
				</Button>
				{#if definition?.description}
					<p class="text-muted-foreground basis-full text-sm">{definition.description}</p>
				{/if}
			</form>
		{/if}
		{#if message}
			<Alert.Root
				live={message.ok ? 'polite' : 'assertive'}
				variant={message.ok ? 'success' : 'destructive'}
				size="sm"
				class="mt-2 text-sm"
			>
				<Alert.Title>{message.text}</Alert.Title>
			</Alert.Root>
		{/if}
	</section>
{/if}
