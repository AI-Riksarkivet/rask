<script lang="ts">
	// Asks the tuple store, across every project, who can do what and why, and without a question draws its grants. The
	// question stands in the address, so a link asks it again.
	import * as ToggleGroup from '@ui-kit/core/toggle-group';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import Link from '#lib/Link.svelte';
	import { controlTick, liveRead } from '#lib/live/tick.svelte.ts';
	import { fetchAccessModel } from '#lib/remote/access.api.ts';
	import { fetchWhat, fetchWho, fetchWhy } from './answer.api.ts';
	import GrantGraph from './GrantGraph.svelte';
	import { clearHistory, loadHistory, recordQuestion } from './history.ts';
	import ModelGraph from './ModelGraph.svelte';
	import QueryBar from './QueryBar.svelte';
	import { askHref, questionIn, questionQuery, type Question } from './question.ts';
	import RecentQuestions from './RecentQuestions.svelte';
	import WhatAnswer from './WhatAnswer.svelte';
	import WhoAnswer from './WhoAnswer.svelte';
	import WhyAnswer from './WhyAnswer.svelte';

	const modelRead = fetchAccessModel();
	const dsl = $derived(modelRead.current?.ok ? modelRead.current.data.dsl : null);

	const question = $derived(questionIn(page.url.searchParams));
	const asked = $derived(question === null ? '' : questionQuery(question));
	let recent = $state.raw(loadHistory());
	let view = $state<'grants' | 'model'>('grants');

	function readAgain(): void {
		if (question?.ask === 'why') {
			const { ask: _why, ...parts } = question;
			void fetchWhy(parts).refresh();
		} else if (question?.ask === 'who') {
			const { ask: _who, ...parts } = question;
			void fetchWho(parts).refresh();
		} else if (question?.ask === 'what') {
			const { ask: _what, ...parts } = question;
			void fetchWhat(parts).refresh();
		}
	}
	liveRead(controlTick, readAgain);

	function ask(next: Question): void {
		recent = recordQuestion(next);
		if (questionQuery(next) === asked) readAgain();
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- a query on the current page
		else void goto(askHref(next), { reset: false });
	}
</script>

<div class="flex flex-col gap-5 text-sm">
	<QueryBar {dsl} onask={ask}>
		{#if recent.length > 0}
			<RecentQuestions questions={recent} onclear={() => (recent = clearHistory())} />
		{/if}
	</QueryBar>
	{#if question !== null}
		<section class="flex flex-col gap-4" aria-label="The answer" aria-live="polite">
			{#key asked}
				{#if question.ask === 'why'}
					<WhyAnswer {question} />
				{:else if question.ask === 'who'}
					<WhoAnswer {question} />
				{:else}
					<WhatAnswer {question} />
				{/if}
			{/key}
			<div>
				<Link class="hover:text-foreground underline underline-offset-2" href="?tab=explorer">
					Back to the graph
				</Link>
			</div>
		</section>
	{:else}
		<section class="border-border flex flex-col gap-3 border-t pt-4" aria-label="The graph">
			<ToggleGroup.Root
				label="What to draw"
				bind:value={() => view, (next) => (view = next === 'model' ? 'model' : 'grants')}
			>
				<ToggleGroup.Item value="grants">Grants</ToggleGroup.Item>
				<ToggleGroup.Item value="model">The model</ToggleGroup.Item>
			</ToggleGroup.Root>
			{#if view === 'model'}<ModelGraph />{:else}<GrantGraph />{/if}
		</section>
	{/if}
</div>
