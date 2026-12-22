<script lang="ts">
	// A query's answer. A "why" query has a verdict, which can be copied as a `.fga.yaml` test, and a
	// derivation; "what can" and "who can" have only a result line, in `chain`.
	import * as Alert from '@ui-kit/core/alert';
	import * as CodeBlock from '@ui-kit/core/code-block';
	import { CircleCheck, CircleX } from '@lucide/svelte';
	import { assertionName, toFgaYaml } from './assertion';
	import type { Tuple } from '../access';

	type Props = {
		verdict: { allowed: boolean; user: string; relation: string; object: string } | null;
		chain: readonly string[];
		/** The stored tuples the verdict rests on, copied into the test. */
		supportingTuples: readonly Tuple[];
	};

	let { verdict, chain, supportingTuples }: Props = $props();

	const assertionYaml = $derived.by(() => {
		if (!verdict) return '';
		const a = {
			user: verdict.user,
			object: verdict.object,
			relation: verdict.relation,
			allowed: verdict.allowed,
		};
		return toFgaYaml(assertionName(a), [a], supportingTuples);
	});
</script>

{#if verdict}
	<Alert.Root variant={verdict.allowed ? 'success' : 'destructive'} role="status">
		{#if verdict.allowed}
			<CircleCheck aria-hidden="true" />
			<Alert.Title class="text-lg tracking-wide">ALLOWED</Alert.Title>
		{:else}
			<CircleX aria-hidden="true" />
			<Alert.Title class="text-lg tracking-wide">DENIED</Alert.Title>
		{/if}
		<Alert.Description class="flex flex-col gap-1">
			<span class="text-muted-foreground font-mono text-[0.8125rem]">
				({verdict.user}, {verdict.relation}, {verdict.object})
			</span>
			{#if chain.length === 0}
				<span class="text-muted-foreground text-[0.8125rem]">
					{verdict.allowed
						? 'Allowed, but the store returned no derivation — the grant is direct.'
						: 'Denied, and nothing in the model derives it.'}
				</span>
			{/if}
		</Alert.Description>
	</Alert.Root>

	<section class="flex flex-col gap-1.5">
		<p class="text-muted-foreground text-[0.8125rem]">
			This verdict is true <em>now</em>. Paste into
			<span class="font-mono">model.fga.yaml</span> and CI enforces it on every change.
		</p>
		<!-- Plain text, no highlighter: a highlighter would bring runtime code the strict CSP refuses. -->
		<CodeBlock.Root size="sm">
			<CodeBlock.Header>
				<CodeBlock.Title>Commit as a test</CodeBlock.Title>
				<CodeBlock.Actions>
					<CodeBlock.CopyButton value={assertionYaml} label="the test as .fga.yaml" />
				</CodeBlock.Actions>
			</CodeBlock.Header>
			<CodeBlock.Content code={assertionYaml} aria-label="The verdict as an .fga.yaml test" />
		</CodeBlock.Root>
	</section>
{/if}

{#if chain.length}
	<section class="flex flex-col gap-1">
		<h3 class="text-muted-foreground text-[0.6875rem] tracking-wider uppercase">
			{verdict ? 'Derivation' : 'Result'}
		</h3>
		<ol class="flex flex-col gap-0.5">
			{#each chain as step, i (step)}
				<li class="flex gap-1.5 font-mono text-[0.8125rem]">
					{#if verdict}<span class="text-muted-foreground tabular-nums">{i + 1}.</span>{/if}
					<span class={step.includes('EXCLUDED') ? 'text-destructive-ink' : ''}>{step}</span>
				</li>
			{/each}
		</ol>
	</section>
{/if}
