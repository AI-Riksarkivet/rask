<script lang="ts">
	// A project's Access (ADR 0236): who holds which rung on the project itself — `describer` and
	// `modifier` reach every warehouse of the project, `decider` lets a service ask the decision door
	// about its objects — each grant listed where it is held, and, for a person or role the reader picks,
	// whether they hold an action and why. Every warehouse, namespace and table has its own Access too.
	import { ShieldCheck } from '@lucide/svelte';
	import { page } from '$app/state';
	import { GrantsPanel } from '#lib/access/grants-panel/index.ts';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';

	const project = $derived(page.params.project ?? '');
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES.access} · {project} · rask</title></svelte:head>

<div class="mx-auto flex w-full max-w-[960px] flex-col gap-4 px-5 pt-10 pb-10">
	<header class="flex items-center gap-2">
		<ShieldCheck class="text-muted-foreground size-4" aria-hidden="true" />
		<h1 class="text-xl font-semibold">{PROJECT_PAGE_NAMES.access}</h1>
	</header>
	<p class="text-muted-foreground text-sm">
		Who holds which rung on project <span class="font-mono">{project}</span>. Each warehouse,
		namespace and table lists its own on its page.
	</p>
	{#key project}
		<GrantsPanel kind="project" id={project} />
	{/key}
</div>
