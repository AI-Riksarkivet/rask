<script lang="ts">
	// What a page says when its sign-in has ended and could not be renewed: nothing more can be read or saved, what
	// was typed is still there, and signing in again is the person's choice. `floating` sets it above the page; in a
	// modal it sits in the modal's own flow, first, where the modal's keyboard trap still reaches it. Only one copy is
	// `announced`: the modal's is a named group, reached by the keyboard but not said a second time.
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import { cn } from '@riksarkivet/ui/utils';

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
