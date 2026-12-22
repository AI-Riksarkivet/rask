<script lang="ts">
	// Confirms the revoke of one tuple, and says how many principals hold the relation on the object now.
	import { AlertDialog } from '@ui-kit/core/alert-dialog';
	import { TriangleAlert } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import type { Tuple } from '../access';
	import { deleteTuple, listUsers } from '../remote/access.api';

	type Props = {
		/** The tuple to revoke; `null` keeps the dialog closed. */
		target: Tuple | null;
		onclose: () => void;
		/** Called with the write's outcome; the dialog closes once it resolves. */
		ondone: (message: { ok: boolean; text: string }) => Promise<void>;
	};

	let { target, onclose, ondone }: Props = $props();

	let busy = $state(false);

	const holders = $derived(
		target ? listUsers({ object: target.object, relation: target.relation }) : null,
	);
	const measuring = $derived(holders?.loading ?? false);
	// `null` when the read failed: a zero would say that nobody loses access.
	const blast = $derived.by(() => {
		const res = holders?.current;
		return res?.ok ? { count: res.data.users.length, truncated: res.data.truncated } : null;
	});

	async function revoke(): Promise<void> {
		const t = target;
		if (!t || busy) return;
		busy = true;
		try {
			const res = await deleteTuple(t);
			await ondone(
				res.ok
					? { ok: true, text: `Revoked (${t.user}, ${t.relation}, ${t.object}).` }
					: { ok: false, text: res.detail },
			);
		} finally {
			busy = false;
			onclose();
		}
	}
</script>

<AlertDialog.Root
	open={target !== null}
	onOpenChange={(open) => {
		if (!open) onclose();
	}}
>
	<AlertDialog.Content>
		<AlertDialog.Title>Revoke this tuple</AlertDialog.Title>
		<AlertDialog.Description>
			{#if target}
				<span class="font-mono">({target.user}, {target.relation}, {target.object})</span>
			{/if}
		</AlertDialog.Description>

		<Alert.Root variant="warning" size="sm">
			<TriangleAlert aria-hidden="true" />
			<Alert.Title>
				{#if measuring}
					Counting who holds it here…
				{:else if blast}
					<span class="tabular-nums">{blast.count}</span>
					principal{blast.count === 1 ? '' : 's'} currently hold
					<span class="font-mono">{target?.relation}</span> here.
					{#if blast.truncated}
						The list may be incomplete, so there may be more.
					{/if}
				{:else}
					Could not count who holds it here. Revoking anyway may remove access for principals this
					dialog cannot name.
				{/if}
			</Alert.Title>
		</Alert.Root>

		<div class="mt-2 flex justify-end gap-2">
			<AlertDialog.Cancel disabled={busy}>Cancel</AlertDialog.Cancel>
			<AlertDialog.Action
				class="border-destructive/40 bg-destructive/15 text-destructive-ink hover:bg-destructive/25"
				disabled={busy}
				onclick={revoke}
			>
				Revoke
			</AlertDialog.Action>
		</div>
	</AlertDialog.Content>
</AlertDialog.Root>
