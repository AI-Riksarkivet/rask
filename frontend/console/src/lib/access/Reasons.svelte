<script lang="ts">
	// What an answer rests on, in one sentence where no grant gives it by itself, and the grants that count.
	import type { Basis } from './answer.api.ts';
	import OneWay from './OneWay.svelte';
	import { pathOf, reasonWords } from './way-words.ts';
	import type { AccessFacts } from './ways.ts';

	let {
		person,
		basis,
		facts,
		kind,
		allowed = true,
	}: {
		person: { key: string; name: string };
		basis: Basis;
		facts: AccessFacts;
		/** The object's kind in words. */
		kind: string;
		allowed?: boolean;
	} = $props();

	/** More drawn paths than this no longer read as one answer. */
	const DRAWN = 3;

	const lead = $derived.by((): string | null => {
		if (!allowed)
			return basis.ways.length === 0
				? 'Nothing that is granted on it, or on what contains it, reaches them.'
				: 'What they hold does not give it:';
		switch (basis.by) {
			case 'alone':
				return null;
			case 'together':
				return 'No single grant gives this. What they hold together does:';
			case 'inside':
				return `A grant on something in the ${kind} lets them see it. None on the ${kind} itself, or on what contains it, does.`;
			case 'unfound':
				return 'No grant that gives it was found on it, or on what contains it.';
			case 'unknown':
				return basis.ways.length === 0
					? 'What gives it could not be asked.'
					: 'These grants reach them. Which of them gives it could not be asked.';
		}
	});
</script>

{#if lead}<p class="m-0">{lead}</p>{/if}
{#each basis.ways as way, i (way.grant)}
	<OneWay
		text={reasonWords(person, null, way, facts)}
		grant={way.grant}
		steps={basis.by === 'alone' && i < DRAWN ? pathOf(person, way, facts) : null}
	/>
{/each}
