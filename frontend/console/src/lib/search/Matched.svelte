<script lang="ts">
	// A text with the part that a search found in bold.
	let { text, match }: { text: string; match: string } = $props();

	const at = $derived(match === '' ? -1 : text.toLowerCase().indexOf(match.toLowerCase()));
	const end = $derived(at + match.length);
	const look = 'bg-transparent font-semibold text-inherit';
</script>

{#if at < 0}{text}{:else}
	{text.slice(0, at)}<mark class={look}>{text.slice(at, end)}</mark>{text.slice(end)}
{/if}
