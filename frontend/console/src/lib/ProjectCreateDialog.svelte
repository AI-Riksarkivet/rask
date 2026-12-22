<script lang="ts">
	import type { ApiFailure } from '#lib/api/client.ts';
	// Creates a project in up to three writes: the project (the catalog makes the caller its admin), its first
	// warehouse, and a grant to another admin. The writes are not atomic, so a partial outcome names what
	// is still missing.
	import { Button } from '@ui-kit/core/button';
	import { Dialog } from '@ui-kit/core/dialog';
	import { Input } from '@ui-kit/core/input';
	import * as Alert from '@ui-kit/core/alert';
	import * as Field from '@ui-kit/core/field';
	import { toast } from '@ui-kit/core/toast';
	import { createWarehouse } from '#lib/data/remote/warehouses.api.ts';
	import { createProject } from '#lib/remote/warehouses.api.ts';
	import { writeTuple } from '#lib/remote/access.api.ts';
	import { missingFieldsHint } from '#lib/form-hint.ts';

	let {
		open = $bindable(false),
		defaultAdmin = '',
		oncreated,
	}: {
		open?: boolean;
		/** Prefills the initial admin: the caller's principal key. */
		defaultAdmin?: string;
		oncreated?: () => void;
	} = $props();

	let name = $state('');
	let whId = $state('');
	let whBucket = $state('');
	// `null` is the default, and an empty string is an edit: no initial grant. The gallery opens the dialog by
	// assignment, for which Bits UI calls no `onOpenChange`, so the edit is dropped when it closes.
	let adminEdit = $state<string | null>(null);
	const admin = $derived(adminEdit ?? defaultAdmin);
	let busy = $state(false);
	let error = $state<string | null>(null);
	const FIELD = 'font-mono';
	const createHint = $derived(
		missingFieldsHint('Creating a project', [
			['a project name', name],
			['a first warehouse id', whId],
		]),
	);

	function reset(): void {
		name = '';
		whId = '';
		whBucket = '';
		adminEdit = null;
		error = null;
	}

	function close(): void {
		open = false;
		adminEdit = null;
	}

	function onOpenChange(next: boolean): void {
		if (!next) adminEdit = null;
	}

	function failText(what: string, { status, detail, timedOut }: ApiFailure): string {
		if (status === 401) return `Sign in — ${what} is a per-user action.`;
		if (status === 403) return `Denied: ${what} needs project-admin or estate-admin access.`;
		if (status === 409) return `Conflict: ${what} — the id already exists.`;
		if (status === 0) {
			// A write that timed out may still have been applied; a refused connection was not.
			return timedOut
				? `Timed out waiting on the catalog — ${what} may or may not have been applied; check the projects list before retrying.`
				: `Catalog unreachable — ${what} was not applied.`;
		}
		return detail;
	}

	async function create(): Promise<void> {
		const project = name.trim();
		const wh = whId.trim();
		if (busy || !project || !wh) return;
		busy = true;
		error = null;
		try {
			// First, because the catalog refuses a warehouse whose project it does not know (404).
			const made = await createProject({ id: project, name: project });
			if (!made.ok) {
				error = failText(`registering project ${project}`, made);
				toast.error(error);
				return;
			}
			const first = await createWarehouse({ id: wh, project, bucket: whBucket.trim() || null });
			if (!first.ok) {
				error = failText(`provisioning warehouse ${wh}`, first);
				toast.error(error);
				return;
			}
			const partials: string[] = [];
			const adminUser = admin.trim();
			if (adminUser) {
				const res = await writeTuple({
					user: adminUser,
					relation: 'admin',
					object: `project:${project}`,
				});
				if (!res.ok) {
					partials.push(`admin grant for ${adminUser} failed: ${failText('the admin grant', res)}`);
				}
			}
			if (partials.length > 0) {
				toast.error(`Project ${project} created with ${wh}, but ${partials.join('; ')}`);
			} else {
				toast.success(
					`Project ${project} created — warehouse ${wh}${adminUser ? `, admin ${adminUser}` : ''}.`,
				);
			}
			close();
			reset();
			oncreated?.();
		} finally {
			busy = false;
		}
	}
</script>

<Dialog.Root bind:open {onOpenChange}>
	<Dialog.Content>
		<Dialog.Title>New project</Dialog.Title>
		<Dialog.Description>
			Registers the project, makes you its admin, and provisions its first warehouse under it.
		</Dialog.Description>
		<form
			class="flex flex-col gap-3"
			onsubmit={(e) => {
				e.preventDefault();
				create();
			}}
		>
			<Field.Root label="Project name">
				{#snippet children(control)}
					<Input {...control} class={FIELD} bind:value={name} placeholder="acme" />
				{/snippet}
			</Field.Root>
			<Field.Group>
				<Field.Root label="Warehouse id" description="The project's first warehouse.">
					{#snippet children(control)}
						<Input {...control} class={FIELD} bind:value={whId} placeholder="acme-wh" />
					{/snippet}
				</Field.Root>
				<Field.Root label="Warehouse bucket" description="Defaults to the id.">
					{#snippet children(control)}
						<Input {...control} class={FIELD} bind:value={whBucket} />
					{/snippet}
				</Field.Root>
			</Field.Group>
			<Field.Root
				label="Initial admin"
				description="A principal key. Leave it empty to be the only admin."
			>
				{#snippet children(control)}
					<Input
						{...control}
						class={FIELD}
						bind:value={() => admin, (next) => (adminEdit = next ?? '')}
						placeholder="user:alice"
					/>
				{/snippet}
			</Field.Root>
			{#if error}
				<Alert.Root live="assertive" variant="destructive" size="sm" class="text-[0.8125rem]"
					><Alert.Title>{error}</Alert.Title></Alert.Root
				>
			{/if}
			<div class="mt-1 flex justify-end gap-2">
				<Button variant="ghost" disabled={busy} onclick={close}>Cancel</Button>
				<Button
					type="submit"
					disabled={busy || createHint !== null}
					aria-describedby={createHint ? 'project-create-hint' : undefined}
				>
					{busy ? '…' : 'Create project'}
				</Button>
			</div>
			{#if createHint}<p class="text-muted-foreground text-right text-xs" id="project-create-hint">
					{createHint}
				</p>{/if}
		</form>
	</Dialog.Content>
</Dialog.Root>
