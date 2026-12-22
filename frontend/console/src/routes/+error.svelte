<script lang="ts">
	import { page } from '$app/state';
	import { AppError } from '#lib/shell/index.ts';

	/** Used when the error has no title of its own. */
	function headingFor(status: number): string {
		if (status === 403) return 'You don’t have access to this page';
		if (status === 404) return 'Page not found';
		if (status === 503) return 'The console is unavailable';
		return 'Something went wrong';
	}

	const heading = $derived(page.error?.title ?? headingFor(page.status));
</script>

<!-- Without this the tab keeps the title of the page before. -->
<svelte:head><title>{heading} · rask</title></svelte:head>

<AppError status={page.status} {heading} message={page.error?.message} />
