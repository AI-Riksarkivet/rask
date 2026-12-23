<script lang="ts">
	// The pages of a list that is no table. Draws nothing where one page holds it all.
	import { ChevronLeft, ChevronRight } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';

	let {
		page,
		pages,
		onturn,
	}: {
		/** From 0. */
		page: number;
		pages: number;
		onturn: (page: number) => void;
	} = $props();
</script>

{#if pages > 1}
	<nav class="flex items-center justify-end gap-2 text-sm" aria-label="Pages">
		<span class="text-muted-foreground tabular-nums">Page {page + 1} of {pages}</span>
		<Button
			variant="secondary"
			size="icon-sm"
			aria-label="Previous page"
			disabled={page === 0}
			onclick={() => onturn(page - 1)}><ChevronLeft aria-hidden="true" /></Button
		>
		<Button
			variant="secondary"
			size="icon-sm"
			aria-label="Next page"
			disabled={page >= pages - 1}
			onclick={() => onturn(page + 1)}><ChevronRight aria-hidden="true" /></Button
		>
	</nav>
{/if}
