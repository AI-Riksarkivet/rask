<script lang="ts">
	// A table's maintenance policy, with the controls to set, edit and remove it, and the removal of old versions.
	// `compact_enabled` and the rows per fragment only decide when the due list names the table: rask compacts nothing
	// itself. `compact_interval_hours` is the least time between two passes.
	import { Trash2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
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
	import PolicyBadges from '../PolicyBadges.svelte';
	import PolicyFields from '../PolicyFields.svelte';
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
		<PolicyFields bind:draft {busy} onsave={savePolicy} oncancel={() => (editingPolicy = false)} />
	{:else if policyUnavailable}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				The policy could not be read right now, so it is not offered for editing: a save from an old
				read could overwrite it.
			</Alert.Title>
		</Alert.Root>
	{:else if policy}
		<div class="flex flex-wrap items-center gap-2">
			<PolicyBadges {policy} />
			<Button variant="secondary" size="sm" onclick={startPolicyEdit}>Edit</Button>
			<Button variant="destructive" size="sm" disabled={busy} onclick={() => (removing = policy)}>
				<Trash2 aria-hidden="true" /> Remove
			</Button>
		</div>
		<p class="text-muted-foreground text-sm">
			The maintenance sweep follows it; a version a tag names is never cleaned up.
		</p>
	{:else}
		<p class="text-muted-foreground flex flex-wrap items-center gap-2 text-sm">
			No policy of its own. {effectivePolicy ? governedBy(effectivePolicy) : ''}
			<Button variant="secondary" size="sm" onclick={startPolicyEdit}>Set a policy</Button>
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
