<script lang="ts">
	// What needs the reader: maintenance that is due or failed, trash about to expire, and events the bus refused. What
	// could not be read is said, so that it does not look like nothing to do.
	import { CircleCheck, CircleHelp, TriangleAlert } from '@lucide/svelte';
	import { Spinner } from '@ui-kit/core/spinner';
	import { resolve } from '$app/paths';
	import { page } from '$app/state';
	import { REFUSED_PAGE, fetchRefusedEvents } from '#lib/admin/refused-events.api.ts';
	import { leafSegment, warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { fetchTrash } from '#lib/data/remote/catalog.api.ts';
	import { fetchWarehouses } from '#lib/data/remote/warehouses.api.ts';
	import { isEstateAdmin } from '#lib/estate-admin.ts';
	import { failedInWords } from '#lib/failed-in-words.ts';
	import { figure, plural } from '#lib/plural.ts';
	import { tableHref, warehouseHref } from '#lib/scope.ts';
	import { listed, type Piece } from '#lib/sentence.ts';
	import Sentence from '#lib/Sentence.svelte';
	import { DUE_PAGE, fetchMaintenanceDue } from './home.api.ts';
	import { RecentTablesRead } from './recent-tables.svelte.ts';

	const SOON_DAYS = 7;
	/** The trash of each warehouse is a read of its own. */
	const TRASH_WAREHOUSES = 20;
	/** How many objects a point names. */
	const NAMED = 3;

	type Point = { needs: boolean; pieces: Piece[] };
	/** What one thing came to; `null` while it is read. `looked` names it, and is empty where it was not read. */
	type Look = { points: Point[]; looked: string } | null;

	const needs = (...pieces: Piece[]): Point => ({ needs: true, pieces });
	const unread = (...pieces: Piece[]): Point => ({ needs: false, pieces });
	const NOT_YOURS: Look = { points: [], looked: '' };

	// Calling a read sends it again, so a derived that uses an answer must not make the call itself.
	const dueRead = fetchMaintenanceDue();
	// The catalog answers an estate admin alone, and records every refusal in its audit trail.
	const refusedRead = $derived(isEstateAdmin(page.data.me) ? fetchRefusedEvents({}) : null);
	const recent = new RecentTablesRead();
	const warehousesRead = fetchWarehouses();

	const warehouses = $derived.by(() => {
		const listing = warehousesRead.current;
		return listing?.ok ? listing.data : [];
	});
	const scopeOf = (id: string): string | null =>
		warehouses.find((w) => w.id === warehouseOf(id))?.project ?? null;

	/** The first few by name, each a link, and how many more there are. */
	function named(links: readonly { words: string; title?: string; href: string }[]): Piece[] {
		const rest = links.length - NAMED;
		return listed(rest > 0 ? [...links.slice(0, NAMED), `${figure(rest)} more`] : links);
	}
	const tableLinks = (tables: readonly string[]) =>
		tables.map((id) => ({
			words: leafSegment(id),
			title: catalogPath(id),
			href: tableHref(scopeOf(id), id),
		}));

	const due = $derived.by((): Look => {
		const answer = dueRead.current;
		if (answer === undefined) return null;
		if (!answer.ok)
			return answer.status === 403
				? NOT_YOURS
				: {
						points: [
							unread(`What maintenance is due could not be read: ${failedInWords(answer)}.`),
						],
						looked: '',
					};
		const tables = answer.data.tables.map((t) => t.table);
		const more = Boolean(answer.data.page_token);
		const looked = 'maintenance';
		if (tables.length === 0) return { points: [], looked };
		const words = more
			? `${DUE_PAGE} or more tables are`
			: plural(tables.length, 'table is', 'tables are');
		const names = more
			? [...listed([...tableLinks(tables.slice(0, NAMED)), 'others'])]
			: named(tableLinks(tables));
		return {
			points: [needs(`${words} due a compaction or an index update: `, ...names, '.')],
			looked,
		};
	});

	const failed = $derived.by((): Look => {
		if (recent.commits !== undefined && !recent.commits.ok)
			return {
				points: [
					unread(
						`Whether maintenance failed on a recently changed table is not known: the latest commits could not be read, because ${failedInWords(recent.commits)}.`,
					),
				],
				looked: '',
			};
		if (recent.passes === null) return null;
		const bad = recent.passes.filter(({ pass }) => pass.ok && pass.data?.outcome === 'failed');
		const silent = recent.passes.filter(({ pass }) => !pass.ok);
		const points: Point[] = [];
		if (bad.length > 0)
			points.push(
				needs(
					'The last maintenance failed on ',
					...named(tableLinks(bad.map((r) => r.table))),
					'.',
				),
			);
		if (silent.length > 0)
			points.push(
				unread(
					'The last maintenance could not be read of ',
					...named(tableLinks(silent.map((r) => r.table))),
					'.',
				),
			);
		return {
			points,
			looked: recent.passes.length === 0 ? '' : 'maintenance',
		};
	});

	const trashReads = $derived(
		warehouses
			.slice(0, TRASH_WAREHOUSES)
			.map(({ id, project }) => ({ id, project, read: fetchTrash({ warehouse: id }) })),
	);
	const trash = $derived.by((): Look => {
		const listing = warehousesRead.current;
		if (listing === undefined) return null;
		if (!listing.ok)
			return listing.status === 403
				? NOT_YOURS
				: {
						points: [
							unread(
								`What is about to leave the trash is not known: the warehouses could not be read, because ${failedInWords(listing)}.`,
							),
						],
						looked: '',
					};
		const answers = trashReads.map(({ id, project, read }) => ({
			link: { words: id, href: warehouseHref(project, id) },
			answer: read.current,
		}));
		if (answers.some((a) => a.answer === undefined)) return null;
		const soon = Date.now() + SOON_DAYS * 86_400_000;
		const expiring = answers.flatMap(({ link, answer }) => {
			const n = answer?.ok
				? answer.data.objects.filter((o) => !o.expired && Date.parse(o.expires_at) <= soon).length
				: 0;
			return n > 0 ? [{ link, n }] : [];
		});
		const silent = answers.filter(({ answer }) => !answer?.ok).map(({ link }) => link);
		const left = warehouses.length - trashReads.length;
		const points: Point[] = [];
		if (expiring.length > 0)
			points.push(
				needs(
					`${plural(
						expiring.reduce((all, { n }) => all + n, 0),
						'dropped object',
					)} can be restored for less than ${SOON_DAYS} more days, in `,
					...named(expiring.map(({ link }) => link)),
					'.',
				),
			);
		if (silent.length > 0)
			points.push(unread('The trash could not be read of ', ...named(silent), '.'));
		if (left > 0)
			points.push(unread(`The trash of ${plural(left, 'more warehouse')} was not looked at.`));
		return {
			points,
			looked: trashReads.length === 0 ? '' : 'the trash',
		};
	});

	const refused = $derived.by((): Look => {
		if (refusedRead === null) return NOT_YOURS;
		const answer = refusedRead.current;
		if (answer === undefined) return null;
		if (!answer.ok)
			return {
				points: [unread(`The events the bus refused could not be read: ${failedInWords(answer)}.`)],
				looked: '',
			};
		const n = answer.data.events.length;
		const looked = 'refused events';
		if (n === 0) return { points: [], looked };
		const more = answer.data.next !== null && answer.data.next !== undefined;
		return {
			points: [
				needs(
					'The bus refused ',
					{
						words: more ? `${REFUSED_PAGE} or more events` : plural(n, 'event'),
						href: resolve('/admin/events#refused'),
					},
					`: whoever follows them has not heard of ${n === 1 ? 'that change' : 'those changes'}.`,
				),
			],
			looked,
		};
	});

	const looks = $derived([due, failed, trash, refused]);
	const reading = $derived(looks.some((look) => look === null));
	const points = $derived(looks.flatMap((look) => look?.points ?? []));
	const looked = $derived(
		listed([...new Set(looks.flatMap((look) => (look?.looked ? [look.looked] : [])))]),
	);
</script>

<section aria-labelledby="attention-heading" data-testid="needs-attention">
	<h2 id="attention-heading" class="mb-2 text-base">Needs attention</h2>
	{#if points.length > 0}
		<ul class="m-0 list-none p-0 text-sm">
			{#each points as point, i (i)}
				<li class="border-border/50 flex items-start gap-3 border-b py-2">
					{#if point.needs}
						<TriangleAlert class="text-warning mt-0.5 size-4 shrink-0" aria-hidden="true" />
					{:else}
						<CircleHelp class="text-muted-foreground mt-0.5 size-4 shrink-0" aria-hidden="true" />
					{/if}
					<p class="text-muted-foreground m-0 min-w-0 [overflow-wrap:anywhere]">
						<Sentence pieces={point.pieces} />
					</p>
				</li>
			{/each}
		</ul>
	{/if}
	{#if reading}
		<Spinner label="Looking at what needs you…" showLabel />
	{:else if points.length === 0}
		<div class="flex items-start gap-3">
			<CircleCheck class="text-success mt-0.5 size-4 shrink-0" aria-hidden="true" />
			<p class="m-0 text-sm">
				Nothing needs your attention.
				{#if looked.length > 0}
					<span class="text-muted-foreground text-xs">Looked at: <Sentence pieces={looked} />.</span
					>
				{/if}
			</p>
		</div>
	{/if}
</section>
