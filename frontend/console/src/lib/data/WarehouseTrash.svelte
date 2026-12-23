<script lang="ts">
	/** The dropped tables and namespaces of a warehouse that the reader may see, each with an Undrop until its deadline for a
	 *  reader who may undrop it. A deactivated warehouse takes no undrop. */
	import { Undo2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { Button } from '@ui-kit/core/button';
	import * as Table from '@ui-kit/core/table';
	import { formatZoned } from '@ui-kit/core/utils';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import { gateOf, judge, type Gate } from '#lib/remote/my-permissions.svelte.ts';
	import { undropTable, type TrashEntry } from './remote/catalog.api.ts';
	import { undropNamespace } from './remote/namespace.api.ts';
	import { fetchWarehouseTrash } from './remote/warehouses.api.ts';

	let {
		warehouse,
		deactivated,
		onrestored,
	}: { warehouse: string; deactivated: boolean; onrestored: () => void } = $props();

	const trashRead = $derived(fetchWarehouseTrash(warehouse));
	const answer = $derived(trashRead.current);

	/** What an undrop needs. */
	const UNDROP: Record<TrashEntry['kind'], string> = { table: 'can_drop', namespace: 'can_delete' };
	const restorable = $derived(
		answer?.ok && !deactivated ? answer.data.objects.filter((entry) => !entry.expired) : [],
	);
	$effect(() => {
		judge(restorable.map(({ kind, id, uuid }) => ({ kind, id, uuid, relations: [UNDROP[kind]] })));
	});
	const gateFor = (entry: TrashEntry): Gate => gateOf(entry, UNDROP[entry.kind]);

	/** The uuid of the entry whose undrop is out; one at a time. */
	let restoring = $state<string | null>(null);
	/** By uuid. */
	let refusals = $state<Record<string, string>>({});

	async function undrop({ kind, id, uuid }: TrashEntry): Promise<void> {
		if (restoring !== null) return;
		restoring = uuid;
		const { [uuid]: _previous, ...others } = refusals;
		refusals = others;
		// The page may show another warehouse by the time this undrop is answered.
		const listing = trashRead;
		try {
			const res =
				kind === 'table'
					? await undropTable({ table: id, uuid })
					: await undropNamespace({ namespace: id, uuid });
			if (res.ok) {
				await listing.refresh();
				onrestored();
			} else {
				refusals = { ...refusals, [uuid]: res.detail };
			}
		} finally {
			restoring = null;
		}
	}
</script>

<section class="mb-6" aria-labelledby="trash-heading">
	<h2 id="trash-heading" class="mb-2 text-sm">Trash</h2>
	{#if answer === undefined}
		<Spinner label="Reading the trash…" showLabel />
	{:else if !answer.ok && answer.status === 403}
		<Empty.Root size="sm" align="start" data-testid="trash-refused">
			<Empty.Title>You may not see this warehouse’s trash.</Empty.Title>
		</Empty.Root>
	{:else if !answer.ok}
		<Alert.Root variant="destructive" size="sm" class="text-sm" data-testid="trash-failed">
			<Alert.Title>The trash could not be read: {answer.detail}</Alert.Title>
		</Alert.Root>
	{:else if answer.data.objects.length === 0}
		<Empty.Root size="sm" align="start">
			<Empty.Title>Nothing dropped from this warehouse is in its trash.</Empty.Title>
		</Empty.Root>
	{:else}
		<Table.Root class="text-sm" aria-label="Dropped from this warehouse">
			<Table.Header>
				<Table.Row>
					<Table.Head>kind</Table.Head>
					<Table.Head>name</Table.Head>
					<Table.Head>dropped</Table.Head>
					<Table.Head>restorable until</Table.Head>
					<Table.Head><span class="sr-only">action</span></Table.Head>
				</Table.Row>
			</Table.Header>
			<Table.Body>
				{#each answer.data.objects as entry (entry.uuid)}
					{@const path = catalogPath(entry.id)}
					<Table.Row>
						<Table.Cell><Badge variant="outline">{entry.kind}</Badge></Table.Cell>
						<Table.Cell class="font-mono">{path}</Table.Cell>
						<Table.Cell class="tabular-nums">{formatZoned(entry.dropped_at)}</Table.Cell>
						<Table.Cell class="tabular-nums">{formatZoned(entry.expires_at)}</Table.Cell>
						<Table.Cell class="text-right">
							{#if entry.expired}
								<span class="text-muted-foreground">Past its deadline</span>
							{:else if !deactivated && gateFor(entry).state === 'allowed'}
								<Button
									size="sm"
									variant="outline"
									disabled={restoring !== null}
									aria-label={`Undrop ${path}, dropped ${formatZoned(entry.dropped_at)}`}
									onclick={() => undrop(entry)}
								>
									<Undo2 />
									{restoring === entry.uuid ? 'Restoring…' : 'Undrop'}
								</Button>
							{/if}
							{#if refusals[entry.uuid]}
								<Alert.Root
									live="assertive"
									variant="destructive"
									size="sm"
									class="mt-1 whitespace-normal text-sm"
								>
									<Alert.Title>{refusals[entry.uuid]}</Alert.Title>
								</Alert.Root>
							{/if}
						</Table.Cell>
					</Table.Row>
				{/each}
			</Table.Body>
		</Table.Root>
		<WriteGateNote gates={restorable.map(gateFor)} />
	{/if}
</section>
