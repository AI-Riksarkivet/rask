<script lang="ts">
	// The commit log's run column: the job that wrote one version, read when its row is on screen. The
	// log's table renders only the page it shows, so a 1000-version log asks the catalog for the runs of
	// the rows a person sees, a page at a time, never for every version it read. The read is the one the
	// selected commit's panel holds, so opening a row asks nothing again.
	import { fetchVersionProvenance } from './remote/catalog.api.ts';

	let { table, version }: { table: string; version: number } = $props();

	const read = $derived(fetchVersionProvenance({ table, version }));
	const answer = $derived(read.current);
	const run = $derived(answer?.ok ? answer.data : null);
	const title = $derived(
		run === null
			? undefined
			: [run.job_namespace, run.author ? `by ${run.author}` : null].filter(Boolean).join(' · ') ||
					undefined,
	);
</script>

<span
	class="text-xs {run?.job ? 'font-mono' : 'text-muted-foreground'}"
	{title}
	data-testid="run-job">{answer === undefined ? '…' : (run?.job ?? '—')}</span
>
