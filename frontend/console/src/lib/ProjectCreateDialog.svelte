<script lang="ts">
	import type { ApiFailure } from '#lib/api/client.ts';
	// Project creation — an estate-admin flow that COMPOSES existing APIs: it registers the project,
	// then provisions its first warehouse under it; the
	// initial admin grant is one raw FGA tuple written through the shared `writeTuple` remote command
	// (estate-admin gated at the catalog, like /management/v1/events). Every step toasts success/failure honestly —
	// a partial outcome (the warehouse up, the grant failed) is NAMED, never rolled into a fake
	// success.
	//
	// Registering the project is what MINTS the tenant, and the catalog seeds the caller as its `admin`
	// on that call (a brand-new project has no tuples, so the estate-admin door opens once and then
	// hands the project to its creator). A warehouse create mints no project, so the project is
	// registered first, and every later project-scoped op runs on the creator's OWN project rung; the admin field below is
	// for granting a SECOND admin (or handing the tenant to someone else) — never the only thing
	// standing between the new project and being ungovernable.
	//
	// Moved here from the console unchanged in behaviour (2026-08-03 ruling): a project is the
	// TOP of the hierarchy, so the surface that MINTS one belongs beside the estate's project list in
	// the main menu, not inside one project's catalog.
	import { Button } from '@riksarkivet/ui/button';
	import { Dialog } from '@riksarkivet/ui/dialog';
	import { Input } from '@riksarkivet/ui/input';
	import * as Alert from '@riksarkivet/ui/alert';
	import * as Field from '@riksarkivet/ui/field';
	import { toast } from '@riksarkivet/ui/toast';
	import { createWarehouse } from '#lib/data/remote/warehouses.api.ts';
	import { createProject } from '#lib/remote/warehouses.api.ts';
	// The grant goes through the SAME remote command the FGA workbench writes with — one write door,
	// so every raw tuple write is validated, audited, control-event-emitting and single-flight alike.
	import { writeTuple } from '#lib/remote/access.api.ts';
	import { missingFieldsHint } from '#lib/form-hint.ts';

	let {
		open = $bindable(false),
		defaultAdmin = '',
		oncreated,
	}: {
		open?: boolean;
		/** Prefill for the initial admin grant — the signed-in caller in FGA subject form. */
		defaultAdmin?: string;
		oncreated?: () => void;
	} = $props();

	let name = $state('');
	let whId = $state('');
	let whBucket = $state('');
	// The initial admin is the signed-in caller's subject for each opening, until it is edited (kept
	// editable: the estate admin may be provisioning for someone else, and clearing the field must stick,
	// or an empty admin, i.e. "no initial grant", could not be expressed). An edit holds until the dialog
	// closes. The gallery opens the dialog by assignment, for which Bits reports no `onOpenChange`, so the
	// closes are where the edit is dropped.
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
			// Status 0 conflates two different failures (an unreachable catalog is status 0 by the §1.0
			// transport rule): the fetch's own timeout — where the catalog may still commit the write
			// after we gave up — vs a true network refusal where nothing reached it. Only the latter can
			// honestly claim "not applied".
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
			// 1. The project itself. It must exist BEFORE any warehouse names it: the catalog enforces
			// the hierarchy's first rung and answers a warehouse whose project has no registry record
			// with a 404 that spells out the fix. A warehouse create does NOT mint its project as a
			// side effect — it did once, and this dialog was written against that behaviour, which is
			// why creating a second project silently provisioned nothing.
			const made = await createProject({ id: project, name: project });
			if (!made.ok) {
				error = failText(`registering project ${project}`, made);
				toast.error(error);
				return;
			}
			// 2. The first warehouse, now that its parent exists.
			const first = await createWarehouse({ id: wh, project, bucket: whBucket.trim() || null });
			if (!first.ok) {
				// No confirmed creation (a timeout may still land server-side — failText says so) — stay
				// open so the form can be corrected and retried.
				error = failText(`provisioning warehouse ${wh}`, first);
				toast.error(error);
				return;
			}
			const partials: string[] = [];
			// 3. Optional extra admin — a raw admin tuple on the new project object, ON TOP of the one the
			// catalog already seeded for the caller when it registered the project. Left empty, the project is still
			// governable (by its creator); filled, it hands a co-admin (or a successor) the same rung.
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
				// The project and its warehouse EXIST — say so, and name exactly what still needs doing.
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
