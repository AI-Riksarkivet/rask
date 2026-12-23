<script lang="ts">
	// The panel beside the access graph: the verdict, the selected node's stored tuples with grant and revoke,
	// and the model's text.
	import { Badge } from '@ui-kit/core/badge';
	import { Button, buttonVariants } from '@ui-kit/core/button';
	import * as Collapsible from '@ui-kit/core/collapsible';
	import * as Alert from '@ui-kit/core/alert';
	import * as CodeBlock from '@ui-kit/core/code-block';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { cn } from '@ui-kit/core/utils';
	import { Plus, ShieldAlert, Trash2 } from '@lucide/svelte';
	import { Subject } from './identity/index.ts';
	import { timeBoxLabel } from './time-box.ts';
	import { BOOKKEEPING_RELATIONS, type Tuple } from '../access';
	import { fetchObjectTuples } from '../remote/access.api';
	import { idType } from './graph';
	import { isGrantee } from './principal.ts';
	import GrantDialog from './InspectorGrantDialog.svelte';
	import RevokeDialog from './InspectorRevokeDialog.svelte';
	import Verdict from './InspectorVerdict.svelte';

	type Props = {
		/** The node's id in the store: a table or a namespace by its uuid. */
		selected: string | null;
		/** The table's or namespace's current name. */
		selectedName: string | null;
		verdict: { allowed: boolean; user: string; relation: string; object: string } | null;
		/** The derivation in words, one hop each. */
		chain: readonly string[];
		dsl: string | null;
		/** The relations a tuple on the selected object's type may name. */
		assignableRelations: readonly string[];
		/** The signed-in person's principal key. */
		mySub: string | null;
		/** The stored tuples the verdict rests on. */
		supportingTuples: readonly Tuple[];
		/** `{condition: {parameter: type}}` from the model. */
		modelConditions: Record<string, Record<string, string>>;
		onchanged: () => void;
	};

	let {
		selected,
		selectedName,
		verdict,
		chain,
		dsl,
		assignableRelations,
		mySub,
		supportingTuples,
		modelConditions,
		onchanged,
	}: Props = $props();

	const tuplesRead = $derived(selected ? fetchObjectTuples(selected) : null);
	const tuplesResult = $derived(tuplesRead?.current);
	const tuples = $derived(tuplesResult?.ok ? tuplesResult.data.tuples : null);
	const truncated = $derived(tuplesResult?.ok ? tuplesResult.data.truncated : false);
	/** Where the grants of the selected person or role are stored; null for a node that grants are stored on. */
	const holder = $derived.by(() => {
		const type = selected === null ? '' : idType(selected);
		if (type === 'user')
			return 'What this person is granted is stored on each object it opens, and the graph draws it.';
		if (type === 'role')
			return 'What this role is granted is stored on each object it opens, and the graph draws it. Only its members are stored here.';
		return null;
	});
	/** 0 while the first answer is out, else the answer's status. */
	const status = $derived(
		tuplesResult === undefined ? 0 : tuplesResult.ok ? 200 : tuplesResult.status,
	);

	let message = $state<{ ok: boolean; text: string } | null>(null);
	let grantOpen = $state(false);
	let showModel = $state(false);
	let revokeTarget = $state<Tuple | null>(null);

	async function written(outcome: { ok: boolean; text: string }): Promise<void> {
		message = outcome;
		if (!outcome.ok) return;
		await tuplesRead?.refresh();
		onchanged();
	}
</script>

<aside
	class="flex shrink-0 flex-col gap-4 sm:w-96 sm:overflow-y-auto sm:border-l sm:border-border sm:pl-4"
>
	<Verdict {verdict} {chain} {supportingTuples} />

	<section class="flex flex-col gap-2">
		<div class="flex items-center justify-between gap-2">
			<h2 class="text-[0.6875rem] tracking-wider uppercase">Tuples</h2>
			{#if selected && assignableRelations.length > 0}
				<Button size="sm" variant="outline" onclick={() => (grantOpen = true)}>
					<Plus size={12} /> Grant
				</Button>
			{/if}
		</div>

		{#if !selected}
			<Empty.Root size="sm" align="start" class="py-1">
				<Empty.Description
					>Select a node on the canvas to see the tuples stored on it.</Empty.Description
				>
			</Empty.Root>
		{:else}
			{#if selectedName}
				<p class="truncate font-mono text-[0.8125rem]" title={selectedName}>{selectedName}</p>
			{/if}
			<p class="text-muted-foreground truncate font-mono text-[0.8125rem]" title={selected}>
				{selected}
			</p>
			{#if holder !== null}
				<p class="text-muted-foreground text-[0.8125rem]">{holder}</p>
			{/if}
			{#if status === 0 && tuples === null}
				<Spinner label="Reading the tuples stored here…" showLabel />
			{:else if status === 401 || status === 403}
				<Alert.Root variant="info" size="sm">
					<ShieldAlert aria-hidden="true" />
					<Alert.Title>The tuple store is estate-admin only.</Alert.Title>
				</Alert.Root>
			{:else if tuples === null}
				<Alert.Root variant="destructive" size="sm">
					<Alert.Title>Tuple store unreachable (HTTP {status}).</Alert.Title>
				</Alert.Root>
			{:else if tuples.length === 0}
				{#if holder === null}
					<Empty.Root size="sm" align="start" class="py-1">
						<Empty.Description>
							No tuples stored on this object — any access it has is derived.
						</Empty.Description>
					</Empty.Root>
				{/if}
			{:else}
				<ul class="flex flex-col gap-1">
					{#each tuples as t (`${t.user}|${t.relation}|${t.object}`)}
						{@const grantWindow = timeBoxLabel(t.condition, modelConditions)}
						<li class="flex items-center gap-2 rounded border border-border px-2 py-1">
							<div class="min-w-0 flex-1">
								<div class="text-[0.8125rem]"><Subject value={t.user} /></div>
								<Badge variant="secondary" class="mt-0.5 font-mono normal-case">{t.relation}</Badge>
								{#if grantWindow !== null}
									<p class="text-muted-foreground mt-0.5 text-[0.8125rem]">
										Time-boxed {grantWindow}
									</p>
								{/if}
							</div>
							{#if isGrantee(t.user) && !BOOKKEEPING_RELATIONS.has(t.relation)}
								<Button
									size="sm"
									variant="ghost"
									aria-label="Revoke {t.user} {t.relation} {t.object}"
									onclick={() => (revokeTarget = t)}
								>
									<Trash2 size={12} />
								</Button>
							{/if}
						</li>
					{/each}
				</ul>
				{#if truncated}
					<Alert.Root variant="info" size="sm" class="mt-1">
						<Alert.Title>
							Showing the first pages only: this object holds more tuples than the inspector reads.
						</Alert.Title>
					</Alert.Root>
				{/if}
			{/if}
		{/if}

		{#if message}
			<Alert.Root
				live={message.ok ? 'polite' : 'assertive'}
				variant={message.ok ? 'success' : 'destructive'}
				size="sm"
			>
				<Alert.Title>{message.text}</Alert.Title>
			</Alert.Root>
		{/if}
	</section>

	{#if dsl}
		<Collapsible.Root bind:open={showModel} class="flex flex-col gap-2">
			<Collapsible.Trigger
				class={cn(
					buttonVariants({ variant: 'ghost', size: 'sm' }),
					'text-muted-foreground justify-between',
				)}
			>
				Model DSL {showModel ? '−' : '+'}
			</Collapsible.Trigger>
			<Collapsible.Content>
				<CodeBlock.Root size="sm">
					<CodeBlock.Content code={dsl} class="max-h-72" aria-label="The authorization model" />
				</CodeBlock.Root>
			</Collapsible.Content>
		</Collapsible.Root>
	{/if}
</aside>

<GrantDialog
	bind:open={grantOpen}
	{selected}
	{selectedName}
	{assignableRelations}
	{mySub}
	{modelConditions}
	ondone={written}
/>

<RevokeDialog target={revokeTarget} onclose={() => (revokeTarget = null)} ondone={written} />
