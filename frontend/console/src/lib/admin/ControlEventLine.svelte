<script lang="ts">
	// One governance event, as every list of them shows it.
	import { formatZoned } from '@ui-kit/core/utils';
	import { Subject } from '#lib/access/identity/index.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import { rungNoun } from '#lib/access/rungs.ts';
	import { changeInWords, grantDetail, objectLabel, type ControlEvent } from './control.ts';

	let { event }: { event: ControlEvent } = $props();

	const grant = $derived(grantDetail(event));
	const change = $derived(changeInWords(event));
</script>

<li
	class="border-border/45 text-muted-foreground grid grid-cols-1 items-baseline gap-x-3 gap-y-0.5 border-b py-1.5 text-sm min-[861px]:grid-cols-[9rem_minmax(0,1fr)_auto]"
>
	<span class="text-foreground">{change?.action ?? event.action.replaceAll('_', ' ')}</span>
	<span class="min-w-0 font-mono [overflow-wrap:anywhere]" title={event.object_id}
		>{objectLabel(event)}</span
	>
	<time class="whitespace-nowrap tabular-nums max-[860px]:order-last" datetime={event.occurred_at}
		>{formatZoned(event.occurred_at)}</time
	>
	<!-- On a row of its own, so a long principal key has the width of the list. -->
	<span class="flex min-w-0 flex-wrap gap-x-4 min-[861px]:col-span-2 min-[861px]:col-start-2">
		{#if change}
			<span class="max-w-full min-w-0 [overflow-wrap:anywhere]">{change.detail}</span>
		{/if}
		{#if grant}
			<span class="flex max-w-full min-w-0 items-baseline gap-1">
				<span class="flex-none whitespace-nowrap">{rungNoun(grant.relation)}</span>
				<span class="flex-none whitespace-nowrap"
					>{event.action === 'grant_revoked' ? 'from' : 'to'}</span
				>
				<Subject value={principalKey(grant.subject)} truncate />
				{#if grant.condition}<span class="flex-none whitespace-nowrap"
						>(time-boxed: {grant.condition})</span
					>{/if}
			</span>
		{/if}
		<span class="flex max-w-full min-w-0 items-baseline gap-1" data-slot="control-event-actor">
			<span class="flex-none whitespace-nowrap">by</span>
			<Subject value={event.actor === null ? null : principalKey(event.actor)} truncate />
		</span>
	</span>
</li>
