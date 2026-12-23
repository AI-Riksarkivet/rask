<script lang="ts">
	// The events the message bus refused, with a retry for each. The catalog sends a retried event after it answers, so
	// one that is refused again comes back at a later read.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import { formatRelative, formatZoned } from '@ui-kit/core/utils';
	import { RefreshCw } from '@lucide/svelte';
	import { SvelteSet } from 'svelte/reactivity';
	import { failedInWords } from '#lib/failed-in-words.ts';
	import {
		fetchRefusedEvents,
		retryRefusedEvent,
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

	const retrying = new SvelteSet<string>();
	let outcome = $state.raw<{ ok: boolean; text: string } | null>(null);

	const nameOf = (event: RefusedEvent): string =>
		[event.type?.replaceAll('_', ' ') ?? 'an unreadable event', event.subject]
			.filter(Boolean)
			.join(' ');

	async function retry(event: RefusedEvent): Promise<void> {
		if (retrying.has(event.event_id)) return;
		retrying.add(event.event_id);
		outcome = null;
		const name = nameOf(event);
		try {
			const result = await retryRefusedEvent({ eventId: event.event_id, name });
			outcome = result.ok
				? {
						ok: true,
						text: `Asked for again: ${name}. If the bus refuses it once more, it is back on this list at the next reload.`,
					}
				: {
						ok: false,
						text:
							result.status === 0
								? `The catalog did not answer, so it is not known whether ${name} will be sent again.`
								: result.detail,
					};
		} finally {
			retrying.delete(event.event_id);
		}
	}

	function reload(): void {
		outcome = null;
		for (const read of reads) void read.refresh();
	}
</script>

<section id="refused" aria-labelledby="refused-heading" class="flex scroll-mt-4 flex-col gap-2">
	<div class="flex items-center gap-2">
		<h2 id="refused-heading" class="text-base">Refused by the bus</h2>
		<Button variant="ghost" size="sm" onclick={reload} disabled={reading}>
			<RefreshCw aria-hidden="true" /> Reload
		</Button>
	</div>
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
		<Alert.Root variant="warning" size="sm">
			<Alert.Title>The refused events could not be read: {failedInWords(failed)}.</Alert.Title>
		</Alert.Root>
	{/if}
	{#if events.length > 0}
		<p class="text-muted-foreground max-w-[78ch] text-sm">
			Whoever follows these events has not heard of them. A retry sends one again as it was, so put
			right what the reason names first.
		</p>
		<Table.Root aria-labelledby="refused-heading">
			<Table.Header>
				<Table.Row>
					<Table.Head>Event</Table.Head>
					<Table.Head>Reason</Table.Head>
					<Table.Head><span class="sr-only">Retry</span></Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each events as event (event.event_id)}
					<Table.Row>
						<Table.Cell class="align-top whitespace-normal">
							{event.type?.replaceAll('_', ' ') ?? 'an unreadable event'}
							<div class="text-muted-foreground text-sm">
								{#if event.subject}
									<span class="block font-mono [overflow-wrap:anywhere]">{event.subject}</span>
								{/if}
								refused {formatRelative(event.refused_at)},
								<time datetime={event.refused_at}>{formatZoned(event.refused_at)}</time>
							</div>
						</Table.Cell>
						<Table.Cell class="align-top whitespace-normal [overflow-wrap:anywhere]"
							>{event.refusal}</Table.Cell
						>
						<Table.Cell class="text-right align-top">
							{@const act = retrying.has(event.event_id) ? 'Asking…' : 'Retry'}
							<Button
								variant="secondary"
								size="sm"
								aria-label="{act} {nameOf(event)}"
								disabled={retrying.has(event.event_id)}
								onclick={() => retry(event)}>{act}</Button
							>
						</Table.Cell>
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
		{#if next !== null}
			<Button
				variant="secondary"
				size="sm"
				class="self-start"
				disabled={reading}
				onclick={() => (further = [...further, next])}>Load more</Button
			>
		{/if}
	{:else if reading}
		<Spinner label="Reading the refused events…" showLabel />
	{:else if !failed}
		<p class="text-muted-foreground text-sm">The bus has refused no event.</p>
	{/if}
</section>
