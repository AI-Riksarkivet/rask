<script lang="ts" module>
	/** What the dialog does: `branch` creates one, `tag` creates one (on `version` when given), `move` moves the
	 *  tag `tag`. */
	export type RefDialogMode =
		| { kind: 'branch' }
		| { kind: 'tag'; version?: number }
		| { kind: 'move'; tag: string };
</script>

<script lang="ts">
	// The one dialog the Versions tab creates and moves its refs in: a new branch from a version, a new tag on a
	// version, or an existing tag moved to another. Nothing here is a form on the page until its action is
	// pressed; the dialog owns its draft, its one write in flight and its refusal, and closes on success.
	import { Button } from '@riksarkivet/ui/button';
	import { Dialog } from '@riksarkivet/ui/dialog';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Field from '@riksarkivet/ui/field';
	import { Input } from '@riksarkivet/ui/input';
	import { Select } from '@riksarkivet/ui/select';
	import type { ApiResult } from '#lib/api/client.ts';
	import { createTableBranch, createTableTag, moveTableTag } from './remote/catalog.api';

	let {
		open = $bindable(false),
		mode,
		table,
		versionOptions,
		onchange,
	}: {
		open?: boolean;
		mode: RefDialogMode;
		table: string;
		/** The versions a branch may start from or a tag may name, as select options. */
		versionOptions: { value: string; label: string }[];
		/** A write landed: the page reads the table's refs again. */
		onchange: () => void;
	} = $props();

	let name = $state('');
	let version = $state('');
	let busy = $state(false);
	let error = $state<string | null>(null);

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
			? name.trim() !== ''
			: mode.kind === 'move'
				? version !== ''
				: name.trim() !== '' && (fixedVersion !== undefined || version !== ''),
	);

	function reset(next: boolean): void {
		if (next) {
			name = '';
			version = '';
			error = null;
		}
		open = next;
	}

	function refusal(res: Extract<ApiResult<unknown>, { ok: false }>): string {
		if (res.status === 401) return 'Sign in to change the table’s branches and tags.';
		if (res.status === 403) return 'You may not change this table’s branches and tags.';
		if (res.status === 409)
			return `A ${mode.kind === 'branch' ? 'branch' : 'tag'} of that name already exists.`;
		return res.detail;
	}

	async function submit(): Promise<void> {
		if (busy || !ready) return;
		busy = true;
		error = null;
		try {
			const res =
				mode.kind === 'branch'
					? await createTableBranch({
							table,
							name: name.trim(),
							fromVersion: version === '' ? null : Number(version),
						})
					: mode.kind === 'move'
						? await moveTableTag({ table, tag: mode.tag, version: Number(version) })
						: await createTableTag({
								table,
								tag: name.trim(),
								version: fixedVersion ?? Number(version),
							});
			if (res.ok) {
				open = false;
				onchange();
			} else error = refusal(res);
		} finally {
			busy = false;
		}
	}
</script>

<Dialog.Root bind:open={() => open, reset}>
	<Dialog.Content data-testid="ref-dialog">
		<Dialog.Title>{title}</Dialog.Title>
		<Dialog.Description>
			{#if mode.kind === 'branch'}
				A branch starts at a version of main and takes its own commits from there.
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
						<Input {...control} class="font-mono" autocomplete="off" bind:value={name} />
					{/snippet}
				</Field.Root>
			{/if}
			{#if fixedVersion === undefined}
				<div class="flex flex-col gap-1.5">
					<span class="text-foreground text-xs" aria-hidden="true"
						>{mode.kind === 'branch' ? 'From version' : 'Version'}</span
					>
					<Select
						bind:value={version}
						ariaLabel={mode.kind === 'branch' ? 'From version' : 'Version'}
						placeholder={mode.kind === 'branch' ? 'The latest' : 'Pick a version'}
						options={versionOptions}
					/>
				</div>
			{/if}
			{#if error}
				<Alert.Root live="assertive" variant="destructive" size="sm"
					><Alert.Title>{error}</Alert.Title></Alert.Root
				>
			{/if}
			<div class="flex justify-end gap-2">
				<Button type="button" variant="ghost" onclick={() => (open = false)}>Cancel</Button>
				<Button type="submit" disabled={busy || !ready}>
					{mode.kind === 'branch'
						? 'Create branch'
						: mode.kind === 'move'
							? 'Move tag'
							: 'Create tag'}
				</Button>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>
