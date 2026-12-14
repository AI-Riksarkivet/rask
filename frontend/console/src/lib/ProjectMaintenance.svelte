<script lang="ts">
	import Link from '#lib/Link.svelte';
	// #65 a project's maintenance plane: the project's own policy (the sweep's fallback for every
	// dataset no lower record claims) with set/edit/remove, and a read-only view of every record that
	// SHADOWS it. ONE read answers all three levels: the project's own record plus every table and
	// namespace record inside it. The page holds that read and keys this section by the project, so a
	// draft opened on A never survives into B, where Save would write A's knobs onto B's tenant.
	//
	// `unavailable` is the load-bearing state: a failed read must never render as "no policy", because
	// that reads as an invitation to Save, which would overwrite a live record from a draft built on
	// nothing.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@riksarkivet/ui/button';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Empty from '@riksarkivet/ui/empty';
	import * as Table from '@riksarkivet/ui/table';
	import { Badge } from '@riksarkivet/ui/badge';
	import { Chip } from '@riksarkivet/ui/chip';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import { namespaceHref, tableHref } from '#lib/scope.ts';
	import PolicyFields from '#lib/data/PolicyFields.svelte';
	import { policyRequestFrom, type PolicyDraft } from '#lib/policies.ts';
	import {
		deleteProjectPolicy,
		fetchProjectPolicies,
		setProjectPolicy,
	} from '#lib/remote/policies.api.ts';

	let { project, read }: { project: string; read: ReturnType<typeof fetchProjectPolicies> } =
		$props();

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

	/** The project's OWN record, if it has one — the one this page can edit. */
	const ownPolicy = $derived(
		policies?.policies.find((p) => p.kind === 'project' && p.id === project) ?? null,
	);
	/** Everything below it, which SHADOWS it dataset-by-dataset. Read-only here: each belongs to the
	 *  lakehouse rung that owns it, and every row links there. */
	const scopedPolicies = $derived((policies?.policies ?? []).filter((p) => p.kind !== 'project'));

	let editing = $state(false);
	let busy = $state(false);
	let writeError = $state<string | null>(null);
	let draft = $state<PolicyDraft>({
		retention_days: null,
		retain_versions: null,
		interval: null,
		target: null,
		enabled: true,
	});
	/** A read that threw is a contract drift: said, never rendered from. */
	const shownError = $derived(
		writeError ??
			(read.error === undefined
				? null
				: `policy response drifted from the contract: ${String(read.error)}`),
	);

	function startEdit(): void {
		// Seeded from the STORED record, so an untouched field round-trips its own value rather than
		// the model's default (`_record` merges on `exclude_unset`, but a form that echoed defaults back
		// would be SETTING them).
		draft = {
			retention_days: ownPolicy?.retention_days ?? null,
			retain_versions: ownPolicy?.retain_versions ?? null,
			interval: ownPolicy?.compact_interval_hours ?? null,
			target: ownPolicy?.target_rows_per_fragment ?? null,
			enabled: ownPolicy?.compact_enabled ?? true,
		};
		writeError = null;
		editing = true;
	}

	function fail(status: number, detailText: string): void {
		if (status === 401) writeError = 'Sign in to edit the maintenance policy.';
		else if (status === 403)
			writeError = 'Denied: a project policy needs project-admin access (can_administer).';
		else writeError = detailText;
	}

	/** The write refreshes the listing in its own flight; the section waits for that answer. */
	async function settled(): Promise<void> {
		await fetchProjectPolicies(project);
	}

	async function save(): Promise<void> {
		if (busy) return;
		busy = true;
		writeError = null;
		try {
			const res = await setProjectPolicy({ project, policy: policyRequestFrom(draft) });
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
		A project policy is the sweep's fallback for this tenant's data. Resolution is
		<strong>winner-takes-all</strong>: a table record shadows a namespace record shadows this one,
		and the winning record supplies <em>every</em> field — a value it leaves unset falls to the
		sweep's global default, not to the record it shadowed. Tag-pinned versions (e.g.
		<code class="font-mono">blessed</code>) are never cleaned up, whatever any policy says.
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
			<PolicyFields bind:draft {busy} onsave={save} oncancel={() => (editing = false)}>
				<p class="text-muted-foreground text-[0.8125rem]">
					An empty field means <em>inherit</em> — it is left out of the request, not sent as a cleared
					value, so the settings this form has no control for (the compaction scan batch, auto-cleanup
					ownership) keep whatever the record already carries.
				</p>
			</PolicyFields>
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
				<Button variant="ghost" size="sm" onclick={startEdit}>Edit</Button>
				<Button variant="destructive" size="sm" disabled={busy} onclick={remove}>
					<Trash2 size={12} /> Remove
				</Button>
			</div>
			{#if ownPolicy.buckets && ownPolicy.buckets.length > 0}
				<p class="text-muted-foreground text-[0.8125rem]">
					Covers <span class="font-mono">{ownPolicy.buckets.join(
						', ',
					)}</span> — the warehouse buckets
					resolved when the policy was set. A warehouse provisioned since is not covered until the policy
					is set again.
				</p>
			{/if}
		{:else}
			<Empty.Root size="sm" align="start" layout="horizontal" class="py-1">
				<Empty.Title>
					No project policy — the sweep applies its global defaults to anything no table or
					namespace record claims.
				</Empty.Title>
				<Empty.Content>
					<Button variant="ghost" size="sm" onclick={startEdit}>Set policy</Button>
				</Empty.Content>
			</Empty.Root>
		{/if}
		{#if shownError}
			<Alert.Root live="assertive" variant="destructive" size="sm" class="text-[0.8125rem]"
				><Alert.Title>{shownError}</Alert.Title></Alert.Root
			>
		{/if}

		<h3 class="text-muted-foreground mt-3 text-xs">Records inside this project</h3>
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
								<!-- One level down: the namespace's or table's own catalog page. -->
								<Link
									class="text-foreground font-mono hover:underline"
									href={p.kind === 'table'
										? tableHref(project, p.id)
										: namespaceHref(project, p.id)}>{p.id}</Link
								>
							</Table.Cell>
							<Table.Cell class="font-mono"
								>{p.retention_days ? `${p.retention_days}d` : '—'}</Table.Cell
							>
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
