<script lang="ts">
	// The inspector's answer: the verdict of a "why" query, its export as a committable `.fga.yaml`
	// test, and the derivation (or the result of a "what can" / "who can" query) hop by hop.
	import * as Alert from '@riksarkivet/ui/alert';
	import * as CodeBlock from '@riksarkivet/ui/code-block';
	import { CircleCheck, CircleX } from '@lucide/svelte';
	import { assertionName, toFgaYaml } from './assertion';
	import type { Tuple } from '../access';

	type Props = {
		verdict: { allowed: boolean; user: string; relation: string; object: string } | null;
		/** The derivation, already flattened to words by the explorer — rendered here as the chain. */
		chain: readonly string[];
		/** The stored tuples the current verdict rests on — exported WITH the assertion so the pasted
		 *  test is self-contained. See `toFgaYaml`: `fga model test` never reads the live store. */
		supportingTuples: readonly Tuple[];
	};

	let { verdict, chain, supportingTuples }: Props = $props();

	/**
	 * The verdict, rendered as a committable `.fga.yaml` test.
	 *
	 * Distinguishing a check RUN (a fact about this cluster now) from one COMMITTED (a fact CI enforces)
	 * is the whole point — they are not the same claim, and only the second survives the next deploy.
	 */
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

<!-- The result summary is OUTSIDE the verdict block on purpose. Only "why" produces a verdict;
     "what can" and "who can" produce an answer with no boolean attached, and rendering their
     summary inside `{#if verdict}` would display nothing at all for those two queries. -->
{#if chain.length}
	<section class="flex flex-col gap-1">
		<h3 class="text-muted-foreground text-[0.6875rem] tracking-wider uppercase">
			{verdict ? 'Derivation' : 'Result'}
		</h3>
		<!-- Hop by hop. A permission that resolves through three objects looks identical to a direct
		     grant in a tuple table, and they are not the same thing to revoke. -->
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
