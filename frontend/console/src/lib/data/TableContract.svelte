<script lang="ts">
	/** The data contract (ODCS) a table's commits are held to. The console only shows it; its owner sets it through the
	 *  catalog's `contract/set`. */
	import * as Alert from '@ui-kit/core/alert';
	import { Badge } from '@ui-kit/core/badge';
	import { Spinner } from '@ui-kit/core/spinner';
	import * as Table from '@ui-kit/core/table';
	import { formatZoned } from '@ui-kit/core/utils';
	import { Subject } from '#lib/access/identity/index.ts';
	import { contractColumns } from './contract.ts';
	import { fetchTableContract } from './remote/catalog.api.ts';
	import NothingHere from '#lib/NothingHere.svelte';

	let { table }: { table: string } = $props();

	const contractRead = $derived(fetchTableContract(table));
	const answer = $derived(contractRead.current);
	const document = $derived(answer?.ok ? (answer.data.contract ?? null) : null);
	const columns = $derived(document ? contractColumns(document) : []);
</script>

<section class="mb-5" aria-labelledby="contract-heading" data-testid="table-contract">
	<h2 id="contract-heading" class="mb-2 text-base">Contract</h2>
	{#if answer === undefined}
		<Spinner label="Loading the contract…" showLabel />
	{:else if !answer.ok}
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title>
				The contract could not be read ({answer.status === 0
					? 'the catalog did not answer'
					: `HTTP ${answer.status}`}): {answer.detail}
			</Alert.Title>
		</Alert.Root>
	{:else if document === null}
		<NothingHere>
			This table holds no contract. Its owner can set one through the catalog's API (<code
				class="font-mono">contract/set</code
			>).
		</NothingHere>
	{:else}
		<dl class="mb-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
			<div class="flex items-center gap-1.5">
				<dt class="text-muted-foreground">Id</dt>
				<dd class="font-mono">{document.id}</dd>
			</div>
			<div class="flex items-center gap-1.5">
				<dt class="text-muted-foreground">Version</dt>
				<dd>{document.version}</dd>
			</div>
			<div class="flex items-center gap-1.5">
				<dt class="text-muted-foreground">Status</dt>
				<dd><Badge variant="outline" class="font-normal">{document.status}</Badge></dd>
			</div>
			<div class="flex items-center gap-1.5">
				<dt class="text-muted-foreground">Set by</dt>
				<dd><Subject value={answer.data.set_by} fallback="unknown" /></dd>
			</div>
			{#if answer.data.set_at}
				<div class="flex items-center gap-1.5">
					<dt class="text-muted-foreground">Set at</dt>
					<dd class="tabular-nums">{formatZoned(answer.data.set_at)}</dd>
				</div>
			{/if}
		</dl>
		{#if columns.length === 0}
			<p class="text-muted-foreground text-sm">The contract names no column.</p>
		{:else}
			<Table.Root class="text-sm" aria-label="Columns the contract names">
				<Table.Header>
					<Table.Row>
						<Table.Head>Column</Table.Head>
						<Table.Head>Physical type</Table.Head>
						<Table.Head>Required</Table.Head>
						<Table.Head>Primary key</Table.Head>
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each columns as column (column.path)}
						<Table.Row>
							<Table.Cell class="font-mono">{column.path}</Table.Cell>
							<Table.Cell class="font-mono">{column.physicalType ?? '—'}</Table.Cell>
							<Table.Cell>{column.required ? 'yes' : 'no'}</Table.Cell>
							<Table.Cell>{column.primaryKey ? 'yes' : 'no'}</Table.Cell>
						</Table.Row>
					{/each}
				</Table.Body>
			</Table.Root>
		{/if}
	{/if}
</section>
