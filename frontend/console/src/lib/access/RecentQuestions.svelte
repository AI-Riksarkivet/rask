<script lang="ts">
	// The questions asked lately in this browser, each a link that asks it again.
	import { History } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import * as Popover from '@ui-kit/core/popover';
	import Link from '#lib/Link.svelte';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { questionWords } from './asked-words.ts';
	import { principalKey } from './principal.ts';
	import { askHref, questionQuery, type Question } from './question.ts';

	let { questions, onclear }: { questions: readonly Question[]; onclear: () => void } = $props();

	let open = $state(false);

	const inWords = (question: Question): string =>
		questionWords(
			question,
			question.ask === 'who' ? '' : principalLabel(principalKey(question.user)).text,
		);
</script>

<Popover.Root bind:open>
	<Popover.Trigger>
		{#snippet child({ props }: { props: Record<string, unknown> })}
			<Button size="sm" variant="ghost" type="button" {...props}>
				<History aria-hidden="true" /> Asked lately
			</Button>
		{/snippet}
	</Popover.Trigger>
	<Popover.Content align="end" class="w-96 max-w-[calc(100vw-2rem)] p-3 text-sm">
		<ul class="m-0 flex max-h-80 list-none flex-col gap-1.5 overflow-y-auto p-0">
			{#each questions as question (questionQuery(question))}
				<li class="[overflow-wrap:anywhere]">
					<Link
						class="hover:text-foreground underline underline-offset-2"
						href={askHref(question)}
						onclick={() => (open = false)}
					>
						{inWords(question)}
					</Link>
				</li>
			{/each}
		</ul>
		<Button
			variant="secondary"
			size="xs"
			class="mt-3"
			onclick={() => {
				open = false;
				onclear();
			}}
		>
			Forget these
		</Button>
	</Popover.Content>
</Popover.Root>
