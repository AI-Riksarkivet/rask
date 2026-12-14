<script lang="ts">
	// Home's "needs attention": four questions, each answered from a door the catalog already serves and
	// judged there for the reader, and each said as one of four things: nothing to do, how many need
	// it, that the reader may not read it, or that it could not be read and why. A summary the reader
	// cannot read is said, never left out, so an empty list is never mistaken for "all is well".
	//
	//  - maintenance due: the tables a compaction or index optimize is due on that the reader maintains;
	//  - maintenance failed: the last pass of each of the reader's recently changed tables (one tasks read
	//    a table, at most `RECENT_TABLES` of them, so the summary never reads the whole estate);
	//  - trash about to expire: what each warehouse the reader can list keeps in its trash, past
	//    `SOON_DAYS` from its deadline (at most `TRASH_WAREHOUSES` warehouses, the rest said as unread);
	//  - refused events: the events the bus refused, an estate admin's to read.
	import { CircleCheck, TriangleAlert } from '@lucide/svelte';
	import { Badge } from '@riksarkivet/ui/badge';
	import { Spinner } from '@riksarkivet/ui/spinner';
	import type { ApiResult } from '#lib/api/client.ts';
	import { RECENT_WINDOW } from '#lib/api/commit-feed.ts';
	import { failedInWords } from '#lib/projects.ts';
	import { fetchRecentCommits } from '#lib/data/remote/commits.api.ts';
	import { fetchWarehouses, fetchWarehouseTrash } from '#lib/data/remote/warehouses.api.ts';
	import {
		DUE_PAGE,
		REFUSED_PAGE,
		fetchMaintenanceDue,
		fetchRefusedEvents,
	} from './attention.api.ts';
	import { fetchLastPass } from '#lib/data/remote/table-health.api.ts';
	import { recentTables } from './recent.ts';

	/** How close to its deadline a drop must be to need attention. */
	const SOON_DAYS = 7;
	/** How many warehouses' trash Home reads. */
	const TRASH_WAREHOUSES = 20;

	type Answer =
		| { kind: 'reading' }
		| { kind: 'clear'; text: string }
		| { kind: 'needs'; count: number; badge: string; text: string }
		| { kind: 'not-yours'; text: string }
		| { kind: 'failed'; text: string };

	const refusedOrFailed = (answer: { status: number; detail: string }, notYours: string): Answer =>
		answer.status === 403
			? { kind: 'not-yours', text: notYours }
			: { kind: 'failed', text: `Could not be read: ${failedInWords(answer)}.` };

	// Each read is created once (or once per table or warehouse), apart from the derivations that read
	// its answer: calling a read re-reads it, so a derivation that re-ran on an answer must not call it.
	const dueRead = fetchMaintenanceDue();
	const refusedRead = fetchRefusedEvents();
	const commitsRead = fetchRecentCommits(RECENT_WINDOW);
	const warehousesRead = fetchWarehouses();

	const due = $derived.by((): Answer => {
		const answer = dueRead.current;
		if (answer === undefined) return { kind: 'reading' };
		if (!answer.ok) return refusedOrFailed(answer, 'You may not read what maintenance is due.');
		const n = answer.data.tables.length;
		const more = answer.data.page_token ? `${DUE_PAGE} or more` : String(n);
		return n === 0
			? { kind: 'clear', text: 'Nothing is due on a table you maintain.' }
			: {
					kind: 'needs',
					count: n,
					badge: answer.data.page_token ? `${DUE_PAGE}+` : String(n),
					text: `${more} table${n === 1 ? '' : 's'} you maintain ${n === 1 ? 'is' : 'are'} due a compaction or index update.`,
				};
	});

	const recent = $derived.by(() => {
		const commits = commitsRead.current;
		return commits?.ok ? recentTables(commits.data) : null;
	});
	/** The recent tables that still stand: one a drop, a deregister or a rename ended has no pass to read, and
	 *  asking for it only draws the catalog's refusal. */
	const standing = $derived((recent ?? []).filter((r) => !r.ended).map((r) => r.table));
	const passReads = $derived(standing.map((table) => ({ table, read: fetchLastPass(table) })));
	const failedPasses = $derived.by((): Answer => {
		const commits = commitsRead.current;
		if (commits !== undefined && !commits.ok)
			return {
				kind: 'failed',
				text: `Your recent tables could not be read: ${failedInWords(commits)}.`,
			};
		if (recent === null) return { kind: 'reading' };
		if (recent.length === 0)
			return { kind: 'clear', text: 'You have no recently changed tables to check.' };
		if (standing.length === 0)
			return {
				kind: 'clear',
				text: 'Every recently changed table was dropped, detached or renamed: none has a pass to check.',
			};
		const passes = passReads.map(({ table, read }) => ({ table, answer: read.current }));
		if (passes.some((p) => p.answer === undefined)) return { kind: 'reading' };
		const failed = passes.filter((p) => p.answer?.ok && p.answer.data?.outcome === 'failed');
		const unread = passes.filter((p) => p.answer !== undefined && !p.answer.ok).length;
		const unreadNote = unread > 0 ? ` ${unread} could not be read.` : '';
		return failed.length === 0
			? {
					kind: 'clear',
					text: `No failed pass among your ${standing.length} recently changed tables.${unreadNote}`,
				}
			: {
					kind: 'needs',
					count: failed.length,
					badge: String(failed.length),
					text: `${failed.length} of your ${standing.length} recently changed tables failed its last pass: ${failed.map((p) => p.table.replaceAll('$', ' › ')).join(', ')}.${unreadNote}`,
				};
	});

	const warehouseIds = $derived.by(() => {
		const listing = warehousesRead.current;
		return listing?.ok ? listing.data.map((w) => w.id) : [];
	});
	const trashReads = $derived(
		warehouseIds.slice(0, TRASH_WAREHOUSES).map((id) => fetchWarehouseTrash(id)),
	);
	const trash = $derived.by((): Answer => {
		const listing = warehousesRead.current;
		if (listing === undefined) return { kind: 'reading' };
		if (!listing.ok) return refusedOrFailed(listing, 'You may not list the warehouses.');
		const ids = warehouseIds;
		const read = trashReads;
		const answers: (
			| ApiResult<{ objects: { expires_at: string; expired?: boolean }[] }>
			| undefined
		)[] = read.map((r) => r.current);
		if (answers.some((a) => a === undefined)) return { kind: 'reading' };
		const soon = Date.now() + SOON_DAYS * 86_400_000;
		let count = 0;
		let unread = ids.length - read.length;
		for (const answer of answers) {
			if (!answer?.ok) {
				unread += 1;
				continue;
			}
			count += answer.data.objects.filter(
				(o) => !o.expired && Date.parse(o.expires_at) <= soon,
			).length;
		}
		const unreadNote =
			unread > 0 ? ` The trash of ${unread} warehouse${unread === 1 ? '' : 's'} was not read.` : '';
		return count === 0
			? {
					kind: 'clear',
					text: `Nothing in the trash you may see expires within ${SOON_DAYS} days.${unreadNote}`,
				}
			: {
					kind: 'needs',
					count,
					badge: String(count),
					text: `${count} dropped object${count === 1 ? '' : 's'} can be restored for less than ${SOON_DAYS} more days.${unreadNote}`,
				};
	});

	const refused = $derived.by((): Answer => {
		const answer = refusedRead.current;
		if (answer === undefined) return { kind: 'reading' };
		if (!answer.ok)
			return refusedOrFailed(answer, 'Only an estate admin may read the events the bus refused.');
		const n = answer.data.events.length;
		const more = answer.data.next !== null && answer.data.next !== undefined;
		return n === 0
			? { kind: 'clear', text: 'The bus refused no event.' }
			: {
					kind: 'needs',
					count: n,
					badge: more ? `${REFUSED_PAGE}+` : String(n),
					text: `The bus refused ${more ? `${REFUSED_PAGE} or more` : n} event${n === 1 ? '' : 's'}: whoever follows them has not heard of ${n === 1 ? 'that change' : 'those changes'}.`,
				};
	});

	const items = $derived([
		{ key: 'due', title: 'Maintenance due', answer: due },
		{ key: 'failed', title: 'Maintenance failed', answer: failedPasses },
		{ key: 'trash', title: 'Trash about to expire', answer: trash },
		{ key: 'refused', title: 'Refused events', answer: refused },
	]);
</script>

<section aria-labelledby="attention-heading" data-testid="needs-attention">
	<h2 id="attention-heading" class="mb-2 text-base">Needs attention</h2>
	<ul class="m-0 flex list-none flex-col p-0">
		{#each items as item (item.key)}
			<li
				class="border-border flex items-start gap-3 border-b py-2.5 last:border-b-0"
				data-testid={`attention-${item.key}`}
			>
				<span class="mt-0.5 shrink-0" aria-hidden="true">
					{#if item.answer.kind === 'needs'}
						<TriangleAlert class="text-warning size-4" />
					{:else if item.answer.kind === 'clear'}
						<CircleCheck class="text-success size-4" />
					{:else}
						<span class="inline-block size-4"></span>
					{/if}
				</span>
				<div class="flex min-w-0 flex-col gap-0.5">
					<h3 class="flex items-center gap-2 text-sm">
						{item.title}
						{#if item.answer.kind === 'needs'}<Badge variant="warning">{item.answer.badge}</Badge
							>{/if}
					</h3>
					{#if item.answer.kind === 'reading'}
						<Spinner label={`Reading ${item.title.toLowerCase()}…`} showLabel />
					{:else}
						<p
							class={[
								'm-0 text-sm',
								item.answer.kind === 'failed' ? 'text-destructive-ink' : 'text-muted-foreground',
							]}
						>
							{item.answer.text}
						</p>
					{/if}
				</div>
			</li>
		{/each}
	</ul>
</section>
