<script lang="ts">
	// A column's type in a few words, which open the whole of it where that says more.
	import * as Popover from '@ui-kit/core/popover';
	import { shortType, wholeType, type SchemaField } from './type-name.ts';

	let { field }: { field: SchemaField } = $props();

	const short = $derived(shortType(field));
	const whole = $derived(wholeType(field));
</script>

{#if whole === short}
	<span class="font-mono text-xs">{short}</span>
{:else}
	<Popover.Root>
		<Popover.Trigger
			class="hover:text-foreground focus-visible:outline-ring rounded-2xs font-mono text-xs underline decoration-dotted underline-offset-4 focus-visible:outline-2"
			>{short}</Popover.Trigger
		>
		<Popover.Content
			role="dialog"
			aria-label="The type of {field.name}"
			align="start"
			class="max-h-80 w-auto max-w-lg overflow-auto p-3"
		>
			<pre class="font-mono text-xs" data-testid="whole-type">{whole}</pre>
		</Popover.Content>
	</Popover.Root>
{/if}
