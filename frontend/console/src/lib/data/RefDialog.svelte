<script lang="ts" module>
	/** `branch` and `tag` create one, `move` moves the tag to another version. */
	export type RefDialogMode =
		| { kind: 'branch' }
		| { kind: 'tag'; version?: number }
		| { kind: 'move'; tag: string };
</script>

<script lang="ts">
	// The dialog that creates a branch or a tag, or moves a tag.
	import { Button } from '@ui-kit/core/button';
	import { Dialog } from '@ui-kit/core/dialog';
	import * as Alert from '@ui-kit/core/alert';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import { Select } from '@ui-kit/core/select';
	import { toast } from '@ui-kit/core/toast';
	import type { ApiFailure } from '#lib/api/client.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import { createTableBranch, createTableTag, moveTableTag } from './remote/catalog.api';

	let {
		open = $bindable(false),
		mode,
		table,
		versionOptions,
	}: {
		open?: boolean;
		mode: RefDialogMode;
		table: string;
		versionOptions: { value: string; label: string }[];
	} = $props();

	/** Fresh for each opening, whoever opened it, or a name or a version picked for one tag would be sent for another. */
	const form = $derived.by(() => {
		void open;
		const fresh = $state<{ name: string; version: string; error: string | null }>({
			name: '',
			version: '',
			error: null,
		});
		return fresh;
	});
	const name = $derived(form.name.trim());
	let busy = $state(false);

	const fixedVersion = $derived(mode.kind === 'tag' ? mode.version : undefined);
	const title = $derived(
		mode.kind === 'branch'
			? 'Create a branch'
			: mode.kind === 'move'
				? `Move tag ${mode.tag}`
				: fixedVersion !== undefined
					? `Tag version ${fixedVersion}`
					: 'Create a tag',
	);
	const ready = $derived(
		mode.kind === 'branch'
			? name !== ''
			: mode.kind === 'move'
				? form.version !== ''
				: name !== '' && (fixedVersion !== undefined || form.version !== ''),
	);

	const TAGGERS = 'only a tagger, a modifier or an owner of it may';

	function refusal(failure: ApiFailure): string {
		if (mode.kind === 'move')
			return writeFailed(failure, {
				act: 'move a tag of this table',
				maybe: 'the tag may have moved',
				rule: TAGGERS,
			});
		return writeFailed(failure, {
			act: `create a ${mode.kind} of this table`,
			maybe: `the ${mode.kind} may have been created`,
			rule: mode.kind === 'branch' ? MODIFIERS_ONLY : TAGGERS,
			taken: `A ${mode.kind} of that name already exists.`,
		});
	}

	const done = $derived(
		mode.kind === 'branch'
			? `Created the branch ${name}`
			: mode.kind === 'move'
				? `Moved the tag ${mode.tag} to v${form.version}`
				: `Tagged v${fixedVersion ?? form.version} as ${name}`,
	);

	async function submit(): Promise<void> {
		if (busy || !ready) return;
		busy = true;
		form.error = null;
		const version = Number(form.version);
		// The page may show another version by the time this is answered.
		const said = done;
		try {
			const res = await (mode.kind === 'branch'
				? createTableBranch({ table, name, fromVersion: form.version === '' ? null : version })
				: mode.kind === 'move'
					? moveTableTag({ table, tag: mode.tag, version })
					: createTableTag({ table, tag: name, version: fixedVersion ?? version }));
			if (res.ok) {
				toast.success(said);
				open = false;
			} else form.error = refusal(res);
		} finally {
			busy = false;
		}
	}
</script>

<Dialog.Root
	bind:open={
		() => open,
		unlessBusy(
			() => busy,
			(next) => (open = next),
		)
	}
>
	<Dialog.Content data-testid="ref-dialog">
		<Dialog.Title>{title}</Dialog.Title>
		<Dialog.Description>
			{#if mode.kind === 'branch'}
				A branch starts at a version of main, and what is written to it from there on leaves main as
				it is.
			{:else if mode.kind === 'move'}
				The tag will name the version you pick instead of the one it names now.
			{:else}
				A tag names one version, so a pipeline can read that version by name.
			{/if}
		</Dialog.Description>
		<form
			class="flex flex-col gap-4"
			onsubmit={(event) => {
				event.preventDefault();
				void submit();
			}}
		>
			{#if mode.kind !== 'move'}
				<Field.Root label={mode.kind === 'branch' ? 'Branch name' : 'Tag name'}>
					{#snippet children(control)}
						<Input {...control} autocomplete="off" bind:value={form.name} />
					{/snippet}
				</Field.Root>
			{/if}
			{#if fixedVersion === undefined}
				{@const label = mode.kind === 'branch' ? 'From version' : 'Version'}
				<Field.Root {label}>
					{#snippet children({ id })}
						<Select
							{id}
							bind:value={form.version}
							ariaLabel={label}
							placeholder={mode.kind === 'branch' ? 'The latest' : 'Pick a version'}
							options={versionOptions}
						/>
					{/snippet}
				</Field.Root>
			{/if}
			{#if form.error}
				<Alert.Root live="assertive" variant="destructive" size="sm"
					><Alert.Title>{form.error}</Alert.Title></Alert.Root
				>
			{/if}
			<div class="flex justify-end gap-2">
				<Button type="button" variant="ghost" disabled={busy} onclick={() => (open = false)}
					>Cancel</Button
				>
				<Button type="submit" disabled={busy || !ready}>
					{#if mode.kind === 'move'}{busy ? 'Moving…' : 'Move tag'}{:else}{busy
							? 'Creating…'
							: `Create ${mode.kind}`}{/if}
				</Button>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
