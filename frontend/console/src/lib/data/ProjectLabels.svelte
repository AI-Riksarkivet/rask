<script lang="ts">
	/**
	 * The labels a project defines, with the controls to define, change and delete one, which only its admin may use.
	 * A change can only add to a label's scope and allowed values (400 otherwise), and a label that an object carries
	 * cannot be deleted (409).
	 */
	import { Trash2 } from '@lucide/svelte';
	import OneFieldDialog from '#lib/OneFieldDialog.svelte';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';
	import { Button } from '@ui-kit/core/button';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import * as Table from '@ui-kit/core/table';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import {
		KIND_NAMES,
		LABEL_KINDS,
		type LabelDefinition,
		type LabelKind,
		type LabelScope,
	} from './labels.ts';
	import { defineLabel, deleteLabel, fetchLabelDefinitions } from './remote/labels.api.ts';

	let { project }: { project: string } = $props();

	const read = $derived(fetchLabelDefinitions(project));
	const definitions = $derived(read.current);
	const sorted = $derived(
		definitions?.ok ? [...definitions.data].sort((a, b) => a.name.localeCompare(b.name)) : [],
	);

	/** What defining, changing and deleting a label ask of the project. */
	const DEFINE = 'can_administer';
	$effect(() => {
		judge([{ kind: 'project', id: project, relations: [DEFINE] }]);
	});
	const defineGate = $derived(gateOf('project', project, [DEFINE]));
	const mayDefine = $derived(defineGate.state === 'allowed');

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

	function fail(status: number, detail: string, act: string): void {
		if (status === 401) message = { ok: false, text: `Sign in to ${act} a label.` };
		else if (status === 403)
			message = {
				ok: false,
				text: `Denied: ${act === 'delete' ? 'deleting' : 'defining'} a label needs project-admin access (can_administer).`,
			};
		else if (status === 0)
			message = {
				ok: false,
				text: `Not confirmed: the catalog did not answer, so the label may have been ${act === 'delete' ? 'deleted' : 'defined'}.`,
			};
		else message = { ok: false, text: detail };
	}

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
			} else fail(res.status, res.detail, 'define');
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
		if (!res.ok)
			return res.status === 0
				? 'Not confirmed: the catalog did not answer, so the label may have been renamed.'
				: res.detail;
		if (evolving?.name === d.name) reset();
		message = { ok: true, text: `Renamed label ${d.name} to ${to}.` };
		return null;
	}

	async function remove(d: LabelDefinition): Promise<void> {
		if (busy) return;
		busy = true;
		message = null;
		try {
			const res = await deleteLabel({ project, name: d.name });
			if (res.ok) {
				message = { ok: true, text: `Deleted label ${d.name}.` };
				if (evolving?.name === d.name) reset();
			} else fail(res.status, res.detail, 'delete');
		} finally {
			busy = false;
		}
	}
</script>

<section class="mb-6" aria-labelledby="project-labels-heading" data-testid="project-labels">
	<h2 id="project-labels-heading" class="mb-2 text-sm">Labels</h2>
	<p class="text-muted-foreground mb-2 max-w-[78ch] text-[0.8125rem]">
		Labels this project defines. Anyone with modifier access to a table or a namespace in it can
		attach them, to describe it and to find it by. A label grants and refuses nothing.
	</p>

	{#if definitions === undefined}
		<Spinner label="Loading labels…" showLabel />
	{:else if !definitions.ok}
		<Alert.Root variant="destructive" size="sm">
			<Alert.Title>
				The labels could not be read (HTTP {definitions.status}): {definitions.detail}
			</Alert.Title>
		</Alert.Root>
	{:else if sorted.length === 0}
		<Empty.Root size="sm" align="start">
			<Empty.Description>This project defines no label yet.</Empty.Description>
		</Empty.Root>
	{:else}
		<Table.Root class="text-[0.8125rem]">
			<Table.Header>
				<Table.Row>
					<Table.Head>label</Table.Head>
					<Table.Head>kind</Table.Head>
					<Table.Head>applies to</Table.Head>
					<Table.Head>allowed values</Table.Head>
					<Table.Head>description</Table.Head>
					{#if mayDefine}<Table.Head><span class="sr-only">actions</span></Table.Head>{/if}
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each sorted as d (d.name)}
					<Table.Row>
						<Table.Cell class="font-mono">{d.name}</Table.Cell>
						<Table.Cell>{KIND_NAMES[d.kind]}</Table.Cell>
						<Table.Cell>{d.scope.map((s) => `${s}s`).join(', ')}</Table.Cell>
						<Table.Cell class="font-mono">{(d.allowed_values ?? []).join(', ') || '—'}</Table.Cell>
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
									disabled={busy}
									onclick={() => void remove(d)}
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
			class="border-border mt-3 flex flex-wrap items-end gap-3 rounded-md border p-3 text-[0.8125rem]"
			aria-label={evolving ? `Evolve label ${evolving.name}` : 'Define a label'}
			onsubmit={(e) => {
				e.preventDefault();
				void submit();
			}}
		>
			<label class="text-muted-foreground flex flex-col gap-1">
				Name
				<Input
					class="h-8 w-48 font-mono"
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
						class="h-8 w-56 font-mono"
						bind:value={allowed}
						placeholder="public, internal, restricted"
						aria-label="Allowed values"
					/>
				</label>
			{/if}
			<label class="text-muted-foreground flex min-w-48 flex-1 flex-col gap-1">
				Description
				<Input class="h-8" bind:value={description} aria-label="Label description" />
			</label>
			<div class="flex items-center gap-2">
				<Button
					type="submit"
					size="sm"
					disabled={busy || hint !== null}
					aria-describedby={hint ? 'label-define-hint' : undefined}
				>
					{evolving ? 'Save label' : 'Define label'}
				</Button>
				{#if evolving}
					<Button variant="ghost" size="sm" onclick={reset}>Cancel</Button>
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
	<WriteGateNote gates={[defineGate]} />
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

{#if renaming}
	{@const label = renaming}
	<OneFieldDialog
		title="Rename label {label.name}"
		explanation="The tables and namespaces that carry it keep it, and show the new name."
		label="New name"
		initial={label.name}
		required
		mono
		action="Rename label"
		save={(to) => rename(label, to)}
		onclose={() => (renaming = null)}
	/>
{/if}
