<script lang="ts">
	// Creates a project in up to three writes: the project (the catalog makes the caller its admin), its first
	// warehouse, and a grant to another admin. Each can fail after the one before it was made, so the dialog keeps
	// what is made, names what is missing, and goes on from there.
	import { unconfirmed } from '#lib/api/client.ts';
	import { unlessBusy } from '#lib/unless-busy.ts';
	import { writeFailed } from '#lib/write-failed.ts';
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
	/** The project this dialog has made while its warehouse is still missing. */
	let made = $state<string | null>(null);
	const createHint = $derived(
		missingFieldsHint('Creating a project', [
			['a name', name],
			['a name for its first warehouse', whId],
		]),
	);

	function reset(): void {
		name = '';
		whId = '';
		whBucket = '';
		adminEdit = null;
		error = null;
		made = null;
	}

	function close(): void {
		open = false;
		if (made === null) adminEdit = null;
		else {
			// The project stands: the page behind lists it, and its first warehouse is made on its own page.
			reset();
			oncreated?.();
		}
	}

	async function create(): Promise<void> {
		const project = name.trim();
		const wh = whId.trim();
		const bucket = whBucket.trim() || null;
		const adminUser = admin.trim();
		if (busy || !project || !wh) return;
		busy = true;
		error = null;
		try {
			// First, because the catalog refuses a warehouse whose project it does not know (404).
			if (made !== project) {
				const res = await createProject({ id: project, name: project });
				if (!res.ok) {
					const why = writeFailed(res, {
						act: 'create a project',
						maybe: `the project ${project} may have been made`,
						rule: 'only an admin of the estate may',
						repeatable: true,
					});
					error = unconfirmed(res) ? why : `The project ${project} was not made. ${why}`;
					return;
				}
				made = project;
			}
			const first = await createWarehouse({ id: wh, project, bucket });
			if (!first.ok) {
				const why = writeFailed(first, {
					act: 'create a warehouse in it',
					maybe: `its warehouse ${wh} may have been made too`,
					rule: 'only an admin of the project may',
					repeatable: true,
				});
				error = `The project ${project} is made${unconfirmed(first) ? '' : `, but not its warehouse ${wh}`}. ${why}`;
				return;
			}
			const granted = adminUser
				? await writeTuple({ user: adminUser, relation: 'admin', object: `project:${project}` })
				: null;
			made = null;
			reset();
			open = false;
			oncreated?.();
			if (granted === null || granted.ok) {
				toast.success(`Created the project ${project}`, {
					description: `Its first warehouse is ${wh}.`,
				});
			} else {
				const why = writeFailed(granted, {
					act: 'make somebody else its admin',
					maybe: 'its other admin may have been added',
					rule: 'only an admin of the project may',
				});
				toast.warning(
					`Created the project ${project}${unconfirmed(granted) ? '' : ', without its other admin'}`,
					{ description: `${why} You can add an admin on its Members page.` },
				);
			}
		} finally {
			busy = false;
		}
	}
</script>

<Dialog.Root
	bind:open={
		() => open,
		unlessBusy(
			() => busy,
			(next) => {
				if (!next) close();
			},
		)
	}
>
	<Dialog.Content>
		<Dialog.Title>New project</Dialog.Title>
		<Dialog.Description>
			You become its admin, and it gets its first warehouse, where its namespaces and tables go.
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
					<Input {...control} bind:value={name} placeholder="acme" disabled={made !== null} />
				{/snippet}
			</Field.Root>
			<Field.Group>
				<Field.Root label="Name of its first warehouse">
					{#snippet children(control)}
						<Input {...control} bind:value={whId} placeholder="acme-wh" />
					{/snippet}
				</Field.Root>
				<Field.Root label="Bucket" description="The warehouse’s name when left empty.">
					{#snippet children(control)}
						<Input {...control} bind:value={whBucket} />
					{/snippet}
				</Field.Root>
			</Field.Group>
			<Field.Root
				label="Its admin"
				description="A person’s key. Leave it empty to be the only admin."
			>
				{#snippet children(control)}
					<Input
						{...control}
						bind:value={() => admin, (next) => (adminEdit = next ?? '')}
						placeholder="user:alice"
					/>
				{/snippet}
			</Field.Root>
			{#if error}
				<Alert.Root live="assertive" variant="destructive" size="sm" class="text-sm"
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
					{busy ? 'Creating…' : made === null ? 'Create project' : 'Create its warehouse'}
				</Button>
			</div>
			{#if createHint}<p class="text-muted-foreground text-right text-xs" id="project-create-hint">
					{createHint}
				</p>{/if}
		</form>
	</Dialog.Content>
</Dialog.Root>
