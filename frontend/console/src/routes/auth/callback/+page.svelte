<script lang="ts">
	// The issuer sends the browser back here. The page completes the sign-in and opens the page first asked for.
	import { onMount } from 'svelte';
	import { resolve } from '$app/paths';
	import { goto } from '$app/navigation';
	import * as Alert from '@ui-kit/core/alert';
	import { Spinner } from '@ui-kit/core/spinner';
	import { completeLogin } from '#lib/auth.svelte.ts';

	let failure = $state<string | null>(null);

	onMount(async () => {
		try {
			const returnTo = await completeLogin();
			// eslint-disable-next-line svelte/no-navigation-without-resolve -- a return path read from the OIDC state, already a resolved pathname
			await goto(returnTo, { replace: true, refreshAll: true });
		} catch (err) {
			failure = err instanceof Error ? err.message : String(err);
		}
	});
</script>

<svelte:head><title>Signing in · rask</title></svelte:head>

<main class="flex flex-col items-start gap-2 p-8 text-sm">
	{#if failure}
		<Alert.Root variant="destructive">
			<Alert.Title>Sign-in did not complete: {failure}</Alert.Title>
		</Alert.Root>
		<a class="underline" href={resolve('/auth/login')}>Try again</a>
	{:else}
		<Spinner label="Signing in…" showLabel />
	{/if}
</main>
