<script lang="ts">
	// A table's branches and tags, with the controls to create, move and delete them, and the deleted branches that can
	// still be restored.
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import * as Empty from '@ui-kit/core/empty';
	import { formatBytes, formatZoned } from '@ui-kit/core/utils';
	import { GitBranchPlus, Tag, Trash2, Undo2, MoveRight } from '@lucide/svelte';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import type { CatalogResult, TableTag } from './catalog';
	import RefDialog, { type RefDialogMode } from './RefDialog.svelte';
	import {
		deleteTableBranch,
		deleteTableTag,
		fetchDeletedBranches,
		restoreTableBranch,
	} from './remote/catalog.api';

	let {
		table,
		tags,
		branches,
		versionOptions,
		onchange,
	}: {
		table: string;
		/** `null` where they could not be read, and so for `branches`. */
		tags: TableTag[] | null;
		branches: [string, { createAt?: number; manifestSize?: number | null }][] | null;
		versionOptions: { value: string; label: string }[];
		/** After a write; the caller must read the table again, for its branches and tags. */
		onchange: () => void;
	} = $props();

	// Deleting a branch or a tag, and restoring a branch, ask what dropping the table asks.
	const gates = gatesFor(
		() => ({ kind: 'table', id: table }),
		['can_create_branch', 'can_create_tag', 'can_update_tag', 'can_drop'],
	);

	let refBusy = $state(false);
	let refError = $state<string | null>(null);
	let deleting = $state<{ kind: 'tag' | 'branch'; name: string } | null>(null);
	let deleteOpen = $state(false);
	let deleteError = $state<string | null>(null);
	let dialogOpen = $state(false);
	let dialogMode = $state<RefDialogMode>({ kind: 'branch' });

	// A read that fails shows no list and says nothing.
	const deletedRead = $derived(fetchDeletedBranches(table));
	const deleted = $derived(deletedRead.current?.ok ? deletedRead.current.data : []);

	function openDialog(mode: RefDialogMode): void {
		dialogMode = mode;
		dialogOpen = true;
	}

	function askDelete(kind: 'tag' | 'branch', name: string): void {
		deleting = { kind, name };
		deleteError = null;
		deleteOpen = true;
	}

	function refusal(status: number, detail: string): string {
		if (status === 401) return 'Sign in to change the table’s branches and tags.';
		if (status === 403) return 'You may not change this table’s branches and tags.';
		return detail;
	}

	async function runDelete(): Promise<void> {
		const target = deleting;
		if (refBusy || target === null) return;
		refBusy = true;
		deleteError = null;
		const kept = deletedRead;
		try {
			const res =
				target.kind === 'branch'
					? await deleteTableBranch({ table, name: target.name })
					: await deleteTableTag({ table, tag: target.name });
			if (res.ok) {
				deleteOpen = false;
				deleting = null;
				onchange();
				void kept.refresh();
			} else deleteError = refusal(res.status, res.detail);
		} finally {
			refBusy = false;
		}
	}

	async function refDo(fn: () => Promise<CatalogResult<unknown>>): Promise<void> {
		if (refBusy) return;
		refBusy = true;
		refError = null;
		// The page may show another table by the time this write is answered.
		const kept = deletedRead;
		try {
			const res = await fn();
			if (res.ok) onchange();
			else refError = refusal(res.status, res.detail);
			// A restore refused with 404 or 409 means that the list shown is out of date.
			if (res.ok || res.status === 404 || res.status === 409) void kept.refresh();
		} finally {
			refBusy = false;
		}
	}
</script>

<div class="mt-6 flex flex-col gap-6">
	<section aria-labelledby="branches-heading" class="flex flex-col gap-2">
		<div class="flex items-center justify-between gap-2">
			<h3
				id="branches-heading"
				class="text-muted-foreground text-[0.6875rem] tracking-[0.07em] uppercase"
			>
				Branches
			</h3>
			{#if gates.may('can_create_branch')}
				<Button variant="outline" size="sm" onclick={() => openDialog({ kind: 'branch' })}>
					<GitBranchPlus aria-hidden="true" /> Create branch
				</Button>
			{/if}
		</div>
		<ul class="flex flex-wrap items-center gap-2" aria-label="Branches">
			<li><Badge variant="secondary" class="font-mono normal-case">main</Badge></li>
			{#each branches ?? [] as [name, b] (name)}
				<li class="bg-muted inline-flex items-center gap-1.5 py-0.5 pr-0.5 pl-2 text-[0.8125rem]">
					<span class="font-mono">{name}</span>
					<span class="text-muted-foreground">{formatBytes(b.manifestSize)}</span>
					{#if gates.may('can_drop')}
						<Button
							variant="ghost"
							size="icon-xs"
							aria-label="Delete branch {name}"
							disabled={refBusy}
							onclick={() => askDelete('branch', name)}><Trash2 aria-hidden="true" /></Button
						>
					{/if}
				</li>
			{/each}
		</ul>
		{#if !branches}
			<p class="text-muted-foreground text-sm">Any other branch could not be read right now.</p>
		{/if}
		{#if deleted.length > 0}
			<ul class="flex flex-col gap-1 text-[0.8125rem]" aria-label="Deleted branches">
				{#each deleted as kept (kept.name)}
					<li class="flex items-center gap-2">
						<span class="font-mono">{kept.name}</span>
						<span class="text-muted-foreground"
							>deleted, kept until {formatZoned(kept.expires_at)}</span
						>
						{#if gates.may('can_drop')}
							<Button
								variant="ghost"
								size="xs"
								aria-label="Restore branch {kept.name}"
								disabled={refBusy}
								onclick={() => refDo(() => restoreTableBranch({ table, name: kept.name }))}
								><Undo2 aria-hidden="true" /> Restore</Button
							>
						{/if}
					</li>
				{/each}
			</ul>
		{/if}
	</section>

	<section aria-labelledby="tags-heading" class="flex flex-col gap-2">
		<div class="flex items-center justify-between gap-2">
			<h3
				id="tags-heading"
				class="text-muted-foreground text-[0.6875rem] tracking-[0.07em] uppercase"
			>
				Tags
			</h3>
			{#if gates.may('can_create_tag')}
				<Button
					variant="outline"
					size="sm"
					disabled={versionOptions.length === 0}
					onclick={() => openDialog({ kind: 'tag' })}><Tag aria-hidden="true" /> Create tag</Button
				>
			{/if}
		</div>
		{#if !tags}
			<p class="text-muted-foreground text-sm">The tags could not be read right now.</p>
		{:else if tags.length === 0}
			<Empty.Root size="sm" align="start">
				<Empty.Description
					>No tags: a tag names one version of the table, so it can be read by that name.</Empty.Description
				>
			</Empty.Root>
		{:else}
			<ul class="flex flex-wrap items-center gap-2" aria-label="Tags">
				{#each tags as [name, t] (name)}
					<li class="bg-muted inline-flex items-center gap-1.5 py-0.5 pr-0.5 pl-2 text-[0.8125rem]">
						<span class="font-mono">{name}</span>
						<span class="text-muted-foreground"
							>names v{t.version}{#if t.branch}&nbsp;on {t.branch}{/if}</span
						>
						{#if gates.may('can_update_tag')}
							<Button
								variant="ghost"
								size="icon-xs"
								aria-label="Move tag {name}"
								disabled={refBusy || versionOptions.length === 0}
								onclick={() => openDialog({ kind: 'move', tag: name })}
								><MoveRight aria-hidden="true" /></Button
							>
						{/if}
						{#if gates.may('can_drop')}
							<Button
								variant="ghost"
								size="icon-xs"
								aria-label="Delete tag {name}"
								disabled={refBusy}
								onclick={() => askDelete('tag', name)}><Trash2 aria-hidden="true" /></Button
							>
						{/if}
					</li>
				{/each}
			</ul>
		{/if}
	</section>

	<WriteGateNote gates={gates.all} />
	{#if refError}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{refError}</Alert.Title></Alert.Root
		>
	{/if}
</div>

<RefDialog bind:open={dialogOpen} mode={dialogMode} {table} {versionOptions} {onchange} />

<ConfirmByName
	bind:open={deleteOpen}
	title={deleting?.kind === 'branch'
		? `Delete branch ${deleting.name}`
		: `Delete tag ${deleting?.name ?? ''}`}
	name={deleting?.name ?? ''}
	actionLabel={deleting?.kind === 'branch' ? 'Delete branch' : 'Delete tag'}
	busy={refBusy}
	error={deleteError}
	onconfirm={runDelete}
>
	{#if deleting?.kind === 'branch'}
		The branch and its commits leave the table. Where the table’s warehouse keeps deleted branches,
		it can be restored from the list under the branches until its time runs out.
	{:else}
		The tag stops naming its version. The version itself stays, unless nothing else keeps it from a
		cleanup.
	{/if}
</ConfirmByName>
