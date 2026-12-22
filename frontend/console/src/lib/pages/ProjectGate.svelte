<script lang="ts">
	// Draws `children` once the project is read, and says in their place why the reader does not see it. Another project
	// gets children of its own, so no half-written form goes along to it.
	import type { Snippet } from 'svelte';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import type { ProjectSummary } from '#lib/catalog.ts';
	import { fetchProject } from '#lib/remote/warehouses.api.ts';

	let {
		project,
		header,
		children,
	}: {
		project: string;
		/** Drawn from the start, with `null` while there is no project to show. */
		header?: Snippet<[ProjectSummary | null]>;
		children: Snippet<[ProjectSummary]>;
	} = $props();

	const read = $derived(fetchProject(project));
	const answer = $derived(read.current);
	const hidden = $derived(answer?.ok === false && [403, 404].includes(answer.status));

	let last: { project: string; detail: ProjectSummary } | null = null;
	/** The project as last read. A later read that gets no answer changes nothing, because the page may hold what the
	 *  reader has typed. */
	const detail = $derived.by(() => {
		if (answer?.ok) last = { project, detail: answer.data };
		return last?.project === project && !hidden ? last.detail : null;
	});
</script>

{@render header?.(detail)}
{#if detail !== null}
	{#key project}
		{@render children(detail)}
	{/key}
{:else if answer === undefined || answer.ok}
	<Spinner label="Reading the project…" showLabel />
{:else if answer.status === 401}
	<Alert.Root variant="warning" size="sm" class="text-sm">
		<Alert.Title>
			You are signed out. <a
				class="underline"
				href={resolve(`auth/login?redirect=${encodeURIComponent(page.url.pathname)}`)}>Sign in</a
			> to see this project.
		</Alert.Title>
	</Alert.Root>
{:else if hidden}
	<!-- The same words for both, so that they do not tell that the project exists. -->
	<Empty.Root size="sm" align="start" data-testid="project-not-visible">
		<Empty.Title>
			No project <code class="font-mono">{project}</code> that you can see: it does not exist, or you
			hold no grant on it.
		</Empty.Title>
	</Empty.Root>
{:else}
	<!-- Status 0 means that nothing answered, so there is no HTTP status to print. -->
	<Alert.Root variant="destructive" size="sm" class="text-sm">
		<Alert.Title
			>The catalog could not be reached{answer.status === 0
				? ''
				: ` (HTTP ${answer.status})`}.</Alert.Title
		>
	</Alert.Root>
{/if}
