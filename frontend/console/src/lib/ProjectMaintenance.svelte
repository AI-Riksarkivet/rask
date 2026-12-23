<script lang="ts">
	// A project's own maintenance policy, to set, edit or remove, and the table and namespace policies inside
	// the project that override it. The caller keys this section by project, or a draft opened on one project
	// would be saved on another.
	//
	// A failed read never shows as "no policy": saving then would overwrite a stored policy nobody saw. The catalog
	// lists the policies only to whoever may set the project's, so the controls ask nothing more.
	import { Trash2 } from '@lucide/svelte';
	import Link from '#lib/Link.svelte';
	import { Button } from '@ui-kit/core/button';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import * as Table from '@ui-kit/core/table';
	import { Badge } from '@ui-kit/core/badge';
	import { Chip } from '@ui-kit/core/chip';
	import { Spinner } from '@ui-kit/core/spinner';
	import { namespaceHref, tableHref } from '#lib/scope.ts';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';

	import PolicyFields from '#lib/data/PolicyFields.svelte';
	import {
		policyDraftOf,
		policyRequestFrom,
		type Policy,
		type PolicyDraft,
	} from '#lib/policies.ts';
	import {
		deleteProjectPolicy,
		fetchProjectPolicies,
		setProjectPolicy,
	} from '#lib/remote/policies.api.ts';

	let {
		project,
		read,
		declared,
	}: {
		project: string;
		read: ReturnType<typeof fetchProjectPolicies>;
		/** Git declares the project, so its admins may not set its policy. */
		declared: boolean;
	} = $props();

	const answer = $derived(read.current);
	const policies = $derived(answer?.ok ? answer.data : null);
	const part = $derived.by((): 'loading' | 'ok' | 'denied' | 'unavailable' => {
		if (read.error !== undefined) return 'unavailable';
		if (answer === undefined) return 'loading';
		if (answer.ok) return 'ok';
		if (answer.status === 401 || answer.status === 403) return 'denied';
		return 'unavailable';
	});
	const denied = $derived(
		answer?.ok === false && answer.status === 401
			? 'Sign in to view this project’s maintenance policies.'
			: 'Denied: maintenance policies need project-admin access.',
	);

	const ownPolicy = $derived(
		policies?.policies.find((p) => p.kind === 'project' && p.id === project) ?? null,
	);
	const scopedPolicies = $derived((policies?.policies ?? []).filter((p) => p.kind !== 'project'));

	/** What bounds a policy's old versions, in words; a dash where it names neither bound. */
	function retentionOf(p: Policy): string {
		const bounds = [
			p.retention_days ? `${p.retention_days}d` : null,
			p.retain_versions ? `keep last ${p.retain_versions}` : null,
		].filter((bound) => bound !== null);
		return bounds.length > 0 ? bounds.join(', ') : '—';
	}

	let editing = $state(false);
	let busy = $state(false);
	let writeError = $state<string | null>(null);
	let opened = $state.raw<PolicyDraft>(policyDraftOf(null));
	let draft = $state<PolicyDraft>(policyDraftOf(null));
	const shownError = $derived(
		writeError ??
			(read.error === undefined
				? null
				: `policy response drifted from the contract: ${String(read.error)}`),
	);

	function startEdit(): void {
		opened = policyDraftOf(ownPolicy);
		draft = policyDraftOf(ownPolicy);
		writeError = null;
		editing = true;
	}

	function fail(status: number, detailText: string): void {
		if (status === 401) writeError = 'Sign in to edit the maintenance policy.';
		else if (status === 403)
			writeError = 'Denied: a project policy needs project-admin access (can_administer).';
		else writeError = detailText;
	}

	/** Wait for the listing's re-read, which the write itself started. */
	async function settled(): Promise<void> {
		await fetchProjectPolicies(project);
	}

	async function save(): Promise<void> {
		if (busy) return;
		busy = true;
		writeError = null;
		try {
			const res = await setProjectPolicy({ project, policy: policyRequestFrom(draft, opened) });
			if (res.ok) {
				editing = false;
				await settled();
			} else fail(res.status, res.detail);
		} catch (err) {
			writeError = `policy response drifted from the contract: ${String(err)}`;
		} finally {
			busy = false;
		}
	}

	/** The policy whose removal is asked about. */
	let removing = $state.raw<Policy | null>(null);

	async function remove(): Promise<void> {
		if (busy) return;
		busy = true;
		writeError = null;
		try {
			const res = await deleteProjectPolicy(project);
			if (res.ok) await settled();
			else fail(res.status, res.detail);
		} catch (err) {
			writeError = `policy response drifted from the contract: ${String(err)}`;
		} finally {
			busy = false;
		}
	}
</script>

<section class="mb-6 flex flex-col gap-2">
	<h2 class="text-sm">Maintenance</h2>
	<p class="text-muted-foreground max-w-[78ch] text-[0.8125rem]">
		The project’s policy covers every table in all its warehouses, those added later included,
		unless the table or a namespace above it has a policy. <strong
			>One policy governs a table</strong
		>: its own, or else the nearest namespace’s, or else this one. That policy decides every
		setting: what it leaves empty is never filled in from a policy further up. A version that a tag
		names is never cleaned up, whatever any policy says.
	</p>

	{#if part === 'loading'}
		<Spinner label="Loading policies…" showLabel />
	{:else if part === 'denied'}
		<Alert.Root variant="info" size="sm" class="text-[0.8125rem]"
			><Alert.Title>{denied}</Alert.Title></Alert.Root
		>
	{:else if part === 'unavailable'}
		<Alert.Root variant="warning" size="sm" class="text-[0.8125rem]">
			<Alert.Title>
				Policies unavailable right now — not shown, to avoid an overwriting edit against a stale
				read.
			</Alert.Title>
		</Alert.Root>
	{:else if policies}
		{#if editing}
			<PolicyFields bind:draft {busy} onsave={save} oncancel={() => (editing = false)} />
		{:else if ownPolicy}
			<div class="flex flex-wrap items-center gap-1.5">
				{#if ownPolicy.retention_days}<Chip
						class="font-mono"
						label="retention {ownPolicy.retention_days}d"
					/>{/if}
				{#if ownPolicy.retain_versions}<Chip
						class="font-mono"
						label="keep last {ownPolicy.retain_versions}"
					/>{/if}
				{#if ownPolicy.compact_interval_hours}<Chip
						class="font-mono"
						label="every {ownPolicy.compact_interval_hours}h"
					/>{/if}
				{#if ownPolicy.target_rows_per_fragment}<Chip
						class="font-mono"
						label="target {ownPolicy.target_rows_per_fragment} rows/frag"
					/>{/if}
				{#if !ownPolicy.compact_enabled}<Badge variant="warning">maintenance off</Badge>{/if}
				{#if !declared}
					<Button variant="ghost" size="sm" onclick={startEdit}>Edit</Button>
					<Button
						variant="destructive"
						size="sm"
						disabled={busy}
						onclick={() => (removing = ownPolicy)}
					>
						<Trash2 size={12} /> Remove
					</Button>
				{/if}
			</div>
		{:else}
			<Empty.Root size="sm" align="start" layout="horizontal" class="py-1">
				<Empty.Title>
					No project policy: the estate’s defaults apply to every table that has no policy of its
					own and none on a namespace above it.
				</Empty.Title>
				{#if !declared}
					<Empty.Content>
						<Button variant="ghost" size="sm" onclick={startEdit}>Set policy</Button>
					</Empty.Content>
				{/if}
			</Empty.Root>
		{/if}
		{#if declared}
			<p class="text-muted-foreground text-[0.8125rem]">
				Git declares this project, so the catalog takes a change of its policy only from the
				identity that applies it.
			</p>
		{/if}
		{#if shownError}
			<Alert.Root live="assertive" variant="destructive" size="sm" class="text-[0.8125rem]"
				><Alert.Title>{shownError}</Alert.Title></Alert.Root
			>
		{/if}

		<h3 class="text-muted-foreground mt-3 text-xs">Table and namespace policies in this project</h3>
		{#if scopedPolicies.length === 0}
			<Empty.Root size="sm" align="start" class="py-1">
				<Empty.Title>
					No table or namespace policy in this project{policies.warehouses.length === 0
						? ' (it has no warehouses yet)'
						: ''}.
				</Empty.Title>
			</Empty.Root>
		{:else}
			<Table.Root>
				<Table.Header>
					<Table.Row>
						<Table.Head>Kind</Table.Head>
						<Table.Head>Object</Table.Head>
						<Table.Head>Retention</Table.Head>
						<Table.Head>State</Table.Head>
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each scopedPolicies as p (`${p.kind}:${p.id}`)}
						<Table.Row>
							<Table.Cell class="font-mono">{p.kind}</Table.Cell>
							<Table.Cell>
								<Link
									class="text-foreground font-mono hover:underline"
									href={p.kind === 'table'
										? tableHref(project, p.id)
										: namespaceHref(project, p.id)}>{p.id}</Link
								>
							</Table.Cell>
							<Table.Cell class="font-mono">{retentionOf(p)}</Table.Cell>
							<Table.Cell>
								<Badge variant={p.compact_enabled ? 'success' : 'warning'}
									>{p.compact_enabled ? 'on' : 'off'}</Badge
								>
							</Table.Cell>
						</Table.Row>
					{/each}
				</Table.Body>
			</Table.Root>
		{/if}
	{/if}
</section>

<ConfirmWrite
	bind:about={removing}
	title={() => `Remove the maintenance policy of project ${project}?`}
	actionLabel={() => 'Remove'}
	{busy}
	onconfirm={remove}
>
	The estate’s defaults then govern every table that has no policy of its own and none on a
	namespace above it. They can delete old versions that this policy keeps.
</ConfirmWrite>
