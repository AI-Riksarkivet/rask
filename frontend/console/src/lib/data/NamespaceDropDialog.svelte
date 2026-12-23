<script lang="ts">
	// Confirms the drop of a namespace with everything in it. Mount it afresh for each opening, or a refusal carries over
	// to the next namespace.
	//
	// The drop is always a cascade: dropped without one, even an empty namespace is gone for good.
	import { holdOf, protectedObject } from '#lib/api/client.ts';
	import { leafSegment, warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import ConfirmByName from '#lib/ConfirmByName.svelte';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import { plural } from '#lib/plural.ts';
	import { tableHref, warehouseHref } from '#lib/scope.ts';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import AfterADrop from './AfterADrop.svelte';
	import { describeNamespace, dropNamespace } from './remote/namespace.api';
	import { fetchWarehouseCounts } from './remote/warehouses.api';
	import { sayDropped } from './restore-dropped.ts';

	let {
		open = $bindable(),
		project,
		ns,
		busy = $bindable(),
		onchanged,
		ondone,
	}: {
		open: boolean;
		project: string;
		ns: string;
		/** Shared with the create, so that the page sends one write at a time. */
		busy: boolean;
		onchanged: () => Promise<void>;
		/** The namespace was dropped, and the dialog has closed. */
		ondone: () => void;
	} = $props();

	const name = $derived(leafSegment(ns));
	const inside = $derived(fetchWarehouseCounts({ warehouse: warehouseOf(ns), namespace: ns }));
	const answer = $derived(inside.current);
	/** What goes with it, as a sentence. */
	const contents = $derived.by((): string => {
		if (answer === undefined) return 'Reading what it holds…';
		if (!answer.ok) return 'What it holds could not be read. All of it is dropped too.';
		const { tables, namespaces } = answer.data;
		const held = [
			...(tables > 0 ? [plural(tables, 'table')] : []),
			...(namespaces > 0 ? [plural(namespaces, 'namespace')] : []),
		];
		if (held.length === 0) return 'It is empty.';
		return `It holds ${held.join(' and ')}, dropped with it${tables > 0 ? ', every version, tag and branch included' : ''}.`;
	});

	let problem = $state<string | null>(null);
	/** The dropped objects a refusal named, whose recovery the drop would have ended. */
	let restorable = $state.raw<string[]>([]);
	/** The table inside whose protection stopped the drop. */
	let protectedTable = $state<string | null>(null);

	async function confirm(): Promise<void> {
		if (busy) return;
		// `ondone` may clear them.
		const dropped = { ns, project };
		busy = true;
		problem = null;
		restorable = [];
		protectedTable = null;
		try {
			// Which namespace goes, because an older one of the name can be in the trash.
			const standing = await describeNamespace(dropped.ns).catch(() => undefined);
			const uuid = standing?.ok ? standing.data.uuid : null;
			const res = await dropNamespace({ namespace: dropped.ns });
			if (res.ok) {
				open = false;
				ondone();
				await onchanged();
				void sayDropped({ kind: 'namespace', id: dropped.ns, uuid }, dropped.project);
				return;
			}
			const hold = holdOf(res);
			const stopped = protectedObject(res);
			if (hold?.kind === 'trash') {
				restorable = hold.names;
				problem = 'Not dropped: what was dropped from it before can still be restored into it.';
			} else if (stopped?.kind === 'table') {
				protectedTable = stopped.id;
				problem = 'Not dropped: a table in it is protected.';
			} else if (stopped)
				problem =
					stopped.id === dropped.ns
						? 'Not dropped: it is protected.'
						: `Not dropped: the namespace ${catalogPath(stopped.id)} in it is protected.`;
			else
				problem = writeFailed(res, {
					act: 'drop this namespace',
					maybe: 'it may have been dropped',
					rule: MODIFIERS_ONLY,
				});
		} finally {
			busy = false;
		}
	}
</script>

<ConfirmByName
	bind:open
	title="Drop the namespace {name}"
	{name}
	actionLabel="Drop namespace"
	{busy}
	error={problem}
	onconfirm={confirm}
>
	This drops <strong>{catalogPath(ns)}</strong>. {contents}
	<AfterADrop id={ns} />
	{#if restorable.length > 0}
		<span class="text-foreground mt-2 block" data-testid="drop-hold">
			Restore these first, from the trash on
			<Link class={TEXT_LINK} href={warehouseHref(project, warehouseOf(ns))}
				>the warehouse’s page</Link
			>: {restorable.map(catalogPath).join(', ')}.
		</span>
	{:else if protectedTable !== null}
		<span class="text-foreground mt-2 block" data-testid="drop-hold">
			First clear the protection of
			<Link class={TEXT_LINK} href={tableHref(project, protectedTable)}
				>{catalogPath(protectedTable)}</Link
			>, under Settings on its page.
		</span>
	{/if}
</ConfirmByName>
