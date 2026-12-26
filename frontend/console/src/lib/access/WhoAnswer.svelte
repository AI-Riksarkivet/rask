<script lang="ts">
	// Everyone who may do something on an object, one row each, which opens to the grants that let them.
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import { capitalised } from '#lib/capitalised.ts';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import { plural } from '#lib/plural.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { accessHref } from '#lib/scope.ts';
	import { fetchWho, type Who } from './answer.api.ts';
	import AnswerFailed from './AnswerFailed.svelte';
	import { claimsWords, claimWords, kindWords } from './asked-words.ts';
	import { levelName } from './levels.ts';
	import OpeningRow from './OpeningRow.svelte';
	import { machineOf } from './principal-names.ts';
	import { graphHref, personHref, type Question } from './question.ts';
	import Reasons from './Reasons.svelte';
	import { insideWords, throughWords } from './way-words.ts';

	let { question }: { question: Extract<Question, { ask: 'who' }> } = $props();

	const read = $derived(fetchWho({ relation: question.relation, object: question.object }));
	const answer = $derived(read.current);

	const SHOWN_AT_FIRST = 50;

	let open = $state<string | null>(null);
	let all = $state(false);

	const nameOf = (key: string): string => principalLabel(key).text;
	const people = $derived(
		answer?.ok
			? [...answer.data.people].sort((a, b) => nameOf(a.key).localeCompare(nameOf(b.key)))
			: [],
	);
	const shown = $derived(all ? people : people.slice(0, SHOWN_AT_FIRST));

	/** How many, and what they can do. */
	function headline({ everyone, truncated, relation }: Who): string {
		if (everyone) return `Everyone who signs in ${claimWords(relation, true)}`;
		if (people.length === 0) return `Nobody ${claimWords(relation, true)}`;
		const many = `${truncated ? 'At least ' : ''}${plural(people.length, 'person or account', 'people and accounts')}`;
		return `${many} ${people.length === 1 ? claimWords(relation, true) : claimsWords(relation)}`;
	}
	function through({ facts }: Who, { basis }: Who['people'][number]): string {
		const [first] = basis.ways;
		switch (basis.by) {
			case 'alone':
				return facts === null || first === undefined ? 'not known' : throughWords(first, facts);
			case 'together':
				return 'several grants together';
			case 'inside':
				return 'a grant on something in it';
			case 'unfound':
				return 'a grant that was not found';
			case 'unknown':
				return 'not known';
		}
	}
</script>

{#if answer === undefined}
	<Spinner label="Asking the catalog…" showLabel />
{:else if !answer.ok}
	<AnswerFailed failure={answer} onretry={() => void read.refresh()} />
{:else}
	{@const who = answer.data}
	{@const kind = kindWords(who.place.kind)}
	{@const href = accessHref(null, who.place.kind, who.place.id)}
	<h2 class="m-0 text-lg [overflow-wrap:anywhere]" data-testid="answer">
		{headline(who)}
		{kind}
		{#if href}<Link class={TEXT_LINK} {href}
			>{levelName(who.place)}</Link
		>{:else}{levelName(who.place)}{/if}
	</h2>
	{#if who.truncated}
		<p class="text-muted-foreground m-0">
			The store reached its limit or ran out of time, so there may be more.
		</p>
	{/if}
	{#if who.seenFromInside}
		<p class="text-muted-foreground m-0">{insideWords(kind)}</p>
	{/if}
	{#if who.unread !== null}
		<p class="m-0">What lets them could not be read: {who.unread}.</p>
	{/if}
	{#if people.length > 0}
		<Table.Root class="max-w-4xl text-sm" aria-label="Who can">
			<Table.Header>
				<Table.Row class="hover:bg-transparent">
					<Table.Head class="min-w-44">Person</Table.Head>
					<Table.Head>Through</Table.Head>
					<Table.Head class="w-8"><span class="sr-only">Why</span></Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each shown as person (person.key)}
					{@const label = principalLabel(person.key)}
					{@const enough = person.basis.by === 'alone' ? person.basis.ways.length : 0}
					<OpeningRow
						key={person.key}
						label="Why {label.text}"
						columns={3}
						opened={open === person.key}
						ontoggle={() => (open = open === person.key ? null : person.key)}
					>
						<Table.Cell class="whitespace-normal">
							<span class="[overflow-wrap:anywhere]" title={label.title}>{label.text}</span>
							{#if machineOf(person.key)}
								<span class="text-muted-foreground block text-xs">service account</span>
							{/if}
						</Table.Cell>
						<Table.Cell class="text-muted-foreground whitespace-normal">
							{capitalised(through(who, person))}
							{#if enough > 1}
								<span title="{enough} grants give it to them">+{enough - 1}</span>
							{/if}
						</Table.Cell>
						{#snippet why()}
							{#if who.facts !== null}
								<Reasons
									person={{ key: person.key, name: label.text }}
									basis={person.basis}
									facts={who.facts}
									{kind}
								/>
							{/if}
							<Link class={TEXT_LINK} href={personHref(person.key)}>
								Everything {label.text} holds
							</Link>
						{/snippet}
					</OpeningRow>
				{/each}
			</Table.Body>
		</Table.Root>
		{#if people.length > shown.length}
			<div>
				<Button variant="secondary" size="sm" onclick={() => (all = true)}>
					Show all {people.length}
				</Button>
			</div>
		{/if}
	{/if}
	<div class="flex flex-wrap items-center gap-x-4 gap-y-1.5">
		<Link class={TEXT_LINK} href={graphHref(who.object)}>The grants around this {kind}</Link>
	</div>
{/if}
