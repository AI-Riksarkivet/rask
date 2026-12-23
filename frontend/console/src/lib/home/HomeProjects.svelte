<script lang="ts">
	// The projects the reader can open, each with what it holds and when it last changed.
	import { Spinner } from '@ui-kit/core/spinner';
	import { resolve } from '$app/paths';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { warehouseOf } from '#lib/api/identifiers.ts';
	import { fetchRecentCommits } from '#lib/data/remote/commits.api.ts';
	import { fetchWarehouseCounts, fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
	import { KIND_ICONS } from '#lib/kind-icons.ts';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import Moment from '#lib/Moment.svelte';
	import { countOf, figure, plural } from '#lib/plural.ts';
	import { warehousesInWords, type ReachableProject } from '#lib/projects.ts';
	import { projectHref } from '#lib/scope.ts';

	let { projects }: { projects: readonly ReachableProject[] } = $props();

	const SHOWN = 10;
	/** Each warehouse is counted by a request of its own. */
	const COUNTED = 20;

	const warehousesRead = fetchWarehouses();
	const commitsRead = fetchRecentCommits(RECENT_WINDOW);
	/** The order is not known yet, and a list that changes its order moves a link from under the pointer. */
	const reading = $derived(
		warehousesRead.current === undefined || commitsRead.current === undefined,
	);

	const projectOf = $derived.by(() => {
		const answer = warehousesRead.current;
		return new Map(answer?.ok ? answer.data.map((w) => [w.id, w.project]) : []);
	});
	/** The newest commit in each project; the commits are newest first. */
	const changed = $derived.by(() => {
		const commits = commitsRead.current;
		const newest = new Map<string, string>();
		for (const { at, tables } of commits?.ok ? commits.data : [])
			for (const table of tables) {
				const project = projectOf.get(warehouseOf(table));
				if (at !== null && project !== undefined && !newest.has(project)) newest.set(project, at);
			}
		return newest;
	});
	const shown = $derived(
		projects
			.toSorted((a, b) =>
				(changed.get(b.project) ?? '').localeCompare(changed.get(a.project) ?? ''),
			)
			.slice(0, SHOWN),
	);
	const counts = $derived(
		new Map(
			[...projectOf]
				.filter(([, project]) => shown.some((p) => p.project === project))
				.slice(0, COUNTED)
				.map(([id]) => [id, fetchWarehouseCounts({ warehouse: id })]),
		),
	);

	/** `1 warehouse, 13 tables`, as far as it was read. */
	function holds({ project, warehouses }: ReachableProject): string {
		if (warehouses === null) return '';
		const words = warehousesInWords(warehouses);
		if (warehouses === 0) return words;
		const answers = [...projectOf]
			.filter(([, of]) => of === project)
			.map(([id]) => counts.get(id)?.current);
		const read = answers.flatMap((answer) => (answer?.ok ? [answer.data.tables] : []));
		const tables = read.reduce((all, n) => all + n, 0);
		if (read.length === warehouses) return `${words}, ${countOf(tables, 'table')}`;
		return tables === 0 ? words : `${words}, at least ${plural(tables, 'table')}`;
	}
</script>

<nav aria-labelledby="projects-heading" data-testid="home-projects">
	<div class="mb-2 flex items-baseline justify-between gap-4">
		<h2 id="projects-heading" class="text-base">Your projects</h2>
		<Link class={['text-muted-foreground text-sm', TEXT_LINK]} href={resolve('/projects')}
			>All {projects.length > SHOWN ? figure(projects.length) : ''} projects</Link
		>
	</div>
	{#if reading}
		<Spinner label="Reading when each project changed…" showLabel />
	{:else}
		<ul class="m-0 list-none p-0 text-sm">
			{#each shown as p (p.project)}
				{@const at = changed.get(p.project)}
				<li class="border-border/50 flex items-center gap-3 border-b py-2">
					<KIND_ICONS.project size={14} class="text-muted-foreground shrink-0" aria-hidden="true" />
					<Link
						class="min-w-0 font-medium [overflow-wrap:anywhere] underline underline-offset-2"
						href={projectHref(p.project)}>{p.project}</Link
					>
					<span class="text-muted-foreground min-w-0 flex-1">{holds(p)}</span>
					{#if at}
						<span class="text-muted-foreground shrink-0">Changed <Moment {at} /></span>
					{/if}
				</li>
			{/each}
		</ul>
	{/if}
</nav>
