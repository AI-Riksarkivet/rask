<script lang="ts">
	import { resolve } from '$app/paths';
	// Sends the browser to the issuer, and afterwards to the path in `redirect`. With `prompt=login` the issuer must ask
	// for the password again, even when it still has a session. With sign-in off this opens the start page.
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { auth, initAuth, login, REAUTHENTICATE } from '#lib/auth.svelte.ts';
	import { Spinner } from '@ui-kit/core/spinner';
	import { sameOriginPath } from '#lib/return-path.ts';

	onMount(async () => {
		await initAuth();
		if (!auth.enabled) {
			await goto(resolve('/'), { replace: true });
			return;
		}
		const target = page.url.searchParams.get('redirect') ?? '/';
		const reauthenticate = page.url.searchParams.get(REAUTHENTICATE.param) === REAUTHENTICATE.value;
		await login(sameOriginPath(target), { reauthenticate });
	});
</script>

<svelte:head><title>Sign in · rask</title></svelte:head>

<main class="p-8"><Spinner label="Redirecting to sign in…" showLabel /></main>
