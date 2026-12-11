<script lang="ts">
	// One control event, as every list of them prints it: the action, the object by its name, for a
	// grant the relation and the subject it names, the actor, and the full local date and time with
	// its zone. Each principal is its key, the form the access doors take back, on one line.
	import { formatZoned } from '@riksarkivet/ui/utils';
	import { Subject } from '#lib/access/identity/index.ts';
	import { principalKey } from '#lib/access/principal.ts';
	import { grantDetail, objectLabel, type ControlEvent } from './control.ts';

	let { event }: { event: ControlEvent } = $props();

	const grant = $derived(grantDetail(event));
</script>

<li class="event">
	<span class="action">{event.action.replaceAll('_', ' ')}</span>
	<span class="obj mono" title={event.object_id}>{objectLabel(event)}</span>
	<time class="ts mono" datetime={event.occurred_at}>{formatZoned(event.occurred_at)}</time>
	<!-- Who: the grant's subject and the actor share the row beneath, each on one line, so a key has
	     the width of the list rather than a fifth of it and is cut only where that room ends. -->
	<span class="who">
		{#if grant}
			<span class="part">
				<span class="mono word">{grant.relation}</span>
				<span class="word">{event.action === 'grant_revoked' ? 'from' : 'to'}</span>
				<Subject value={principalKey(grant.subject)} truncate />
				{#if grant.condition}<span class="cond word">(time-boxed: {grant.condition})</span>{/if}
			</span>
		{/if}
		<span class="part by">
			<span class="word">by</span>
			<Subject value={event.actor === null ? null : principalKey(event.actor)} truncate />
		</span>
	</span>
</li>

<style>
	.event {
		display: grid;
		grid-template-columns: 9rem minmax(0, 1fr) auto;
		grid-template-areas:
			'action obj ts'
			'. who who';
		column-gap: 12px;
		row-gap: 2px;
		align-items: baseline;
		padding: 6px 0;
		border-bottom: 1px solid color-mix(in srgb, var(--border) 45%, transparent);
		font-size: 12px;
	}
	@media (max-width: 860px) {
		.event {
			grid-template-columns: minmax(0, 1fr);
			grid-template-areas: 'action' 'obj' 'who' 'ts';
		}
	}
	.action {
		grid-area: action;
		color: var(--foreground);
		font-weight: 500;
	}
	.obj {
		grid-area: obj;
		color: var(--muted-foreground);
		min-width: 0;
		overflow-wrap: anywhere;
	}
	.ts {
		grid-area: ts;
		color: var(--muted-foreground);
		white-space: nowrap;
	}
	.who {
		grid-area: who;
		display: flex;
		flex-wrap: wrap;
		column-gap: 16px;
		min-width: 0;
		color: var(--muted-foreground);
	}
	/* One principal and the words that introduce it: the words keep their width, the key takes the
	   rest of the line and is cut with an ellipsis only when the line runs out. */
	.part {
		display: flex;
		align-items: baseline;
		gap: 4px;
		min-width: 0;
		max-width: 100%;
	}
	.word {
		flex: none;
		white-space: nowrap;
	}
	.mono {
		font-family: ui-monospace, monospace;
	}
</style>
