<script lang="ts">
	// Says that the sign-in has ended and offers to sign in again. When a modal is open there are two copies; only one may
	// be `announced`, or a screen reader says it twice.
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { cn } from '@ui-kit/core/utils';

	let {
		onsignin,
		floating = false,
		announced = true,
	}: { onsignin: () => void; floating?: boolean; announced?: boolean } = $props();
</script>

<Alert.Root
	live="assertive"
	role={announced ? undefined : 'group'}
	aria-label={announced ? undefined : 'Your sign-in has ended'}
	variant="warning"
	data-testid="session-ended"
	class={cn(
		floating &&
			'shadow-float pointer-events-auto fixed bottom-4 left-1/2 z-[60] w-[min(40rem,calc(100%-2rem))] -translate-x-1/2 bg-[color-mix(in_oklab,var(--warning)_16%,var(--popover))]',
	)}
>
	<Alert.Title>Your sign-in has ended</Alert.Title>
	<Alert.Description class="flex flex-wrap items-center gap-3">
		<p class="min-w-0 flex-1">
			Nothing more can be read or saved from this page. What you typed is still here: copy anything
			you want to keep, then sign in again.
		</p>
		<Button size="sm" onclick={onsignin}>Sign in again</Button>
	</Alert.Description>
</Alert.Root>
