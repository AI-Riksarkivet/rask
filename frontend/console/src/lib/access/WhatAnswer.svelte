<script lang="ts">
	// Every object of a kind on which someone may do something.
	import { Button } from '@ui-kit/core/button';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import { capitalised } from '#lib/capitalised.ts';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import { plural } from '#lib/plural.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { accessHref } from '#lib/scope.ts';
	import { fetchWhat } from './answer.api.ts';
	import AnswerFailed from './AnswerFailed.svelte';
	import { claimWords, kindWords } from './asked-words.ts';
	import { levelName } from './levels.ts';
	import { askHref, personHref, type Question } from './question.ts';

	let { question }: { question: Extract<Question, { ask: 'what' }> } = $props();

	const read = $derived(
		fetchWhat({ user: question.user, relation: question.relation, type: question.type }),
	);
	const answer = $derived(read.current);

	const SHOWN_AT_FIRST = 100;

	let all = $state(false);
	const found = $derived(
		answer?.ok
			? [...answer.data.found].sort((a, b) => levelName(a.place).localeCompare(levelName(b.place)))
			: [],
	);
	const shown = $derived(all ? found : found.slice(0, SHOWN_AT_FIRST));
	const kind = $derived(kindWords(question.type));
</script>

{#if answer === undefined}
	<Spinner label="Asking the catalog…" showLabel />
{:else if !answer.ok}
	<AnswerFailed failure={answer} onretry={() => void read.refresh()} />
{:else}
	{@const { who, truncated } = answer.data}
	{@const name = who.role ?? principalLabel(who.key).text}
	<h2 class="m-0 text-lg [overflow-wrap:anywhere]" data-testid="answer">
		{who.role === null ? name : `The role ${name}`}
		{claimWords(question.relation, true)}
		{truncated ? 'at least ' : ''}{found.length === 0 ? `no ${kind}` : plural(found.length, kind)}
	</h2>
	{#if truncated}
		<p class="text-muted-foreground m-0">
			The store reached its limit or ran out of time, so there may be more.
		</p>
	{/if}
	{#if found.length > 0}
		<Table.Root class="max-w-4xl text-sm" aria-label="What they can do it to">
			<Table.Header>
				<Table.Row class="hover:bg-transparent">
					<Table.Head>{capitalised(kind)}</Table.Head>
					<Table.Head class="w-16"><span class="sr-only">Why</span></Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each shown as { object, place } (object)}
					{@const href = accessHref(null, place.kind, place.id)}
					<Table.Row class="hover:bg-transparent">
						<Table.Cell class="whitespace-normal [overflow-wrap:anywhere]">
							{#if href}<Link class={TEXT_LINK} {href}
								>{levelName(place)}</Link
							>{:else}{levelName(place)}{/if}
						</Table.Cell>
						<Table.Cell class="text-right">
							<Link
								class={TEXT_LINK}
								aria-label="Why {levelName(place)}"
								href={askHref({
									ask: 'why',
									user: question.user,
									relation: question.relation,
									object,
								})}
							>
								Why
							</Link>
						</Table.Cell>
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
		{#if found.length > shown.length}
			<div>
				<Button variant="secondary" size="sm" onclick={() => (all = true)}>
					Show all {found.length}
				</Button>
			</div>
		{/if}
	{/if}
	{#if who.role === null}
		<div class="flex flex-wrap items-center gap-x-4 gap-y-1.5">
			<Link class={TEXT_LINK} href={personHref(who.key)}>Everything {name} holds</Link>
		</div>
	{/if}
{/if}
