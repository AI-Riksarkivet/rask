<script lang="ts">
	// One control event, as every list of them prints it: the action, the object by its name, for a
	// grant the access level and the subject it names, the actor, and the full local date and time with
	// its zone. Each principal is its key, the form the access doors take back, on one line.
	import { formatZoned } from '@riksarkivet/ui/utils';
	import { Subject } from '#lib/access/identity/index.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import { grantDetail, objectLabel, type ControlEvent } from './control.ts';

	let { event }: { event: ControlEvent } = $props();

	const grant = $derived(grantDetail(event));
</script>

<!-- One row on a desktop (action, object, time) with who beneath the object; one column below 861 px,
     the time last. -->
<li
	class="border-border/45 text-muted-foreground grid grid-cols-1 items-baseline gap-x-3 gap-y-0.5 border-b py-1.5 text-[0.8125rem] min-[861px]:grid-cols-[9rem_minmax(0,1fr)_auto]"
>
	<span class="text-foreground">{event.action.replaceAll('_', ' ')}</span>
	<span class="min-w-0 font-mono [overflow-wrap:anywhere]" title={event.object_id}
		>{objectLabel(event)}</span
	>
	<time class="font-mono whitespace-nowrap max-[860px]:order-last" datetime={event.occurred_at}
		>{formatZoned(event.occurred_at)}</time
	>
	<!-- Who: the grant's subject and the actor share the row beneath, each on one line, so a key has
	     the width of the list rather than a fifth of it and is cut only where that room ends. Each
	     principal keeps its introducing words whole, and its key takes the rest of the line. -->
	<span class="flex min-w-0 flex-wrap gap-x-4 min-[861px]:col-span-2 min-[861px]:col-start-2">
		{#if grant}
			<span class="flex max-w-full min-w-0 items-baseline gap-1">
				<span class="flex-none font-mono whitespace-nowrap">{grant.relation}</span>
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
