<script lang="ts">
	/**
	 * The labels a project defines, with the controls to define, change and delete one, which only its admin may use.
	 * A change can only add to a label's scope and allowed values (400 otherwise), and a label that an object carries
	 * cannot be deleted (409).
	 */
	import { Trash2 } from '@lucide/svelte';
	import ConfirmByName from '#lib/ConfirmByName.svelte';
	import OneFieldDialog from '#lib/OneFieldDialog.svelte';
	import type { ApiFailure } from '#lib/api/client.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import { writeFailed } from '#lib/write-failed.ts';
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import * as Table from '@ui-kit/core/table';
	import * as Alert from '@ui-kit/core/alert';
	import { Spinner } from '@ui-kit/core/spinner';
	import {
		KIND_NAMES,
		LABEL_KINDS,
		type LabelDefinition,
		type LabelKind,
		type LabelScope,
	} from './labels.ts';
	import { defineLabel, deleteLabel, fetchLabelDefinitions } from './remote/labels.api.ts';
	import NothingHere from '#lib/NothingHere.svelte';

	let { project }: { project: string } = $props();

	const read = $derived(fetchLabelDefinitions(project));
	const definitions = $derived(read.current);
	const sorted = $derived(
		definitions?.ok ? [...definitions.data].sort((a, b) => a.name.localeCompare(b.name)) : [],
	);

	const gates = gatesFor(() => ({ kind: 'project', id: project }), ['can_administer']);
	/** Whether the reader may define, change and delete a label. */
	const mayDefine = $derived(gates.may('can_administer'));

	let name = $state('');
	let description = $state('');
	let kind = $state<LabelKind>('marker');
	let onNamespaces = $state(false);
	let onTables = $state(true);
	let allowed = $state('');
	/** The definition the form was opened from; `null` for a new label. */
	let evolving = $state<LabelDefinition | null>(null);
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);

	const scope = $derived<LabelScope[]>([
		...(onNamespaces ? (['namespace'] as const) : []),
		...(onTables ? (['table'] as const) : []),
	]);
	const allowedValues = $derived(
		allowed
			.split(',')
			.map((v) => v.trim())
			.filter((v) => v !== ''),
	);
	const hint = $derived(
		!name.trim()
			? 'Name the label.'
			: scope.length === 0
				? 'Choose what it applies to: namespaces, tables or both.'
				: kind === 'enumerated' && allowedValues.length === 0
					? 'List its allowed values, separated by commas.'
					: null,
	);

	function chooseKind(value: string): void {
		const chosen = LABEL_KINDS.find((k) => k === value);
		if (chosen) kind = chosen;
	}

	function evolve(d: LabelDefinition): void {
		evolving = d;
		name = d.name;
		description = d.description ?? '';
		kind = d.kind;
		onNamespaces = d.scope.includes('namespace');
		onTables = d.scope.includes('table');
		allowed = (d.allowed_values ?? []).join(', ');
		message = null;
	}

	function reset(): void {
		evolving = null;
		name = '';
		description = '';
		kind = 'marker';
		onNamespaces = false;
		onTables = true;
		allowed = '';
	}

	const failed = (failure: ApiFailure, done: 'defined' | 'renamed' | 'deleted'): string =>
		writeFailed(failure, {
			act: 'change the labels of this project',
			maybe: `the label may have been ${done}`,
			rule: 'only an admin of the project may',
		});

	async function submit(): Promise<void> {
		if (busy || hint !== null) return;
		busy = true;
		message = null;
		const label = name.trim();
		try {
			const res = await defineLabel({
				project,
				label: {
					name: label,
					description: description.trim() || undefined,
					scope,
					kind,
					allowed_values: kind === 'enumerated' ? allowedValues : undefined,
				},
			});
			if (res.ok) {
				message = { ok: true, text: `${evolving ? 'Updated' : 'Defined'} label ${label}.` };
				reset();
			} else message = { ok: false, text: failed(res, 'defined') };
		} finally {
			busy = false;
		}
	}

	/** The label whose rename is open. */
	let renaming = $state<LabelDefinition | null>(null);

	async function rename(d: LabelDefinition, to: string): Promise<string | null> {
		message = null;
		const res = await defineLabel({
			project,
			label: {
				name: to,
				renamed_from: d.name,
				description: d.description,
				scope: d.scope,
				kind: d.kind,
				allowed_values: d.allowed_values,
			},
		});
		if (!res.ok) return failed(res, 'renamed');
		if (evolving?.name === d.name) reset();
		message = { ok: true, text: `Renamed label ${d.name} to ${to}.` };
		return null;
	}

	/** The label whose delete is asked about. */
	let deleting = $state<LabelDefinition | null>(null);
	let deleteOpen = $state(false);
	let deleteError = $state<string | null>(null);

	async function remove(): Promise<void> {
		if (busy || deleting === null) return;
		const { name: label } = deleting;
		busy = true;
		message = null;
		deleteError = null;
		try {
			const res = await deleteLabel({ project, name: label });
			if (res.ok) {
				deleteOpen = false;
				message = { ok: true, text: `Deleted label ${label}.` };
				if (evolving?.name === label) reset();
			} else deleteError = failed(res, 'deleted');
		} finally {
			busy = false;
		}
	}
</script>

<section class="mb-6" aria-labelledby="project-labels-heading" data-testid="project-labels">
	<h2 id="project-labels-heading" class="mb-2 text-base">Labels</h2>
	<p class="text-muted-foreground mb-2 max-w-[78ch] text-sm">
		Labels this project defines. Anyone with modifier access to a table or a namespace in it can
		attach them, to describe it and to find it by. A label grants and refuses nothing.
	</p>

	{#if definitions === undefined}
		<Spinner label="Loading labels…" showLabel />
	{:else if !definitions.ok}
		<ReadFailed what="The labels" failure={definitions} onretry={() => void read.refresh()} />
	{:else if sorted.length === 0}
		<NothingHere>This project defines no label yet.</NothingHere>
	{:else}
		<Table.Root class="text-sm">
			<Table.Header>
				<Table.Row>
					<Table.Head>Label</Table.Head>
					<Table.Head>Kind</Table.Head>
					<Table.Head>Applies to</Table.Head>
					<Table.Head>Allowed values</Table.Head>
					<Table.Head>Description</Table.Head>
					{#if mayDefine}<Table.Head><span class="sr-only">Actions</span></Table.Head>{/if}
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each sorted as d (d.name)}
					<Table.Row>
						<Table.Cell>{d.name}</Table.Cell>
						<Table.Cell>{KIND_NAMES[d.kind]}</Table.Cell>
						<Table.Cell>{d.scope.map((s) => `${s}s`).join(', ')}</Table.Cell>
						<Table.Cell>{(d.allowed_values ?? []).join(', ') || '—'}</Table.Cell>
						<Table.Cell class="whitespace-normal">{d.description ?? ''}</Table.Cell>
						{#if mayDefine}<Table.Cell class="text-right">
								<Button
									variant="ghost"
									size="sm"
									aria-label="Evolve label {d.name}"
									onclick={() => evolve(d)}>Evolve</Button
								>
								<Button
									variant="ghost"
									size="sm"
									aria-label="Rename label {d.name}"
									onclick={() => (renaming = d)}>Rename</Button
								>
								<Button
									variant="ghost"
									size="sm"
									aria-label="Delete label {d.name}"
									onclick={() => {
										deleting = d;
										deleteError = null;
										deleteOpen = true;
									}}
								>
									<Trash2 size={12} />
								</Button>
							</Table.Cell>{/if}
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
	{/if}

	{#if definitions?.ok && mayDefine}
		<form
			class="mt-3 flex flex-wrap items-end gap-3 rounded-lg border p-3 text-sm"
			aria-label={evolving ? `Evolve label ${evolving.name}` : 'Define a label'}
			onsubmit={(e) => {
				e.preventDefault();
				void submit();
			}}
		>
			<label class="text-muted-foreground flex flex-col gap-1">
				Name
				<Input
					class="w-48"
					bind:value={name}
					placeholder="pii or team.owner"
					aria-label="Label name"
					disabled={evolving !== null}
				/>
			</label>
			<label class="text-muted-foreground flex flex-col gap-1">
				Kind
				<Select
					value={kind}
					onValueChange={chooseKind}
					ariaLabel="Label kind"
					disabled={evolving !== null}
					options={LABEL_KINDS.map((k) => ({ value: k, label: KIND_NAMES[k] }))}
				/>
			</label>
			<fieldset class="text-muted-foreground flex flex-col gap-1">
				<legend class="mb-1">Applies to</legend>
				<span class="flex gap-3">
					<label class="flex items-center gap-1.5"
						><Checkbox
							bind:checked={onNamespaces}
							disabled={evolving?.scope.includes('namespace') ?? false}
						/> namespaces</label
					>
					<label class="flex items-center gap-1.5"
						><Checkbox
							bind:checked={onTables}
							disabled={evolving?.scope.includes('table') ?? false}
						/> tables</label
					>
				</span>
			</fieldset>
			{#if kind === 'enumerated'}
				<label class="text-muted-foreground flex flex-col gap-1">
					Allowed values
					<Input
						class="w-56"
						bind:value={allowed}
						placeholder="public, internal, restricted"
						aria-label="Allowed values"
					/>
				</label>
			{/if}
			<label class="text-muted-foreground flex min-w-48 flex-1 flex-col gap-1">
				Description
				<Input bind:value={description} aria-label="Label description" />
			</label>
			<div class="flex items-center gap-2">
				<Button
					type="submit"
					disabled={busy || hint !== null}
					aria-describedby={hint ? 'label-define-hint' : undefined}
				>
					{evolving ? 'Save label' : 'Define label'}
				</Button>
				{#if evolving}
					<Button variant="ghost" onclick={reset}>Cancel</Button>
				{/if}
			</div>
			{#if hint}
				<p class="text-muted-foreground basis-full" id="label-define-hint">{hint}</p>
			{:else if evolving}
				<p class="text-muted-foreground basis-full">
					A label’s kind never changes, and what it applies to and its allowed values only grow, so
					every label already attached stays valid.
				</p>
			{/if}
		</form>
	{/if}
	<WriteGateNote gates={gates.all} />
	{#if message}
		<Alert.Root
			live={message.ok ? 'polite' : 'assertive'}
			variant={message.ok ? 'success' : 'destructive'}
			size="sm"
			class="mt-2"
		>
			<Alert.Title>{message.text}</Alert.Title>
		</Alert.Root>
	{/if}
</section>

<ConfirmByName
	bind:open={deleteOpen}
	title="Delete label {deleting?.name ?? ''}"
	name={deleting?.name ?? ''}
	actionLabel="Delete label"
	{busy}
	error={deleteError}
	onconfirm={remove}
>
	The label goes for good. The catalog refuses while a table or a namespace carries it, so take it
	off them first. One that was dropped loses it, and is restored without it.
</ConfirmByName>

{#if renaming}
	{@const label = renaming}
	<OneFieldDialog
		title="Rename label {label.name}"
		explanation="The tables and namespaces that carry it keep it, and show the new name."
		label="New name"
		initial={label.name}
		required
		action="Rename label"
		save={(to) => rename(label, to)}
		onclose={() => (renaming = null)}
	/>
{/if}
