<script lang="ts">
	// A project's three lists. The strip that moves between them is drawn here, so it stays on the page and keeps the
	// keyboard.
	import type { Snippet } from 'svelte';
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { PROJECT_PAGE_NAMES } from '#lib/catalog-trail.ts';
	import DetailTabs from '#lib/data/DetailTabs.svelte';
	import { KIND_ICONS } from '#lib/kind-icons.ts';
	import PageHead from '#lib/PageHead.svelte';
	import { PROJECT_LISTS, PROJECT_ROUTES, projectHref } from '#lib/scope.ts';

	let { children }: { children: Snippet } = $props();

	const KINDS = { warehouses: 'warehouse', namespaces: 'namespace', tables: 'table' } as const;

	const project = $derived(page.params.project ?? '');
	const list = $derived(
		PROJECT_LISTS.find((name) => PROJECT_ROUTES[name] === page.route.id) ?? 'warehouses',
	);

	function open(tab: string): void {
		const next = PROJECT_LISTS.find((name) => name === tab);
		if (next === undefined) return;
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
		void goto(projectHref(project, next), { replace: true, reset: false });
	}
</script>

<svelte:head><title>{PROJECT_PAGE_NAMES[list]} · {project} · rask</title></svelte:head>

<div class="min-w-0 px-6 py-6">
	<PageHead class="mb-4" icon={KIND_ICONS[KINDS[list]]} name={PROJECT_PAGE_NAMES[list]} />
	<DetailTabs tabs={[...PROJECT_LISTS]} active={list} onselect={open} />
	{@render children()}
</div>
