<script lang="ts">
	import Link from '#lib/Link.svelte';
	import { heldChildren, refusedAsProtected, type ApiFailure } from '#lib/api/client.ts';
	import { warehouseHref } from '#lib/scope.ts';
	// Confirms a project's delete. The catalog refuses one that still holds warehouses (409), and each
	// warehouse it names is a link, since deleting those is what comes next. A refusal's `detail` is shown
	// as the catalog wrote it.
	import { ExternalLink, TriangleAlert } from '@lucide/svelte';
	import { AlertDialog } from '@ui-kit/core/alert-dialog';
	import { Button } from '@ui-kit/core/button';
	import * as Alert from '@ui-kit/core/alert';
	import { Checkbox } from '@ui-kit/core/checkbox';
	import { toast } from '@ui-kit/core/toast';
	import { deleteProject } from '#lib/remote/warehouses.api.ts';

	let {
		open = $bindable(false),
		project,
		ondeleted,
	}: {
		open?: boolean;
		project: string;
		/** Called once the delete is confirmed: leave the project's page, whose next read would 404. */
		ondeleted?: () => void;
	} = $props();

	let busy = $state(false);
	let force = $state(false);
	/** The last refusal. Its problem type tells the two 409s apart: warehouses still held, or protected. */
	let failure = $state.raw<ApiFailure | null>(null);

	/** The warehouses the project still holds. */
	const blockers = $derived(failure ? heldChildren(failure) : []);
	/** `force` overrides the `protected` flag and nothing else, so it is offered only for this refusal. */
	const protectedRefusal = $derived(failure !== null && refusedAsProtected(failure));

	/** What the status means, shown above the refusal's own `detail`. */
	const gloss = $derived.by((): string | null => {
		if (!failure) return null;
		if (failure.status === 401) return 'Sign in — retiring a project is a per-user action.';
		if (failure.status === 404) {
			// The catalog answers the same 404 for a project that does not exist and one the caller does not
			// administer, so nobody can enumerate the projects.
			return `The catalog does not acknowledge ${project} for you — it either no longer exists or you do not administer it, and the catalog deliberately will not say which.`;
		}
		if (failure.status === 0) {
			// A delete that timed out may still have been applied; a refused connection was not.
			return failure.timedOut
				? 'Timed out waiting on the catalog — the delete may or may not have been applied; re-read the projects list before retrying.'
				: 'Catalog unreachable — nothing was deleted.';
		}
		return null;
	});

	// The reset runs on close: Bits UI calls `onOpenChange` for its own closes and not for a parent writing
	// the bound `open`, which is how this dialog is opened. Left over, an old refusal would keep the confirm
	// disabled and `force` armed.
	function onOpenChange(next: boolean): void {
		if (next) return;
		failure = null;
		force = false;
	}

	async function confirm(): Promise<void> {
		if (busy) return;
		busy = true;
		failure = null;
		try {
			const res = await deleteProject(force ? { project, force: true } : { project });
			if (!res.ok) {
				failure = res;
				return;
			}
			const n = res.data.tuples_revoked;
			toast.success(
				`Project ${res.data.project} retired — ${n} grant${n === 1 ? '' : 's'} revoked.`,
			);
			open = false;
			ondeleted?.();
		} finally {
			busy = false;
		}
	}
</script>

<AlertDialog.Root bind:open {onOpenChange}>
	<AlertDialog.Content>
		<AlertDialog.Title>Delete project {project}</AlertDialog.Title>
		<AlertDialog.Description>
			This revokes every grant on <span class="font-mono">project:{project}</span> and removes its record.
			It touches no data — a project delete deliberately has no cascade, so its warehouses and their buckets
			must be deleted one level at a time first.
		</AlertDialog.Description>

		{#if failure}
			<Alert.Root live="assertive" variant="destructive">
				{#if blockers.length > 0}
					<TriangleAlert aria-hidden="true" />
					<Alert.Title>
						{blockers.length} warehouse{blockers.length === 1 ? '' : 's'} still
						{blockers.length === 1 ? 'claims' : 'claim'} this project. Delete
						{blockers.length === 1 ? 'it' : 'each of them'} first — its bucket purge is a separate opt-in
						on that warehouse's delete:
					</Alert.Title>
				{:else if gloss}
					<Alert.Title>{gloss}</Alert.Title>
				{/if}
				<Alert.Description>
					{#if blockers.length > 0}
						<ul class="flex list-none flex-wrap gap-1.5">
							{#each blockers as id (id)}
								<li>
									<Link
										class="bg-muted text-foreground inline-flex items-center gap-1 px-1.5 font-mono hover:underline"
										href={warehouseHref(project, id)}
									>
										{id}<ExternalLink size={12} aria-hidden="true" />
									</Link>
								</li>
							{/each}
						</ul>
					{/if}
					<p>{failure.detail}</p>
				</Alert.Description>
			</Alert.Root>
		{/if}

		<!-- Kept on screen while `force` is on: a forced retry can fail for another reason, and the person
		     must still be able to turn it off. -->
		{#if protectedRefusal || force}
			<label class="text-muted-foreground flex items-start gap-2 text-[0.8125rem]">
				<Checkbox
					class="mt-px"
					bind:checked={force}
					disabled={busy}
					aria-label="Override deletion protection"
				/>
				<span>
					Override deletion protection — the <span class="font-mono">protected</span> flag only, never
					authorization. The same project-admin gate runs with or without it.
				</span>
			</label>
		{/if}

		<div class="flex justify-end gap-2">
			<AlertDialog.Cancel disabled={busy}>
				{blockers.length > 0 ? 'Close' : 'Cancel'}
			</AlertDialog.Cancel>
			<Button variant="destructive" disabled={busy || blockers.length > 0} onclick={confirm}>
				{#if busy}…{:else if force}Force delete {project}{:else}Delete {project}{/if}
			</Button>
		</div>
	</AlertDialog.Content>
</AlertDialog.Root>
