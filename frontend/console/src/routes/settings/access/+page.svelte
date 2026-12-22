<script lang="ts">
	// The page around the access explorer, which covers every project.
	import { ShieldCheck } from '@lucide/svelte';
	import Explorer from '#lib/access/Explorer.svelte';
</script>

<svelte:head><title>Users &amp; roles · rask</title></svelte:head>

<div class="flex w-full flex-col gap-3 px-6 py-6">
	<header class="flex items-baseline gap-2.5">
		<ShieldCheck size={16} />
		<h1 class="text-xl">Users &amp; roles</h1>
		<span class="text-muted-foreground text-[0.8125rem]">
			the live authorization graph — ask what a subject can reach, who holds a permission, or why
			they hold it
		</span>
	</header>

	<Explorer />
</div>
