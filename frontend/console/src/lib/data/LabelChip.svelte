<script lang="ts">
	// One label as a chip, `name` or `name=value`. Pressing it says who set the label and when.
	import { badgeVariants } from '@ui-kit/core/badge';
	import * as Popover from '@ui-kit/core/popover';
	import { cn, formatZoned } from '@ui-kit/core/utils';
	import { Subject } from '#lib/access/identity/index.ts';
	import { labelChip, type LabelAttachment } from './labels.ts';

	let {
		name,
		value,
		attachment,
	}: { name: string; value: string | null; attachment: LabelAttachment | undefined } = $props();

	const text = $derived(labelChip(name, value));
</script>

<Popover.Root>
	<Popover.Trigger
		data-slot="badge"
		class={cn(
			badgeVariants({ variant: 'outline' }),
			'hover:bg-accent cursor-pointer font-mono tracking-normal normal-case',
		)}>{text}</Popover.Trigger
	>
	<!-- Bits UI sets `aria-haspopup="dialog"` on the trigger but no role on the content. -->
	<Popover.Content
		class="w-auto max-w-[calc(100vw-2rem)] px-3 py-2 text-[0.8125rem]"
		align="start"
		role="dialog"
		aria-label="Label {text}"
	>
		{#if attachment}
			<p>Set by <Subject value={attachment.set_by} fallback="nobody on record" /></p>
			<p class="text-muted-foreground">
				<time datetime={attachment.set_at}>{formatZoned(attachment.set_at)}</time>
			</p>
		{:else}
			<p>The catalog did not say who set it.</p>
		{/if}
	</Popover.Content>
</Popover.Root>
