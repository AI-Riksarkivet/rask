<script lang="ts">
	// The issuer sends the browser back here. The page completes the sign-in and opens the page first asked for.
	import { onMount } from 'svelte';
	import { resolve } from '$app/paths';
	import { goto } from '$app/navigation';
	import { Spinner } from '@ui-kit/core/spinner';
	import { completeLogin } from '#lib/auth.svelte.ts';
	import { AppError } from '#lib/shell/index.ts';

	let failed = $state<{ reason: string; again: string } | null>(null);

	onMount(async () => {
		const signIn = await completeLogin();
		if (signIn.ok) {
			// eslint-disable-next-line svelte/no-navigation-without-resolve -- a return path read from the OIDC state, already a resolved pathname
			await goto(signIn.returnTo, { replace: true, refreshAll: true });
			return;
		}
		failed = {
			reason: signIn.reason,
			again: resolve(`auth/login?redirect=${encodeURIComponent(signIn.returnTo)}`),
		};
	});
</script>

<svelte:head><title>Signing in · rask</title></svelte:head>

{#if failed}
	<AppError
		heading="Sign-in did not complete"
		message={failed.reason}
		action={{ label: 'Try again', href: failed.again }}
	/>
{:else}
	<Spinner class="m-auto" label="Signing in…" showLabel />
{/if}
