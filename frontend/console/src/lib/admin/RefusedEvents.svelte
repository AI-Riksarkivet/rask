<script lang="ts">
	// The events the message bus refused, each of which can be sent again, or removed where that cannot help. The catalog
	// sends it after it answers, so one that is refused once more comes back at a later read.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import { RefreshCw } from '@lucide/svelte';
	import { SvelteMap } from 'svelte/reactivity';
	import { changeOf, changeOfRefused, type Change } from '#lib/changes/change.ts';
	import { settled } from '#lib/changes/list.ts';
	import { changeNames } from '#lib/changes/names.svelte.ts';
	import { sentenceOf, textOf } from '#lib/changes/words.ts';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { controlFeed } from '#lib/live/feeds.api.ts';
	import Moment from '#lib/Moment.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import Sentence from '#lib/Sentence.svelte';
	import type { Piece } from '#lib/sentence.ts';
	import { writeFailed, type Asked } from '#lib/write-failed.ts';
	import {
		fetchRefusedEvents,
		removeRefusedEvent,
		sendRefusedEventAgain,
		type RefusedEvent,
	} from './refused-events.api.ts';

	/** Where each further page starts. Kept when the pages are read again, so that the list keeps its length. */
	let further = $state.raw<readonly number[]>([]);
	const reads = $derived([
		fetchRefusedEvents({}),
		...further.map((after) => fetchRefusedEvents({ after })),
	]);
	const answers = $derived(reads.map((read) => read.current));
	const failed = $derived(answers.find((answer) => answer !== undefined && !answer.ok));
	const reading = $derived(reads.some((read) => read.loading));
	/** Each event once: a page read again can reach into the next one. */
	const events = $derived([
		...new Map(
			answers.flatMap((answer) =>
				answer?.ok ? answer.data.events.map((event) => [event.event_id, event] as const) : [],
			),
		).values(),
	]);
	const last = $derived(answers.at(-1));
	const next = $derived(last?.ok ? (last.data.next ?? null) : null);

	// A refused event names its object by id, whose name the changes that did arrive may tell.
	const feed = controlFeed();
	const changes = $derived.by(() => {
		const told = (feed.current?.entries ?? []).flatMap((entry) =>
			entry.kind === 'event' ? [changeOf(entry.event)] : [],
		);
		const refused = events.map(changeOfRefused).filter((c): c is Change => c !== null);
		return new Map(settled([...told, ...refused]).map((c) => [c.key, c]));
	});
	const names = changeNames(() => []);
	function sentence(event: RefusedEvent): Piece[] {
		const change = changes.get(event.event_id);
		return change === undefined
			? ['An event that the catalog cannot read']
			: sentenceOf([change], names);
	}

	/** An event with what it tells of, which this page cannot say any more once the event is off the list. */
	type Shown = { eventId: string; name: string };
	const RULE = 'only an estate admin may';
	const WRITES = {
		send: {
			make: sendRefusedEventAgain,
			done: (name: string) =>
				`Asked for again: “${name}”. If the bus refuses it once more, it is back in this list at the next reading.`,
			asked: (name: string): Asked => ({
				act: 'send it again',
				maybe: `“${name}” may be on its way`,
				rule: RULE,
			}),
		},
		remove: {
			make: removeRefusedEvent,
			done: (name: string) => `Removed: “${name}”. It will never be sent.`,
			asked: (name: string): Asked => ({
				act: 'remove it',
				maybe: `“${name}” may have been removed`,
				rule: RULE,
			}),
		},
	};
	/** The write that is out for an event, by the event's id. */
	const out = new SvelteMap<string, keyof typeof WRITES>();
	let removing = $state.raw<Shown | null>(null);
	let outcome = $state.raw<{ ok: boolean; text: string } | null>(null);

	async function write(kind: keyof typeof WRITES, { eventId, name }: Shown): Promise<void> {
		if (out.has(eventId)) return;
		out.set(eventId, kind);
		outcome = null;
		const { make, done, asked } = WRITES[kind];
		try {
			const result = await make({ eventId, name });
			outcome = result.ok
				? { ok: true, text: done(name) }
				: { ok: false, text: writeFailed(result, asked(name)) };
		} finally {
			out.delete(eventId);
		}
	}

	function readAgain(): void {
		outcome = null;
		for (const read of reads) void read.refresh();
	}
</script>

<section
	id="refused"
	aria-label="Refused by the bus"
	class="flex scroll-mt-4 flex-col gap-2 empty:hidden"
>
	{#if events.length > 0}
		<div class="flex items-center gap-2">
			<h2 class="text-base">Refused by the bus</h2>
			<Button variant="ghost" size="sm" onclick={readAgain} disabled={reading}>
				<RefreshCw aria-hidden="true" /> Read again
			</Button>
		</div>
		<p class="text-muted-foreground m-0 max-w-[78ch] text-sm">
			Whoever follows these events has not heard of them. An event is sent again as it was, so put
			right what the reason names first. One without a valid signature can only be removed: find out
			first who wrote it.
		</p>
	{/if}
	{#if outcome}
		<Alert.Root
			variant={outcome.ok ? 'success' : 'destructive'}
			live={outcome.ok ? 'polite' : 'assertive'}
			size="sm"
		>
			<Alert.Title>{outcome.text}</Alert.Title>
		</Alert.Root>
	{/if}
	{#if failed && !failed.ok}
		<ReadFailed what="The refused events" failure={failed} onretry={readAgain} />
	{/if}
	{#if events.length > 0}
		<ul class="border-border m-0 list-none border-t p-0" aria-label="Refused events">
			{#each events as event (event.event_id)}
				{@const pieces = sentence(event)}
				{@const shown = { eventId: event.event_id, name: textOf(pieces) }}
				{@const busy = out.has(event.event_id)}
				{@const sending = out.get(event.event_id) === 'send'}
				<li class="border-border/50 flex items-start gap-4 border-b px-1 py-2 text-sm">
					<div class="text-muted-foreground min-w-0 flex-1 [overflow-wrap:anywhere]">
						<p class="m-0 [&_strong]:font-medium"><Sentence {pieces} /></p>
						<p class="m-0">Refused <Moment at={event.refused_at} />: {event.refusal}</p>
					</div>
					<div class="flex shrink-0 gap-2">
						<Button
							variant="secondary"
							size="sm"
							aria-label="{sending ? 'Sending' : 'Send again'}: {shown.name}"
							disabled={busy}
							onclick={() => write('send', shown)}>{sending ? 'Sending…' : 'Send again'}</Button
						>
						<Button
							variant="ghost"
							size="sm"
							aria-label="Remove: {shown.name}"
							disabled={busy}
							onclick={() => (removing = shown)}>Remove</Button
						>
					</div>
				</li>
			{/each}
		</ul>
		{#if next !== null}
			<Button
				variant="secondary"
				size="sm"
				class="self-start"
				disabled={reading}
				onclick={() => (further = [...further, next])}>Show more</Button
			>
		{/if}
	{:else if reading}
		<Spinner label="Reading the refused events…" showLabel />
	{:else if !failed}
		<p class="text-muted-foreground m-0 text-sm">The bus has refused no event.</p>
	{/if}
</section>

<ConfirmWrite
	bind:about={removing}
	title={() => 'Remove this event?'}
	actionLabel={() => 'Remove'}
	busy={removing !== null && out.has(removing.eventId)}
	onconfirm={(event) => write('remove', event)}
>
	{#snippet children({ name })}
		“{name}” is then never sent, and whoever follows these events will not hear of it. Nothing else
		changes.
	{/snippet}
</ConfirmWrite>
