<script lang="ts">
	// A namespace's maintenance policy, with the controls to set, edit and remove it. Key it by the namespace, or an
	// editor left open would save one namespace's draft to the next.
	//
	// A policy that could not be read ("unavailable") is not shown as "none", which would invite someone to overwrite it.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import * as Alert from '@ui-kit/core/alert';
	import PolicyBadges from './PolicyBadges.svelte';
	import { Spinner } from '@ui-kit/core/spinner';
	import type { ApiFailure } from '#lib/api/client.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { formInPanel } from '#lib/settings/open-forms.ts';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import NothingHere from '#lib/NothingHere.svelte';
	import {
		ALWAYS_KEPT,
		policyDraftOf,
		policyRequestFrom,
		type Policy,
		type PolicyDraft,
	} from '#lib/policies.ts';
	import {
		deleteNamespacePolicy,
		fetchNamespacePolicy,
		setNamespacePolicy,
	} from './remote/namespace.api';
	import PolicyFields from './PolicyFields.svelte';

	let {
		ns,
		read,
		changeable,
	}: {
		ns: string;
		read: ReturnType<typeof fetchNamespacePolicy>;
		/** Whether the reader may change the policy. */
		changeable: boolean;
	} = $props();

	const answer = $derived(read.current);
	const policy = $derived(answer?.ok ? answer.data : null);
	const part = $derived.by((): 'loading' | 'none' | 'set' | 'denied' | 'unavailable' => {
		if (read.error !== undefined) return 'unavailable';
		if (answer === undefined) return 'loading';
		if (answer.ok) return answer.data === null ? 'none' : 'set';
		if (answer.status === 401 || answer.status === 403) return 'denied';
		return 'unavailable';
	});
	const denied = $derived(
		answer?.ok === false && answer.status === 401
			? 'Sign in to view the maintenance policy.'
			: 'You may not see this policy: that needs read access to the namespace.',
	);

	let editing = $state(false);
	let busy = $state(false);
	let writeError = $state<string | null>(null);
	let opened = $state.raw<PolicyDraft>(policyDraftOf(null));
	let draft = $state<PolicyDraft>(policyDraftOf(null));

	formInPanel({
		typed: () => editing && JSON.stringify(draft) !== JSON.stringify(opened),
		busy: () => busy,
	});

	function startEdit(): void {
		opened = policyDraftOf(policy);
		draft = policyDraftOf(policy);
		writeError = null;
		editing = true;
	}

	function fail(failure: ApiFailure): void {
		writeError = writeFailed(failure, {
			act: 'change this policy',
			maybe: 'the policy may have changed',
			rule: MODIFIERS_ONLY,
		});
	}

	/** Waits for the read that the write started, so that the new policy is shown. */
	async function settled(): Promise<void> {
		await fetchNamespacePolicy({ namespace: ns });
	}

	async function save(): Promise<void> {
		if (busy) return;
		busy = true;
		writeError = null;
		try {
			const res = await setNamespacePolicy({
				namespace: ns,
				policy: policyRequestFrom(draft, opened),
			});
			if (res.ok) {
				editing = false;
				await settled();
			} else fail(res);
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
			const res = await deleteNamespacePolicy({ namespace: ns });
			if (res.ok) await settled();
			else fail(res);
		} finally {
			busy = false;
		}
	}
</script>

<section class="mb-6 flex flex-col gap-1.5 text-sm">
	<div class="flex min-h-7 items-center gap-2">
		<h2 class="m-0 text-base">Maintenance policy</h2>
		{#if changeable && !editing && (part === 'none' || part === 'set')}
			<Button variant="secondary" size="sm" class="ml-auto" onclick={startEdit}
				>{part === 'none' ? 'Set policy' : 'Edit'}</Button
			>
			{#if policy}
				<Button variant="destructive" size="sm" disabled={busy} onclick={() => (removing = policy)}>
					<Trash2 size={12} /> Remove
				</Button>
			{/if}
		{/if}
	</div>
	{#if editing || policy}
		<p class="text-muted-foreground max-w-[78ch]">
			This policy governs every table in {catalogPath(ns)} that has none of its own and none on a namespace
			nearer to it. {ALWAYS_KEPT}
		</p>
	{/if}
	{#if editing}
		<PolicyFields bind:draft {busy} onsave={save} oncancel={() => (editing = false)} />
	{:else if part === 'loading'}
		<Spinner label="Loading policy…" showLabel />
	{:else if part === 'denied'}
		<Alert.Root variant="info" size="sm"><Alert.Title>{denied}</Alert.Title></Alert.Root>
	{:else if part === 'unavailable'}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				The policy could not be read right now, so it is not offered for editing: a save from an old
				read could overwrite it.
			</Alert.Title>
		</Alert.Root>
	{:else if policy}
		<div class="flex flex-wrap items-center gap-1.5"><PolicyBadges {policy} /></div>
	{:else}
		<NothingHere>
			No policy here. The nearest namespace above it that has one applies, then the project’s, then
			the estate’s defaults.
		</NothingHere>
	{/if}

	{#if writeError}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{writeError}</Alert.Title></Alert.Root
		>
	{/if}
</section>

<ConfirmWrite
	bind:about={removing}
	title={() => `Remove the maintenance policy of namespace ${catalogPath(ns)}?`}
	actionLabel={() => 'Remove'}
	{busy}
	onconfirm={remove}
>
	The nearest namespace above it that has a policy then governs its tables, else the project’s, else
	the estate’s defaults. They can delete old versions that this policy keeps.
</ConfirmWrite>
