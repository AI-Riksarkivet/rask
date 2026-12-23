<script lang="ts">
	// A table's maintenance policy, with the controls to set, edit and remove it, and the removal of old versions.
	// `compact_enabled` and the rows per fragment only decide when the due list names the table: rask compacts nothing
	// itself. `compact_interval_hours` is the least time between two passes.
	import { Trash2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Button } from '@ui-kit/core/button';
	import * as Field from '@ui-kit/core/field';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { Input } from '@ui-kit/core/input';
	import {
		governedBy,
		policyDraftOf,
		policyRequestFrom,
		type EffectivePolicy,
		type Policy,
		type PolicyDraft,
	} from '#lib/policies.ts';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { deleteTablePolicy, setTablePolicy } from '../remote/catalog.api';
	import GarbageCollection from './GarbageCollection.svelte';

	let {
		table,
		policy,
		effectivePolicy,
		policyUnavailable,
		onchanged,
	}: {
		table: string;
		/** The table's own policy. */
		policy: Policy | null;
		effectivePolicy: EffectivePolicy | null;
		policyUnavailable: boolean;
		onchanged: () => Promise<void>;
	} = $props();

	const NUMBER = 'font-mono';

	let busy = $state(false);
	let policyError = $state<string | null>(null);
	let editingPolicy = $state(false);
	let opened = $state.raw<PolicyDraft>(policyDraftOf(null));
	let draft = $state<PolicyDraft>(policyDraftOf(null));

	function startPolicyEdit(): void {
		opened = policyDraftOf(policy);
		draft = policyDraftOf(policy);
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
			const body = policyRequestFrom(draft, opened);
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

	/** The policy whose removal is asked about. */
	let removing = $state.raw<Policy | null>(null);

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
				<Field.Root
					label="Keep old versions for (days)"
					description="Unless set: the estate’s default, or no age limit where only a number of versions is set."
				>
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
				<Field.Root
					label="Keep at least this many versions"
					description="Unless set: only the days count. Set without days: only this many of the newest are kept, however recent the others are."
				>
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
				<Field.Root label="Maintain at most every (hours)" description="Unless set: on every pass.">
					{#snippet children(control)}
						<Input {...control} class={NUMBER} type="number" min="1" bind:value={draft.interval} />
					{/snippet}
				</Field.Root>
				<Field.Root label="Rows per fragment" description="Unless set: Lance’s default.">
					{#snippet children(control)}
						<Input {...control} class={NUMBER} type="number" min="1024" bind:value={draft.target} />
					{/snippet}
				</Field.Root>
			</Field.Group>
			<label class="flex items-center gap-2 text-[0.8125rem]"
				><Checkbox bind:checked={draft.enabled} /> Maintenance on</label
			>
			<p class="text-muted-foreground text-[0.8125rem]">
				Empty a field to take its value out of the policy.
			</p>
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
			<Button variant="destructive" size="sm" disabled={busy} onclick={() => (removing = policy)}>
				<Trash2 aria-hidden="true" /> Remove
			</Button>
		</div>
		<p class="text-muted-foreground text-[0.8125rem]">
			The maintenance sweep follows it; a version a tag names is never cleaned up.
		</p>
	{:else}
		<p class="text-muted-foreground flex flex-wrap items-center gap-2 text-[0.8125rem]">
			No policy of its own. {effectivePolicy ? governedBy(effectivePolicy) : ''}
			<Button variant="outline" size="sm" onclick={startPolicyEdit}>Set a policy</Button>
		</p>
	{/if}
	{#if policyError}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{policyError}</Alert.Title></Alert.Root
		>
	{/if}

	<GarbageCollection {table} {onchanged} />
</section>

<ConfirmWrite
	bind:about={removing}
	title={() => 'Remove this table’s maintenance policy?'}
	actionLabel={() => 'Remove'}
	{busy}
	onconfirm={removePolicy}
>
	The nearest namespace that has a policy then governs the table, else the project’s, else the
	estate’s defaults. They can delete old versions that this policy keeps.
</ConfirmWrite>
