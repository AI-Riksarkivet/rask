<script lang="ts">
	// The panel beside the graph of grants: who is granted what on the node opened, and the controls that give and take
	// back a grant there. Mount it afresh for each node.
	import { X } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import { fetchObjectTuples, fetchStoredRole } from '#lib/remote/access.api.ts';
	import { accessHref, projectHref } from '#lib/scope.ts';
	import { MANAGED_SWITCH, type Tuple } from '../access.ts';
	import { kindWords } from './asked-words.ts';
	import { idType } from './graph.ts';
	import HolderName from './HolderName.svelte';
	import GrantDialog from './InspectorGrantDialog.svelte';
	import RevokeDialog from './InspectorRevokeDialog.svelte';
	import { refusalReason } from './levels.ts';
	import { grantableLevels } from './model-graph.ts';
	import ObjectChip from '#lib/ObjectChip.svelte';
	import { isGrantee, principalKey } from './principal.ts';
	import { askHref, personHref } from './question.ts';
	import { rungNoun } from './rungs.ts';
	import { timeBoxLabel, type ModelConditions } from './time-box.ts';
	import { switchedOnWords } from './way-words.ts';

	let {
		node,
		kind,
		name,
		note = null,
		title,
		catalogName,
		dsl,
		conditions,
		onclose,
		onchanged,
	}: {
		/** The node as the store names it. */
		node: string;
		/** As the graph draws it. */
		kind: string;
		name: string;
		note?: string | null;
		title: string;
		/** What the catalog calls a table or a namespace, which the store holds by uuid. */
		catalogName: string | null;
		dsl: string;
		conditions: ModelConditions;
		onclose: () => void;
		/** Called after a grant was written or taken back. */
		onchanged: () => void;
	} = $props();

	const type = $derived(idType(node));
	const id = $derived(catalogName ?? node.slice(type.length + 1));
	const levels = $derived(grantableLevels(dsl, type));

	const read = $derived(type === 'user' ? null : fetchObjectTuples(node));
	const answer = $derived(read?.current);
	const held = $derived(answer?.ok ? answer.data.tuples.filter((t) => isGrantee(t.user)) : []);
	// The switch is stored as a grant to everyone, and gives nobody anything.
	const grants = $derived(held.filter((t) => t.relation !== MANAGED_SWITCH));

	const roleRead = $derived(type === 'role' ? fetchStoredRole(id) : null);
	const project = $derived(roleRead?.current?.project ?? null);
	const href = $derived(
		project === null ? accessHref(null, kind, id) : projectHref(project, 'roles'),
	);

	let outcome = $state<{ ok: boolean; text: string } | null>(null);
	let leaving = $state.raw<Tuple | null>(null);

	function written(done: { ok: boolean; text: string }): void {
		outcome = done;
		if (done.ok) onchanged();
	}
</script>

<aside
	class="flex w-80 shrink-0 flex-col gap-4 overflow-y-auto"
	aria-label="About {kind} {name}"
	data-testid="node-panel"
>
	<div class="flex items-start gap-2">
		<ObjectChip {kind} {name} {note} {title} strong class="flex-1" />
		<Button variant="ghost" size="icon-xs" aria-label="Close" onclick={onclose}>
			<X aria-hidden="true" />
		</Button>
	</div>
	<div class="flex flex-wrap gap-x-4 gap-y-1.5">
		{#if type === 'user'}
			<Link class={TEXT_LINK} href={personHref(principalKey(node))}>Everything {name} holds</Link>
		{:else if href}
			<Link class={TEXT_LINK} {href}>
				{type === 'role' ? 'The project’s roles' : 'Its Access page'}
			</Link>
		{/if}
		{#if type === 'table'}
			<Link
				class={TEXT_LINK}
				href={askHref({ ask: 'who', relation: 'can_read_data', object: `table:${id}` })}
			>
				Who can read it?
			</Link>
		{/if}
	</div>

	{#if type === 'user'}
		<p class="text-muted-foreground m-0">
			A person’s grants are kept on each object they open, which the graph draws.
		</p>
	{:else}
		<section class="flex flex-col gap-2">
			<div class="flex items-center justify-between gap-2">
				<h2 class="m-0 text-sm">
					{type === 'role' ? 'Who is in it' : 'Granted on it'}
				</h2>
				{#if levels.length > 0}
					<GrantDialog
						object={node}
						{catalogName}
						where="{kindWords(kind)} {title}"
						{levels}
						{conditions}
						ondone={written}
					/>
				{/if}
			</div>
			{#if outcome}
				<Alert.Root
					live={outcome.ok ? 'polite' : 'assertive'}
					variant={outcome.ok ? 'success' : 'destructive'}
					size="sm"
				>
					<Alert.Title>{outcome.text}</Alert.Title>
				</Alert.Root>
			{/if}
			{#if answer === undefined}
				<Spinner label="Reading the grants on it…" showLabel />
			{:else if !answer.ok}
				<Alert.Root variant="destructive" size="sm">
					<Alert.Title>
						The grants on it could not be read: {refusalReason(answer.status, answer.detail)}.
					</Alert.Title>
				</Alert.Root>
			{:else if grants.length === 0}
				<p class="text-muted-foreground m-0">
					{type === 'role'
						? 'Nobody.'
						: 'Nothing is granted on it. Whoever reaches it does so through what contains it, or what is in it.'}
				</p>
			{:else}
				<ul class="m-0 flex list-none flex-col gap-1 p-0">
					{#each grants as grant (`${grant.user} ${grant.relation}`)}
						{@const window = timeBoxLabel(grant.condition, conditions)}
						<li class="flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5">
							<div class="min-w-0">
								<HolderName user={grant.user} />
								<span class="text-muted-foreground block">
									{grant.relation === 'assignee' ? 'member' : rungNoun(grant.relation)}{window
										? ` ${window}`
										: ''}
								</span>
							</div>
							<Button size="xs" variant="secondary" onclick={() => (leaving = grant)}>
								Take back
							</Button>
						</li>
					{/each}
				</ul>
				{#if answer.data.truncated}
					<p class="text-muted-foreground m-0">It holds more grants than are shown here.</p>
				{/if}
			{/if}
			{#if held.length > grants.length}
				<p class="text-muted-foreground m-0">{switchedOnWords(type)}</p>
			{/if}
		</section>
	{/if}
</aside>

<RevokeDialog target={leaving} onclose={() => (leaving = null)} ondone={written} />
