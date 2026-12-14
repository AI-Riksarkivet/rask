<script lang="ts">
	// The maintenance plane: the #50 policy (owner-gated set/delete), and the #75 on-demand GC
	// (preview → two-click destructive reclaim) in `./GarbageCollection.svelte`. The catalog compacts nothing — compaction and index
	// rebuilds are bring-your-own compute, which the policy's compaction fields steer through the
	// maintenance sweep's due list.
	//
	// Split out of TableDetail.svelte (#98). Mounted under the parent's `{#key table}`, so the
	// instance never survives a navigation — an open editor or an armed GC confirm dies with it.
	import { Trash2 } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Badge } from '@riksarkivet/ui/badge';
	import { Button } from '@riksarkivet/ui/button';
	import * as Field from '@riksarkivet/ui/field';
	import { Checkbox } from '@riksarkivet/ui/checkbox';
	import { Input } from '@riksarkivet/ui/input';
	import type { Policy } from '#lib/policies.ts';
	import { policyRequestFrom } from '../namespace';
	import { deleteTablePolicy, setTablePolicy } from '../remote/catalog.api';
	import GarbageCollection from './GarbageCollection.svelte';

	let {
		table,
		policy,
		policyUnavailable,
		onchanged,
	}: {
		table: string;
		policy: Policy | null;
		policyUnavailable: boolean;
		onchanged: () => Promise<void>;
	} = $props();

	/** A number field in the policy form. */
	const NUMBER = 'font-mono';

	let busy = $state(false);
	let policyError = $state<string | null>(null);
	let editingPolicy = $state(false);
	// number | null, matching what bind:value on a type="number" input actually delivers (Svelte 5
	// coerces to a number, or null for an empty field) — typing them as string crashed savePolicy's
	// guards the moment the user touched a field (audit 2026-07-16).
	let draft = $state<{
		retention_days: number | null;
		retain_versions: number | null;
		interval: number | null;
		target: number | null; // #76 target_rows_per_fragment
		enabled: boolean;
	}>({ retention_days: null, retain_versions: null, interval: null, target: null, enabled: true });

	function startPolicyEdit(): void {
		draft = {
			retention_days: policy?.retention_days ?? null,
			retain_versions: policy?.retain_versions ?? null,
			interval: policy?.compact_interval_hours ?? null,
			target: policy?.target_rows_per_fragment ?? null,
			enabled: policy?.compact_enabled ?? true,
		};
		policyError = null;
		editingPolicy = true;
	}

	function policyFail(status: number, detailText: string): void {
		if (status === 401) policyError = 'Sign in to edit the maintenance policy.';
		else if (status === 403)
			policyError = 'You may not change this table’s maintenance policy: that is its modifier’s.';
		else policyError = detailText;
	}

	async function savePolicy(): Promise<void> {
		if (busy) return;
		busy = true;
		policyError = null;
		try {
			const body = policyRequestFrom(draft);
			const res = await setTablePolicy({ table, policy: body });
			if (res.ok) {
				editingPolicy = false;
				await onchanged();
			} else {
				policyFail(res.status, res.detail);
			}
		} finally {
			busy = false;
		}
	}

	async function removePolicy(): Promise<void> {
		if (busy) return;
		busy = true;
		policyError = null;
		try {
			const res = await deleteTablePolicy({ table });
			if (res.ok) await onchanged();
			else policyFail(res.status, res.detail);
		} finally {
			busy = false;
		}
	}
</script>

<section class="flex flex-col gap-4">
	{#if editingPolicy}
		<form
			class="flex flex-col gap-4"
			onsubmit={(event) => {
				event.preventDefault();
				void savePolicy();
			}}
		>
			<Field.Group>
				<Field.Root label="Keep old versions for (days)" description="Empty: the estate’s default.">
					{#snippet children(control)}
						<Input
							{...control}
							class={NUMBER}
							type="number"
							min="1"
							bind:value={draft.retention_days}
						/>
					{/snippet}
				</Field.Root>
				<Field.Root label="Keep at least this many versions" description="Empty: no lower bound.">
					{#snippet children(control)}
						<Input
							{...control}
							class={NUMBER}
							type="number"
							min="1"
							bind:value={draft.retain_versions}
						/>
					{/snippet}
				</Field.Root>
				<Field.Root label="Compact at most every (hours)" description="Empty: on every sweep.">
					{#snippet children(control)}
						<Input {...control} class={NUMBER} type="number" min="1" bind:value={draft.interval} />
					{/snippet}
				</Field.Root>
				<Field.Root label="Rows per fragment" description="Empty: Lance’s default.">
					{#snippet children(control)}
						<Input {...control} class={NUMBER} type="number" min="1024" bind:value={draft.target} />
					{/snippet}
				</Field.Root>
			</Field.Group>
			<label class="flex items-center gap-2 text-[0.8125rem]"
				><Checkbox bind:checked={draft.enabled} /> Maintenance on</label
			>
			<div class="flex gap-2">
				<Button size="sm" type="submit" disabled={busy}>Save policy</Button>
				<Button variant="ghost" size="sm" type="button" onclick={() => (editingPolicy = false)}
					>Cancel</Button
				>
			</div>
		</form>
	{:else if policyUnavailable}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				The policy could not be read right now, so it is not offered for editing: a save from an old
				read could overwrite it.
			</Alert.Title>
		</Alert.Root>
	{:else if policy}
		<div class="flex flex-wrap items-center gap-2">
			{#if policy.retention_days}<Badge variant="secondary">Keep {policy.retention_days} days</Badge
				>{/if}
			{#if policy.retain_versions}<Badge variant="secondary"
					>Keep the newest {policy.retain_versions}</Badge
				>{/if}
			{#if policy.compact_interval_hours}<Badge variant="secondary"
					>Every {policy.compact_interval_hours} hours</Badge
				>{/if}
			{#if policy.target_rows_per_fragment}<Badge variant="secondary"
					>{policy.target_rows_per_fragment} rows per fragment</Badge
				>{/if}
			{#if !policy.compact_enabled}<Badge variant="warning">Maintenance off</Badge>{/if}
			<Button variant="outline" size="sm" onclick={startPolicyEdit}>Edit</Button>
			<Button variant="destructive" size="sm" disabled={busy} onclick={removePolicy}>
				<Trash2 aria-hidden="true" /> Remove
			</Button>
		</div>
		<p class="text-muted-foreground text-[0.8125rem]">
			The maintenance sweep follows it; a version a tag names is never cleaned up.
		</p>
	{:else}
		<p class="text-muted-foreground flex flex-wrap items-center gap-2 text-[0.8125rem]">
			No policy of its own: the sweep applies its namespace’s policy, or else the estate’s defaults.
			<Button variant="outline" size="sm" onclick={startPolicyEdit}>Set a policy</Button>
		</p>
	{/if}
	{#if policyError}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{policyError}</Alert.Title></Alert.Root
		>
	{/if}

	<!-- #75 on-demand GC: dry-run reclaimable versions, then reclaim (destructive). -->
	<GarbageCollection {table} {onchanged} />
</section>
