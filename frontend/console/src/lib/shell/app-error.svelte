<script lang="ts">
	// A page that cannot be shown: what happened, and the way on.
	import { TriangleAlert } from '@lucide/svelte';
	import { buttonVariants } from '@ui-kit/core/button';
	import * as Empty from '@ui-kit/core/empty';

	type Props = {
		/** What happened, in words. */
		heading: string;
		message?: string | undefined;
		/** The HTTP status, where there is one. */
		status?: number;
		action?: { label: string; href: string };
	};

	let { heading, message, status, action = { label: 'Back to home', href: '/' } }: Props = $props();
</script>

<Empty.Root class="min-h-full">
	<Empty.Header class="max-w-md">
		<Empty.Media variant="icon" tone="destructive"><TriangleAlert /></Empty.Media>
		<Empty.Title><h1 class="text-xl">{heading}</h1></Empty.Title>
		{#if message}<Empty.Description>{message}</Empty.Description>{/if}
		{#if status !== undefined}
			<Empty.Description class="text-xs tabular-nums">HTTP {status}</Empty.Description>
		{/if}
	</Empty.Header>
	<Empty.Content>
		<a href={action.href} class={buttonVariants({ variant: 'secondary', size: 'sm' })}
			>{action.label}</a
		>
	</Empty.Content>
</Empty.Root>
