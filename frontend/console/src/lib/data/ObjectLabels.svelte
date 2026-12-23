<script lang="ts">
	/**
	 * A table's or namespace's labels, with the controls to attach and remove one for a reader who may. What can be
	 * attached is read from the object, because someone who may label it need not be a member of its project.
	 */
	import { X } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import * as Field from '@ui-kit/core/field';
	import { Button } from '@ui-kit/core/button';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { definitionsFor, type LabelDefinition, type LabelScope } from './labels.ts';
	import LabelChip from './LabelChip.svelte';
	import { fetchObjectLabels, removeObjectLabel, setObjectLabel } from './remote/labels.api.ts';
	import { fetchWarehouses } from './remote/warehouses.api.ts';

	let { kind, id }: { kind: LabelScope; id: string } = $props();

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

	const gates = gatesFor(() => (shown ? { kind, id } : null), ['can_label']);
	const mayLabel = $derived(gates.may('can_label'));

	const offered = $derived<LabelDefinition[]>(
		carried?.ok ? definitionsFor(carried.data.available ?? [], kind) : [],
	);

	let chosen = $state('');
	let value = $state('');
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);

	const definition = $derived(offered.find((d) => d.name === chosen) ?? null);
	const valueMissing = $derived(
		definition !== null && definition.kind !== 'marker' && !value.trim(),
	);

	function choose(name: string): void {
		chosen = name;
		value = '';
		message = null;
	}

	function fail(status: number, detail: string, verb: string): void {
		if (status === 401) message = { ok: false, text: `Sign in to ${verb} a label.` };
		else if (status === 403)
			message = {
				ok: false,
				text: `Denied: ${verb === 'remove' ? 'removing' : 'attaching'} a label on this ${kind} needs modifier access (can_label).`,
			};
		else if (status === 0)
			message = {
				ok: false,
				text: `Not confirmed: the catalog did not answer, so the label may have been ${verb === 'remove' ? 'removed' : 'attached'}.`,
			};
		else message = { ok: false, text: detail };
	}

	async function attach(): Promise<void> {
		if (busy || definition === null || valueMissing) return;
		busy = true;
		message = null;
		try {
			const res = await setObjectLabel({
				kind,
				id,
				project,
				name: definition.name,
				value: definition.kind === 'marker' ? undefined : value.trim(),
			});
			if (res.ok) {
				message = { ok: true, text: `Labelled ${definition.name}.` };
				chosen = '';
				value = '';
			} else fail(res.status, res.detail, 'attach');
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
			else fail(res.status, res.detail, 'remove');
		} finally {
			busy = false;
		}
	}
</script>

{#if shown}
	<section class="mb-5" aria-labelledby="labels-heading" data-testid="object-labels">
		<h2
			id="labels-heading"
			class="text-muted-foreground mb-2 text-[0.8125rem] tracking-wider uppercase"
		>
			Labels
		</h2>
		{#if carried && !carried.ok}
			<Alert.Root variant="destructive" size="sm" class="text-[0.8125rem]">
				<Alert.Title
					>The labels could not be read (HTTP {carried.status}): {carried.detail}</Alert.Title
				>
			</Alert.Root>
		{:else if carried?.ok}
			{@const names = Object.keys(carried.data.labels).sort()}
			{#if names.length === 0}
				<Empty.Root size="sm" align="start" class="py-0">
					<Empty.Description class="group-data-[size=sm]/empty:text-sm"
						>This {kind} carries no label.</Empty.Description
					>
				</Empty.Root>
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

		<WriteGateNote gates={gates.all} />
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
					placeholder="label…"
					options={offered.map((d) => ({ value: d.name, label: d.name }))}
					onValueChange={choose}
				/>
				{#if definition?.kind === 'enumerated'}
					<Select
						bind:value
						ariaLabel="Label value"
						placeholder="value…"
						options={(definition.allowed_values ?? []).map((v) => ({ value: v, label: v }))}
					/>
				{:else if definition?.kind === 'free_text'}
					<Field.Root label="Label value" inline>
						{#snippet children(control)}
							<Input {...control} class="h-8 w-56 font-mono" bind:value maxlength={256} />
						{/snippet}
					</Field.Root>
				{/if}
				<Button type="submit" size="sm" disabled={busy || definition === null || valueMissing}>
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
				class="mt-2 text-[0.8125rem]"
			>
				<Alert.Title>{message.text}</Alert.Title>
			</Alert.Root>
		{/if}
	</section>
{/if}
