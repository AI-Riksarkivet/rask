<script lang="ts">
	// A project's roles, with the controls the reader may use to create, describe, fill and delete them. A role that git
	// declares has none.
	import { ChevronRight, Pencil, Trash2 } from '@lucide/svelte';
	import ConfirmWrite from '#lib/ConfirmWrite.svelte';
	import { Button } from '@ui-kit/core/button';
	import * as Collapsible from '@ui-kit/core/collapsible';
	import * as Field from '@ui-kit/core/field';
	import { Input } from '@ui-kit/core/input';
	import * as Alert from '@ui-kit/core/alert';
	import * as Empty from '@ui-kit/core/empty';
	import { Spinner } from '@ui-kit/core/spinner';
	import { refusalReason } from '#lib/access/levels.ts';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import { gatesFor } from '#lib/remote/my-permissions.svelte.ts';
	import {
		createRole,
		deleteRole,
		describeRole,
		fetchProjectRoles,
		managedByGit,
		ROLE_DESCRIPTION_MAX,
		type ProjectRole,
	} from '#lib/remote/people.api.ts';
	import OneFieldDialog from '#lib/OneFieldDialog.svelte';
	import { refusedInWords, roleRefusedInWords } from './refused.ts';
	import RolePeople from './RolePeople.svelte';
	import WriteGateNote from './WriteGateNote.svelte';

	let { project }: { project: string } = $props();

	const read = $derived(fetchProjectRoles(project));
	const answer = $derived(read.current);
	const roles = $derived(
		answer?.ok ? [...answer.data].sort((a, b) => a.name.localeCompare(b.name)) : [],
	);

	const gates = gatesFor(
		() => ({ kind: 'project', id: project }),
		['can_create_role', 'can_read_assignments'],
	);
	/** Whether the reader is a security admin of the project, who holds every action on its roles. The catalog's
	 *  `my-permissions` answers nothing about a role itself. */
	const manageGate = $derived(gates.of('can_read_assignments'));
	const mayManage = $derived(manageGate.state === 'allowed');

	let name = $state('');
	let description = $state('');
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);

	async function create(): Promise<void> {
		const wanted = name.trim();
		if (busy || !wanted) return;
		busy = true;
		message = null;
		try {
			const res = await createRole({
				project,
				name: wanted,
				description: description.trim() || undefined,
			});
			if (res.ok) {
				message = { ok: true, text: `Created role ${wanted}.` };
				name = '';
				description = '';
			} else
				message = {
					ok: false,
					text: refusedInWords(res.status, res.detail, `Creating role ${wanted}`),
				};
		} finally {
			busy = false;
		}
	}

	/** The role whose description is being changed. */
	let describing = $state<ProjectRole | null>(null);
	async function describe(role: ProjectRole, text: string): Promise<string | null> {
		message = null;
		const res = await describeRole({
			project,
			role: role.id,
			name: role.name,
			description: text || null,
		});
		if (!res.ok)
			return refusedInWords(
				res.status,
				res.detail,
				`Changing the description of role ${role.name}`,
			);
		message = { ok: true, text: `Changed the description of role ${role.name}.` };
		return null;
	}

	/** The role whose delete is asked about. */
	let ending = $state.raw<ProjectRole | null>(null);
	function askDelete(role: ProjectRole): void {
		ending = role;
		message = null;
	}
	async function end(role: ProjectRole): Promise<void> {
		if (busy) return;
		busy = true;
		try {
			const res = await deleteRole({ project, role: role.id, name: role.name });
			if (res.ok)
				message = {
					ok: true,
					text: `Deleted role ${role.name} (${res.data.tuples_revoked} grants revoked).`,
				};
			else
				message = {
					ok: false,
					text: roleRefusedInWords(res.status, res.detail, `Deleting role ${role.name}`),
				};
		} finally {
			busy = false;
		}
	}
</script>

<section class="flex flex-col gap-3 text-[0.8125rem]" data-testid="project-roles">
	{#if answer === undefined}
		<Spinner label="Reading the roles…" showLabel />
	{:else if !answer.ok}
		<Alert.Root variant="warning" size="sm" data-testid="roles-unread">
			<Alert.Title>
				The roles of project <span class="font-mono">{project}</span> could not be listed: {refusalReason(
					answer.status,
					answer.detail,
				)}.
			</Alert.Title>
		</Alert.Root>
	{:else if roles.length === 0}
		<Empty.Root size="sm" align="start">
			<Empty.Description>This project has no role yet.</Empty.Description>
		</Empty.Root>
	{:else}
		<ul class="m-0 flex list-none flex-col gap-2 p-0">
			{#each roles as role (role.id)}
				{@const git = managedByGit(role)}
				<li class="border-border rounded-sm border px-3 py-2" data-testid="role-row">
					<Collapsible.Root>
						<div class="flex flex-wrap items-center gap-2">
							<Collapsible.Trigger
								class="group hover:text-foreground inline-flex items-center gap-1 text-sm"
							>
								<ChevronRight
									size={12}
									class="transition-transform group-data-[state=open]:rotate-90"
									aria-hidden="true"
								/>
								{role.name}
							</Collapsible.Trigger>
							{#if git}<DeclaredInGit reason={DECLARED_GRANT_REASON} />{/if}
							{#if role.description}
								<span class="text-muted-foreground">{role.description}</span>
							{/if}
							{#if mayManage && !git}
								<Button
									variant="ghost"
									size="xs"
									class="text-muted-foreground ml-auto"
									aria-label={`Describe role ${role.name}`}
									onclick={() => (describing = role)}
								>
									<Pencil size={12} /> describe
								</Button>
								<Button
									variant="ghost"
									size="xs"
									class="text-muted-foreground hover:text-destructive"
									disabled={busy}
									aria-label={`Delete role ${role.name}`}
									onclick={() => askDelete(role)}
								>
									<Trash2 size={12} /> delete
								</Button>
							{/if}
						</div>
						<Collapsible.Content class="flex flex-col gap-4 pt-3">
							<RolePeople {project} {role} {roles} manage={manageGate} />
						</Collapsible.Content>
					</Collapsible.Root>
				</li>
			{/each}
		</ul>
	{/if}

	<WriteGateNote gates={gates.all} />

	{#if gates.may('can_create_role')}
		<form
			class="flex flex-wrap items-end gap-2"
			aria-label="Create a role"
			onsubmit={(e) => {
				e.preventDefault();
				void create();
			}}
		>
			<Field.Root label="Role name" class="w-48">
				{#snippet children(control)}
					<Input {...control} class="text-[0.8125rem]" placeholder="stewards" bind:value={name} />
				{/snippet}
			</Field.Root>
			<Field.Root label="What it is for (optional)" class="min-w-0 flex-[1_1_220px]">
				{#snippet children(control)}
					<Input {...control} class="text-[0.8125rem]" bind:value={description} />
				{/snippet}
			</Field.Root>
			<Button size="sm" type="submit" disabled={busy || !name.trim()}>Create role</Button>
		</form>
	{/if}

	{#if message}
		<Alert.Root
			live={message.ok ? 'polite' : 'assertive'}
			variant={message.ok ? 'success' : 'destructive'}
			size="sm"
			data-testid="roles-message"
		>
			<Alert.Title>{message.text}</Alert.Title>
		</Alert.Root>
	{/if}
</section>

{#if describing}
	{@const role = describing}
	<OneFieldDialog
		title="Describe role {role.name}"
		explanation="What the role is for. Leave it empty for no description."
		label="Description"
		initial={role.description ?? ''}
		maxlength={ROLE_DESCRIPTION_MAX}
		action="Save description"
		save={(text) => describe(role, text)}
		onclose={() => (describing = null)}
	/>
{/if}

<ConfirmWrite
	bind:about={ending}
	title={({ name }) => `Delete role ${name}?`}
	actionLabel={() => 'Delete'}
	{busy}
	onconfirm={end}
>
	Whoever is in it leaves it, and every grant made to it is revoked.
</ConfirmWrite>
