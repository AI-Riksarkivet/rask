<script lang="ts">
	// A table's branches and tags, with the controls to create, move and delete them, and the deleted branches that can
	// still be restored.
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import { toast } from '@ui-kit/core/toast';
	import { formatBytes } from '@ui-kit/core/utils';
	import { GitBranchPlus, Tag, Trash2, Undo2, MoveRight } from '@lucide/svelte';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import type { ApiFailure } from '#lib/api/client.ts';
	import ConfirmByName from '#lib/ConfirmByName.svelte';
	import { shortMoment } from '#lib/moment.ts';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import Deadline from './Deadline.svelte';
	import KeptFor from './KeptFor.svelte';
	import type { TableTag } from './catalog';
	import RefDialog, { type RefDialogMode } from './RefDialog.svelte';
	import {
		deleteTableBranch,
		deleteTableTag,
		fetchDeletedBranches,
		restoreTableBranch,
	} from './remote/catalog.api';
	import NothingHere from '#lib/NothingHere.svelte';

	let {
		table,
		tags,
		branches,
		versionOptions,
	}: {
		table: string;
		/** `null` where they could not be read, and so for `branches`. */
		tags: TableTag[] | null;
		branches: [string, { createAt?: number; manifestSize?: number | null }][] | null;
		versionOptions: { value: string; label: string }[];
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

	const deletedRead = $derived(fetchDeletedBranches(table));
	const deletedAnswer = $derived(deletedRead.current);
	const deleted = $derived(deletedAnswer?.ok ? deletedAnswer.data.branches : []);
	const keptDays = $derived(deletedAnswer?.ok ? deletedAnswer.data.grace_days : undefined);

	function openDialog(mode: RefDialogMode): void {
		dialogMode = mode;
		dialogOpen = true;
	}

	function askDelete(kind: 'tag' | 'branch', name: string): void {
		deleting = { kind, name };
		deleteError = null;
		deleteOpen = true;
	}

	const refusal = (failure: ApiFailure, maybe: string): string =>
		writeFailed(failure, {
			act: 'delete or restore this table’s branches and tags',
			maybe,
			rule: MODIFIERS_ONLY,
		});

	async function runDelete(): Promise<void> {
		const target = deleting;
		if (refBusy || target === null) return;
		refBusy = true;
		deleteError = null;
		// The page may show another table by the time this write is answered.
		const owner = table;
		try {
			const res =
				target.kind === 'branch'
					? await deleteTableBranch({ table: owner, name: target.name })
					: await deleteTableTag({ table: owner, tag: target.name });
			if (res.ok) {
				deleteOpen = false;
				deleting = null;
				if (target.kind === 'branch') await sayDeleted(owner, target.name);
				else toast.success(`Deleted the tag ${target.name}`);
			} else deleteError = refusal(res, `the ${target.kind} may have been deleted`);
		} finally {
			refBusy = false;
		}
	}

	/** Says that a branch of `owner` was deleted, and until when it can be restored as the catalog lists it, with an
	 *  Undo that may be pressed on another page. */
	async function sayDeleted(owner: string, name: string): Promise<void> {
		// The delete has the list read again.
		const kept = await fetchDeletedBranches(owner).catch(() => undefined);
		const entry = kept?.ok ? kept.data.branches.find((branch) => branch.name === name) : undefined;
		const said = `Deleted the branch ${name}`;
		if (entry === undefined) {
			toast.success(said);
			return;
		}
		toast.success(said, {
			description: `It can be restored until ${shortMoment(entry.expires_at)}.`,
			duration: 15_000,
			action: {
				label: 'Undo',
				onClick: () => {
					void restored(owner, name).then((problem) => {
						if (problem !== null) toast.error(problem);
					});
				},
			},
		});
	}

	/** Restores a deleted branch of `owner`. Answers why it was not restored, or `null`. */
	async function restored(owner: string, name: string): Promise<string | null> {
		const res = await restoreTableBranch({ table: owner, name });
		if (!res.ok) return refusal(res, 'the branch may have been restored');
		toast.success(`Restored the branch ${name}`);
		return null;
	}

	async function restoreBranch(name: string): Promise<void> {
		if (refBusy) return;
		refBusy = true;
		refError = null;
		refError = await restored(table, name).finally(() => (refBusy = false));
	}
</script>

<div class="flex flex-col gap-6">
	<section aria-labelledby="branches-heading" class="flex flex-col gap-2">
		<div class="flex items-center justify-between gap-2">
			<h3 id="branches-heading" class="text-sm">Branches</h3>
			{#if gates.may('can_create_branch')}
				<Button variant="secondary" size="sm" onclick={() => openDialog({ kind: 'branch' })}>
					<GitBranchPlus aria-hidden="true" /> Create branch
				</Button>
			{/if}
		</div>
		<ul class="flex flex-wrap items-center gap-2" aria-label="Branches">
			<li><Badge variant="secondary">main</Badge></li>
			{#each branches ?? [] as [name, b] (name)}
				<li class="bg-muted inline-flex items-center gap-1.5 rounded-md py-0.5 pr-0.5 pl-2 text-sm">
					<span>{name}</span>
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
		{#if deletedAnswer?.ok === false}
			<ReadFailed
				what="The deleted branches"
				failure={deletedAnswer}
				onretry={() => void deletedRead.refresh()}
			/>
		{:else if deleted.length > 0}
			<ul class="flex flex-col gap-1 text-sm" aria-label="Deleted branches">
				{#each deleted as kept (kept.name)}
					<li class="flex items-center gap-2">
						<span>{kept.name}</span>
						<span class="text-muted-foreground"
							>deleted, and can be restored until <Deadline at={kept.expires_at} /></span
						>
						{#if gates.may('can_drop')}
							<Button
								variant="ghost"
								size="xs"
								aria-label="Restore branch {kept.name}"
								disabled={refBusy}
								onclick={() => restoreBranch(kept.name)}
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
			<h3 id="tags-heading" class="text-sm">Tags</h3>
			{#if gates.may('can_create_tag')}
				<Button
					variant="secondary"
					size="sm"
					disabled={versionOptions.length === 0}
					onclick={() => openDialog({ kind: 'tag' })}><Tag aria-hidden="true" /> Create tag</Button
				>
			{/if}
		</div>
		{#if !tags}
			<p class="text-muted-foreground text-sm">The tags could not be read right now.</p>
		{:else if tags.length === 0}
			<NothingHere
				>No tags: a tag names one version of the table, so it can be read by that name.</NothingHere
			>
		{:else}
			<ul class="flex flex-wrap items-center gap-2" aria-label="Tags">
				{#each tags as [name, t] (name)}
					<li
						class="bg-muted inline-flex items-center gap-1.5 rounded-md py-0.5 pr-0.5 pl-2 text-sm"
					>
						<span>{name}</span>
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

<RefDialog bind:open={dialogOpen} mode={dialogMode} {table} {versionOptions} />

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
		The branch goes, with every version written to it. <KeptFor
			days={keptDays}
			failed={deletedRead.error !== undefined || deletedAnswer?.ok === false}
		/>
		{#if keptDays}While an erasure of the table is open, it is deleted for good at once.{/if}
	{:else}
		The version it names stays, but a clean-up of old versions may remove it once no other tag names
		it.
	{/if}
</ConfirmByName>
