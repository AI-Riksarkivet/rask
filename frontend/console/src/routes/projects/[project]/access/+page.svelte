<script lang="ts">
	// The grants on a project, which reach everything in it.
	import { ShieldCheck } from '@lucide/svelte';
	import { page } from '$app/state';
	import { GrantsPanel } from '#lib/access/grants-panel/index.ts';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.access} · {project} · rask</title></svelte:head>

<div class="flex w-full flex-col gap-4 px-6 py-6">
	<header class="flex items-center gap-2">
		<ShieldCheck class="text-muted-foreground size-4" aria-hidden="true" />
		<h1 class="text-xl">{PROJECT_PAGE_NAMES.access}</h1>
	</header>
	<p class="text-muted-foreground max-w-[78ch] text-sm">
		Who holds which access level on project <span class="font-mono">{project}</span>. Each
		warehouse, namespace and table lists its own on its page.
	</p>
	{#key project}
		<GrantsPanel kind="project" id={project} />
	{/key}
</div>
