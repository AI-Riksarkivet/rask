<script lang="ts">
	// A namespace's maintenance policy, with the controls to set, edit and remove it. Key it by the namespace, or an
	// editor left open would save one namespace's draft to the next.
	//
	// A policy that could not be read ("unavailable") is not shown as "none", which would invite someone to overwrite it.
	import { Trash2 } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import { GatedAction } from '@ui-kit/core/gated-action';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { policyDraftOf, policyRequestFrom, type PolicyDraft } from '#lib/policies.ts';
	import {
		deleteNamespacePolicy,
		fetchNamespacePolicy,
		setNamespacePolicy,
	} from './remote/namespace.api';
	import PolicyFields from './PolicyFields.svelte';

	let {
		ns,
		read,
		perms,
	}: {
		ns: string;
		read: ReturnType<typeof fetchNamespacePolicy>;
		/** The caller's permissions on the namespace; `null` until they are answered. */
		perms: Record<string, boolean> | null;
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
			: 'Denied: viewing this policy needs reader access on the namespace.',
	);

	// The permission the catalog asks to set or delete a policy.
	const mayEdit = $derived(perms?.can_delete === true);
	const permsSettled = $derived(perms !== null);
	const allowed = $derived(!permsSettled || mayEdit);
	const REASON_EDIT = $derived(`Changing this policy needs modifier access (can_delete) on ${ns}.`);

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
		opened = policyDraftOf(policy);
		draft = policyDraftOf(policy);
		writeError = null;
		editing = true;
	}

	function fail(status: number, detailText: string): void {
		if (status === 401) writeError = 'Sign in to edit the maintenance policy.';
		else if (status === 403)
			writeError = 'Denied: policy changes need modifier access (can_delete).';
		else writeError = detailText;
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
			const res = await deleteNamespacePolicy({ namespace: ns });
			if (res.ok) await settled();
			else fail(res.status, res.detail);
		} catch (err) {
			writeError = `policy response drifted from the contract: ${String(err)}`;
		} finally {
			busy = false;
		}
	}
</script>

<section class="mb-6 flex flex-col gap-1.5 text-[0.8125rem]">
	<h2 class="m-0 text-sm">Maintenance policy</h2>
	<p class="text-muted-foreground max-w-[78ch]">
		This policy governs every table under <span class="font-mono">{ns}</span> that has none of its own
		and none on a namespace nearer to it. A version that a tag names is never cleaned up.
	</p>
	{#if editing}
		<PolicyFields bind:draft {busy} onsave={save} oncancel={() => (editing = false)} />
	{:else if part === 'loading'}
		<Spinner label="Loading policy…" showLabel />
	{:else if part === 'denied'}
		<Alert.Root variant="info" size="sm"><Alert.Title>{denied}</Alert.Title></Alert.Root>
	{:else if part === 'unavailable'}
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>
				Policy unavailable right now — not shown to avoid an overwriting edit against a stale read.
			</Alert.Title>
		</Alert.Root>
	{:else if policy}
		<div class="flex flex-wrap items-center gap-1.5">
			{#if policy.retention_days}<Badge variant="secondary" class="font-mono normal-case"
					>retention {policy.retention_days}d</Badge
				>{/if}
			{#if policy.retain_versions}<Badge variant="secondary" class="font-mono normal-case"
					>keep last {policy.retain_versions}</Badge
				>{/if}
			{#if policy.compact_interval_hours}<Badge variant="secondary" class="font-mono normal-case"
					>every {policy.compact_interval_hours}h</Badge
				>{/if}
			{#if policy.target_rows_per_fragment}<Badge variant="secondary" class="font-mono normal-case"
					>target {policy.target_rows_per_fragment} rows/frag</Badge
				>{/if}
			{#if !policy.compact_enabled}<Badge variant="warning" class="font-mono normal-case"
					>maintenance off</Badge
				>{/if}
			<!-- `GatedAction` disables without the native attribute, which would take the control out of the tab order and
			     lose its tooltip. So `disabled` is set only on a control that is allowed. -->
			<GatedAction {allowed} action="Edit policy" reason={REASON_EDIT}>
				<Button variant="ghost" size="sm" onclick={startEdit}>Edit</Button>
			</GatedAction>
			<GatedAction {allowed} action="Remove policy" reason={REASON_EDIT}>
				<Button variant="destructive" size="sm" disabled={allowed && busy} onclick={remove}>
					<Trash2 size={12} /> Remove
				</Button>
			</GatedAction>
		</div>
	{:else}
		<Empty.Root size="sm" align="start" layout="horizontal" class="py-1">
			<Empty.Description
				>No policy here. The nearest namespace above it that has one applies, then the project’s,
				then the estate’s defaults.</Empty.Description
			>
			<Empty.Content>
				<GatedAction {allowed} action="Set policy" reason={REASON_EDIT}>
					<Button variant="ghost" size="sm" onclick={startEdit}>Set policy</Button>
				</GatedAction>
			</Empty.Content>
		</Empty.Root>
	{/if}
	{#if permsSettled && !mayEdit}
		<p class="text-muted-foreground">{REASON_EDIT}</p>
	{/if}
	{#if shownError}
		<Alert.Root live="assertive" variant="destructive" size="sm"
			><Alert.Title>{shownError}</Alert.Title></Alert.Root
		>
	{/if}
</section>
