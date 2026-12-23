<script lang="ts">
	// Confirms the drop of a namespace with everything in it. Mount it afresh for each opening, or a refusal carries over
	// to the next namespace.
	//
	// The drop is always a cascade: dropped without one, even an empty namespace is gone for good.
	import { goto } from '$app/navigation';
	import { holdOf, protectedObject, type Protected } from '#lib/api/client.ts';
	import { leafSegment, parentNamespaceOrNull, warehouseOf } from '#lib/api/identifiers.ts';
	import { catalogPath } from '#lib/catalog-trail.ts';
	import { ConfirmByName } from '@ui-kit/core/confirm-by-name';
	import Link, { TEXT_LINK } from '#lib/Link.svelte';
	import { plural } from '#lib/plural.ts';
	import { namespaceHref, tableHref, warehouseHref, type Scope } from '#lib/scope.ts';
	import { onThisPage } from '#lib/this-page.ts';
	import { MODIFIERS_ONLY, writeFailed } from '#lib/write-failed.ts';
	import AfterADrop from './AfterADrop.svelte';
	import { describeNamespace, dropNamespace } from './remote/namespace.api';
	import { fetchWarehouseCounts } from './remote/warehouses.api';
	import { sayDropped } from './restore-dropped.ts';

	let {
		open = $bindable(),
		scope,
		ns,
		onprotected,
	}: {
		open: boolean;
		scope: Scope;
		ns: string;
		/** The catalog says that the namespace is protected, which its page did not know. */
		onprotected: () => void;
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
	/** What is protected inside it. */
	let protectedInside = $state.raw<Protected | null>(null);
	let busy = $state(false);

	async function confirm(): Promise<void> {
		if (busy) return;
		// The reader can be on another page by the time this is answered.
		const [id, from, stillHere] = [ns, scope, onThisPage()];
		busy = true;
		problem = null;
		restorable = [];
		protectedInside = null;
		try {
			// Which namespace goes, because an older one of the name can be in the trash.
			const standing = await describeNamespace(id).catch(() => undefined);
			const uuid = standing?.ok ? standing.data.uuid : null;
			const res = await dropNamespace({ namespace: id });
			if (res.ok) {
				open = false;
				const above = parentNamespaceOrNull(id);
				// Back must not open the page of a namespace that is gone.
				if (stillHere())
					await goto(
						// eslint-disable-next-line svelte/no-navigation-without-resolve -- an href #lib/scope.ts resolved
						above === null || above === warehouseOf(id)
							? warehouseHref(from, warehouseOf(id))
							: namespaceHref(from, above),
						{ replace: true },
					);
				void sayDropped({ kind: 'namespace', id, uuid }, from);
				return;
			}
			const hold = holdOf(res);
			const stopped = protectedObject(res);
			if (hold?.kind === 'trash') {
				restorable = hold.names;
				problem = 'Not dropped: what was dropped from it before can still be restored into it.';
			} else if (stopped?.id === id) {
				onprotected();
				problem = 'Not dropped: the namespace is protected.';
			} else if (stopped) {
				protectedInside = stopped;
				problem = `Not dropped: a ${stopped.kind === 'table' ? 'table' : 'namespace'} in it is protected.`;
			} else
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
			<Link class={TEXT_LINK} href={warehouseHref(scope, warehouseOf(ns))}
				>the warehouse’s page</Link
			>: {restorable.map(catalogPath).join(', ')}.
		</span>
	{:else if protectedInside !== null}
		<span class="text-foreground mt-2 block" data-testid="drop-hold">
			First clear the protection of
			<Link
				class={TEXT_LINK}
				href={(protectedInside.kind === 'table' ? tableHref : namespaceHref)(
					scope,
					protectedInside.id,
				)}>{catalogPath(protectedInside.id)}</Link
			>, under Settings on its page.
		</span>
	{/if}
</ConfirmByName>
