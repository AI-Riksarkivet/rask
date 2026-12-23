<script lang="ts">
	// For how long a table's old versions are kept, with the controls to set, edit and remove a policy of its own, and the
	// removal of old versions now. A policy also sets when the due list names the table for a compaction or an index update,
	// which rask never makes itself.
	import { Trash2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import {
		ALWAYS_KEPT,
		governedBy,
		keptInWords,
		policyDraftOf,
		policyRequestFrom,
		type EffectivePolicy,
		type Policy,
		type PolicyDraft,
	} from '#lib/policies.ts';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import type { ApiFailure } from '#lib/api/client.ts';
	import { deleteTablePolicy, setTablePolicy } from '../remote/catalog.api';
	import PolicyBadges from '../PolicyBadges.svelte';
	import PolicyFields from '../PolicyFields.svelte';
	import RemoveVersions from './RemoveVersions.svelte';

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
	let editing = $state(false);
	let opened = $state.raw<PolicyDraft>(policyDraftOf(null));
	let draft = $state<PolicyDraft>(policyDraftOf(null));

	formInPanel({
		typed: () => editing && JSON.stringify(draft) !== JSON.stringify(opened),
		busy: () => busy,
	});

	function startEdit(): void {
		opened = policyDraftOf(policy);
		draft = policyDraftOf(policy);
		policyError = null;
		editing = true;
	}

	const failed = (failure: ApiFailure): string =>
		writeFailed(failure, {
			act: 'change this table’s policy',
			maybe: 'the policy may have changed',
			rule: MODIFIERS_ONLY,
		});

	async function save(): Promise<void> {
		if (busy) return;
		busy = true;
		policyError = null;
		try {
			const res = await setTablePolicy({ table, policy: policyRequestFrom(draft, opened) });
			if (res.ok) {
				editing = false;
				await onchanged();
			} else policyError = failed(res);
		} finally {
			busy = false;
		}
	}

	/** The policy whose removal is asked about. */
	let removing = $state.raw<Policy | null>(null);

	async function remove(): Promise<void> {
		if (busy) return;
		busy = true;
		policyError = null;
		try {
			const res = await deleteTablePolicy({ table });
			if (res.ok) await onchanged();
			else policyError = failed(res);
		} finally {
			busy = false;
		}
	}
</script>

<div class="flex flex-col gap-7">
	<section class="flex flex-col gap-3" aria-labelledby="kept-for">
		<h3 id="kept-for" class="text-sm">For how long they are kept</h3>
		{#if editing}
			<PolicyFields bind:draft {busy} onsave={save} oncancel={() => (editing = false)} />
		{:else if policyUnavailable}
			<Alert.Root variant="warning" size="sm">
				<Alert.Title>
					The policy could not be read right now, so it is not offered for editing: a save from an
					old read could overwrite it.
				</Alert.Title>
			</Alert.Root>
		{:else}
			{#if effectivePolicy}
				<p class="text-sm" data-testid="kept-for">
					{keptInWords(effectivePolicy)}
					{ALWAYS_KEPT}
				</p>
				<p class="text-muted-foreground text-sm">{governedBy(effectivePolicy)}</p>
			{/if}
			<div class="flex flex-wrap items-center gap-2">
				{#if policy}
					<PolicyBadges {policy} />
					<Button variant="secondary" size="sm" onclick={startEdit}>Edit</Button>
					<Button
						variant="destructive"
						size="sm"
						disabled={busy}
						onclick={() => (removing = policy)}
					>
						<Trash2 aria-hidden="true" /> Remove
					</Button>
				{:else}
					<Button variant="secondary" size="sm" onclick={startEdit}
						>Set a policy for this table</Button
					>
				{/if}
			</div>
		{/if}
		{#if policyError}
			<Alert.Root live="assertive" variant="destructive" size="sm"
				><Alert.Title>{policyError}</Alert.Title></Alert.Root
			>
		{/if}
	</section>

	<RemoveVersions {table} {onchanged} />
</div>

<ConfirmWrite
	bind:about={removing}
	title={() => 'Remove this table’s maintenance policy?'}
	actionLabel={() => 'Remove'}
	{busy}
	onconfirm={remove}
>
	The nearest namespace that has a policy then governs the table, else the project’s, else the
	estate’s defaults. They can delete old versions that this policy keeps.
</ConfirmWrite>
