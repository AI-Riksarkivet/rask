<script lang="ts">
	// Whether someone may do something, and through which of their grants.
	import { CircleCheck, CircleX } from '@lucide/svelte';
	import * as CodeBlock from '@ui-kit/core/code-block';
	import { Spinner } from '@ui-kit/core/spinner';
	import Fold from '#lib/Fold.svelte';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { accessHref } from '#lib/scope.ts';
	import { fetchWhy, type Why } from './answer.api.ts';
	import AnswerFailed from './AnswerFailed.svelte';
	import { claimWords, kindWords } from './asked-words.ts';
	import { assertionName, toFgaYaml } from './assertion';
	import { levelName } from './levels.ts';
	import { storeSubject } from './principal.ts';
	import { askHref, graphHref, personHref, type Question } from './question.ts';
	import Reasons from './Reasons.svelte';

	let { question }: { question: Extract<Question, { ask: 'why' }> } = $props();

	const read = $derived(
		fetchWhy({ user: question.user, relation: question.relation, object: question.object }),
	);
	const answer = $derived(read.current);

	/** The answer as a test of the model, or `null` where the grants read do not lead to it. */
	const yamlOf = ({ who, relation, object, allowed, proof }: Why): string | null => {
		if (proof === null) return null;
		const user = who.role === null ? storeSubject(who.key) : who.key;
		const verdict = { user, relation, object, allowed };
		return toFgaYaml(assertionName(verdict), [verdict], proof);
	};
</script>

{#if answer === undefined}
	<Spinner label="Asking the catalog…" showLabel />
{:else if !answer.ok}
	<AnswerFailed failure={answer} onretry={() => void read.refresh()} />
{:else}
	{@const why = answer.data}
	{@const { key, role } = why.who}
	{@const name = role ?? principalLabel(key).text}
	{@const kind = kindWords(why.place.kind)}
	{@const href = accessHref(null, why.place.kind, why.place.id)}
	{@const yaml = yamlOf(why)}
	<div class="flex items-start gap-2.5">
		{#if why.allowed}
			<CircleCheck class="text-success mt-1 shrink-0" size={20} aria-label="Yes" />
		{:else}
			<CircleX class="text-destructive mt-1 shrink-0" size={20} aria-label="No" />
		{/if}
		<h2 class="m-0 text-lg [overflow-wrap:anywhere]" data-testid="answer">
			{role === null ? name : `The role ${role}`}
			{claimWords(why.relation, why.allowed)}
			{kind}
			{#if href}<Link class={TEXT_LINK} {href}
				>{levelName(why.place)}</Link
			>{:else}{levelName(why.place)}{/if}
		</h2>
	</div>
	{#if why.facts === null}
		<p class="m-0">The grants behind this could not be read: {why.unread}.</p>
	{:else}
		<div class="flex flex-col gap-5">
			<Reasons
				person={{ key, name }}
				basis={why.basis}
				facts={why.facts}
				{kind}
				allowed={why.allowed}
			/>
		</div>
		{#if why.partial}
			<p class="text-muted-foreground m-0">
				An object on the way holds more grants than were read, so one that counts may be missing.
			</p>
		{/if}
	{/if}
	<div class="flex flex-wrap items-center gap-x-4 gap-y-1.5">
		<Link
			class={TEXT_LINK}
			href={askHref({ ask: 'who', relation: why.relation, object: question.object })}
		>
			Who else {claimWords(why.relation, true)} this {kind}
		</Link>
		{#if role === null}
			<Link class={TEXT_LINK} href={personHref(key)}>Everything {name} holds</Link>
		{/if}
		<Link class={TEXT_LINK} href={graphHref(why.object)}>The grants around this {kind}</Link>
	</div>
	{#if yaml !== null}
		<Fold label="Keep this answer as a test of the authorization model">
			<div class="flex max-w-3xl flex-col gap-1.5 pt-2 pl-[1.125rem]">
				<p class="text-muted-foreground m-0">
					In <span class="font-mono">model.fga.yaml</span> it fails when a change to the model gives another
					answer.
				</p>
				<!-- Plain text, no highlighter: a highlighter would bring runtime code the strict CSP refuses. -->
				<CodeBlock.Root size="sm">
					<CodeBlock.Header>
						<CodeBlock.Title>model.fga.yaml</CodeBlock.Title>
						<CodeBlock.Actions>
							<CodeBlock.CopyButton value={yaml} label="the test as .fga.yaml" />
						</CodeBlock.Actions>
					</CodeBlock.Header>
					<CodeBlock.Content code={yaml} aria-label="The answer as an .fga.yaml test" />
				</CodeBlock.Root>
			</div>
		</Fold>
	{/if}
{/if}
