<script lang="ts">
	// The dropped tables and namespaces of a warehouse, or of one namespace in it, that the reader may see, each with a
	// Restore until its deadline for a reader who may restore it. A namespace's page draws nothing where there is none.
	import { Undo2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Spinner } from '@ui-kit/core/spinner';
	import { Button } from '@ui-kit/core/button';
	import * as Table from '@ui-kit/core/table';
	import { Subject } from '#lib/access/identity/index.ts';
	import { catalogPath, pathInWarehouse } from '#lib/catalog-trail.ts';
	import { DELIMITER } from '#lib/api/identifiers.ts';
	import Moment from '#lib/Moment.svelte';
	import { shortMoment } from '#lib/moment.ts';
	import WriteGateNote from '#lib/people/WriteGateNote.svelte';
	import ReadFailed from '#lib/ReadFailed.svelte';
	import { gateOf, judge, type Gate } from '#lib/remote/my-permissions.svelte.ts';
	import type { Scope } from '#lib/scope.ts';
	import { fetchTrash, type TrashEntry } from './remote/catalog.api.ts';
	import Deadline from './Deadline.svelte';
	import NothingHere from '#lib/NothingHere.svelte';
	import { capitalised } from '#lib/capitalised.ts';
	import { RESTORE, restore, sayRestored } from './restore-dropped.ts';

	let {
		warehouse,
		namespace,
		scope,
		deactivated = false,
	}: {
		warehouse: string;
		/** Lists only what was dropped from this namespace, however deep. */
		namespace?: string;
		scope: Scope;
		/** The warehouse takes no restore then. */
		deactivated?: boolean;
	} = $props();

	const trashRead = $derived(
		fetchTrash(namespace === undefined ? { warehouse } : { warehouse, namespace }),
	);
	const answer = $derived(trashRead.current);
	/** The estate's own warehouse has no trash of its own to list, which the catalog answers 404. */
	const nothing = $derived(
		answer === undefined ||
			(answer.ok ? answer.data.objects.length === 0 : [403, 404].includes(answer.status)),
	);
	const nameOf = (id: string): string =>
		namespace === undefined
			? pathInWarehouse(id)
			: catalogPath(id.slice(namespace.length + DELIMITER.length));

	const restorable = $derived(
		answer?.ok && !deactivated ? answer.data.objects.filter((entry) => !entry.expired) : [],
	);
	$effect(() => {
		judge(restorable.map(({ kind, id, uuid }) => ({ kind, id, uuid, relations: [RESTORE[kind]] })));
	});
	const gateFor = (entry: TrashEntry): Gate => gateOf(entry, RESTORE[entry.kind]);

	/** The uuid of the entry whose restore is out; one at a time. */
	let restoring = $state<string | null>(null);
	/** By uuid. */
	let refusals = $state<Record<string, string>>({});

	async function run(entry: TrashEntry): Promise<void> {
		if (restoring !== null) return;
		restoring = entry.uuid;
		const { [entry.uuid]: _previous, ...others } = refusals;
		refusals = others;
		// The page may show another warehouse by the time this restore is answered.
		const [listing, from] = [trashRead, scope];
		try {
			const problem = await restore(entry);
			if (problem === null) {
				sayRestored(entry, from);
				// The restore has it read again, and the row stays busy until it is gone.
				await listing.catch(() => undefined);
			} else refusals = { ...refusals, [entry.uuid]: problem };
		} finally {
			restoring = null;
		}
	}
</script>

{#if namespace === undefined}
	{@render trash('Trash')}
{:else if !nothing}
	{@render trash('Dropped from this namespace')}
{/if}

{#snippet trash(heading: string)}
	<section class="mb-6 flex flex-col gap-2" aria-labelledby="trash-heading">
		<h2 id="trash-heading" class="text-base">{heading}</h2>
		{#if answer === undefined}
			<Spinner label="Reading the trash…" showLabel />
		{:else if !answer.ok && answer.status === 403}
			<NothingHere data-testid="trash-refused">You may not see this warehouse’s trash.</NothingHere>
		{:else if !answer.ok}
			<ReadFailed what="The trash" failure={answer} onretry={() => void trashRead.refresh()} />
		{:else if answer.data.objects.length === 0}
			<NothingHere>Nothing dropped from this warehouse is in its trash.</NothingHere>
		{:else}
			<p class="text-muted-foreground max-w-[78ch] text-sm">
				A restore brings back the data, the versions and who may reach them. After its deadline,
				what was dropped is deleted.
			</p>
			<Table.Root
				class="text-sm"
				aria-label="Dropped from this {namespace === undefined ? 'warehouse' : 'namespace'}"
			>
				<Table.Header>
					<Table.Row>
						<Table.Head>Kind</Table.Head>
						<Table.Head>Name</Table.Head>
						<Table.Head>Dropped by</Table.Head>
						<Table.Head>Dropped</Table.Head>
						<Table.Head>Can be restored until</Table.Head>
						<Table.Head><span class="sr-only">Action</span></Table.Head>
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each answer.data.objects as entry (entry.uuid)}
						<Table.Row>
							<Table.Cell>{capitalised(entry.kind)}</Table.Cell>
							<Table.Cell class="whitespace-normal">{nameOf(entry.id)}</Table.Cell>
							<Table.Cell><Subject value={entry.dropped_by} /></Table.Cell>
							<Table.Cell><Moment at={entry.dropped_at} /></Table.Cell>
							<Table.Cell>
								{#if entry.expired}
									<span class="text-muted-foreground">Too late, its data is being deleted</span>
								{:else}<Deadline at={entry.expires_at} />{/if}
							</Table.Cell>
							<Table.Cell class="text-right">
								{#if !entry.expired && !deactivated && gateFor(entry).state === 'allowed'}
									<Button
										size="sm"
										variant="secondary"
										disabled={restoring !== null}
										aria-label={`Restore ${catalogPath(entry.id)}, dropped ${shortMoment(entry.dropped_at)}`}
										onclick={() => run(entry)}
									>
										<Undo2 aria-hidden="true" />
										{restoring === entry.uuid ? 'Restoring…' : 'Restore'}
									</Button>
								{/if}
							</Table.Cell>
						</Table.Row>
						{#if refusals[entry.uuid]}
							<Table.Row>
								<Table.Cell colspan={6} class="whitespace-normal">
									<Alert.Root live="assertive" variant="destructive" size="sm">
										<Alert.Title>{refusals[entry.uuid]}</Alert.Title>
									</Alert.Root>
								</Table.Cell>
							</Table.Row>
						{/if}
					{/each}
				</Table.Body>
			</Table.Root>
			<WriteGateNote gates={restorable.map(gateFor)} />
		{/if}
	</section>
{/snippet}
