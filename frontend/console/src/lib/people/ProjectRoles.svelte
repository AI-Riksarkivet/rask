<script lang="ts">
	// A project's roles (`GET /management/v1/projects/{id}/roles`): each by name with what it is for,
	// who is in it on opening it, and the writes the role doors take: create (`can_create_role` on the
	// project), add and remove assignees and delete (the project's security admin, whose
	// `can_read_assignments` the batch self-view answers: a role is no kind the self-view takes, and its
	// `can_manage_assignees` and `can_delete` are that same security admin's). Each write control renders
	// only where the reader's own verdict allows it, and a role git declares offers none.
	import { ChevronRight, Trash2 } from '@lucide/svelte';
	import { AlertDialog } from '@riksarkivet/ui/alert-dialog';
	import { Button, buttonVariants } from '@riksarkivet/ui/button';
	import * as Collapsible from '@riksarkivet/ui/collapsible';
	import { Input } from '@riksarkivet/ui/input';
	import { refusalReason } from '#lib/access/levels.ts';
	import DeclaredInGit, { DECLARED_GRANT_REASON } from '#lib/data/DeclaredInGit.svelte';
	import { gateOf, judge } from '#lib/remote/my-permissions.svelte.ts';
	import {
		createRole,
		deleteRole,
		fetchProjectRoles,
		managedByGit,
		type ProjectRole,
	} from '#lib/remote/people.api.ts';
	import RoleAssignees from './RoleAssignees.svelte';
	import WriteGateNote from './WriteGateNote.svelte';

	let { project }: { project: string } = $props();

	const read = $derived(fetchProjectRoles(project));
	const answer = $derived(read.current);
	const roles = $derived(
		answer?.ok ? [...answer.data].sort((a, b) => a.name.localeCompare(b.name)) : [],
	);

	/** The project's security admin: who fills, empties and ends its roles. */
	const SECURITY_ADMIN = 'can_read_assignments';
	const CREATE = 'can_create_role';
	$effect(() => {
		judge([{ kind: 'project', id: project, relations: [CREATE, SECURITY_ADMIN] }]);
	});
	const createGate = $derived(gateOf('project', project, [CREATE]));
	const manageGate = $derived(gateOf('project', project, [SECURITY_ADMIN]));
	const mayManage = $derived(manageGate.state === 'allowed');

	let name = $state('');
	let description = $state('');
	let busy = $state(false);
	let message = $state<{ ok: boolean; text: string } | null>(null);

	function failed(status: number, detail: string, what: string): void {
		message = {
			ok: false,
			text:
				status === 0
					? `Not confirmed: the catalog did not answer, so ${what} may have happened.`
					: `${what} was refused: ${refusalReason(status, detail)}.`,
		};
	}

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
			} else failed(res.status, res.detail, `Creating role ${wanted}`);
		} finally {
			busy = false;
		}
	}

	// The delete's confirm: ending a role revokes every grant made to it.
	let ending = $state<ProjectRole | null>(null);
	let confirmOpen = $state(false);
	function askDelete(role: ProjectRole): void {
		ending = role;
		message = null;
		confirmOpen = true;
	}
	async function confirmDelete(): Promise<void> {
		const role = ending;
		if (role === null || busy) return;
		busy = true;
		try {
			const res = await deleteRole({ project, role: role.id, name: role.name });
			if (res.ok)
				message = {
					ok: true,
					text: `Deleted role ${role.name} (${res.data.tuples_revoked} grants revoked).`,
				};
			else failed(res.status, res.detail, `Deleting role ${role.name}`);
		} finally {
			busy = false;
			confirmOpen = false;
			ending = null;
		}
	}
</script>

<section class="flex flex-col gap-3" data-testid="project-roles">
	{#if answer === undefined}
		<p class="text-muted-foreground text-xs">Reading the roles…</p>
	{:else if !answer.ok}
		<p class="text-muted-foreground text-xs" data-testid="roles-unread">
			The roles of project <span class="font-mono">{project}</span> could not be listed: {refusalReason(
				answer.status,
				answer.detail,
			)}.
		</p>
	{:else if roles.length === 0}
		<p class="text-muted-foreground text-xs">This project has no role yet.</p>
	{:else}
		<ul class="m-0 flex list-none flex-col gap-2 p-0">
			{#each roles as role (role.id)}
				{@const git = managedByGit(role)}
				<li class="border-border rounded-sm border px-3 py-2" data-testid="role-row">
					<Collapsible.Root>
						<div class="flex flex-wrap items-center gap-2">
							<Collapsible.Trigger
								class="hover:text-foreground inline-flex items-center gap-1 text-sm font-medium"
							>
								<ChevronRight size={12} aria-hidden="true" />
								{role.name}
							</Collapsible.Trigger>
							{#if git}<DeclaredInGit reason={DECLARED_GRANT_REASON} />{/if}
							{#if role.description}
								<span class="text-muted-foreground text-xs">{role.description}</span>
							{/if}
							{#if mayManage && !git}
								<Button
									variant="ghost"
									size="xs"
									class="text-muted-foreground hover:text-destructive ml-auto"
									disabled={busy}
									aria-label={`Delete role ${role.name}`}
									onclick={() => askDelete(role)}
								>
									<Trash2 size={12} /> delete
								</Button>
							{/if}
						</div>
						<Collapsible.Content class="pt-2">
							<RoleAssignees {project} {role} {roles} writable={mayManage && !git} />
						</Collapsible.Content>
					</Collapsible.Root>
				</li>
			{/each}
		</ul>
	{/if}

	<WriteGateNote gates={[createGate, manageGate]} />

	{#if createGate.state === 'allowed'}
		<form
			class="flex flex-wrap items-center gap-2"
			aria-label="Create a role"
			onsubmit={(e) => {
				e.preventDefault();
				void create();
			}}
		>
			<Input
				class="w-48 text-xs"
				placeholder="role name"
				aria-label="Role name"
				bind:value={name}
			/>
			<Input
				class="min-w-0 flex-[1_1_220px] text-xs"
				placeholder="what it is for (optional)"
				aria-label="Role description"
				bind:value={description}
			/>
			<Button size="sm" type="submit" disabled={busy || !name.trim()}>Create role</Button>
		</form>
	{/if}

	{#if message}
		<p
			class={['text-xs', message.ok ? 'text-success' : 'text-destructive']}
			role="status"
			data-testid="roles-message"
		>
			{message.text}
		</p>
	{/if}
</section>

<AlertDialog.Root bind:open={confirmOpen}>
	<AlertDialog.Content>
		<AlertDialog.Title>Delete role {ending?.name}</AlertDialog.Title>
		<AlertDialog.Description>
			This ends the role: who is in it leaves it, and every grant made to it is revoked.
		</AlertDialog.Description>
		<div class="flex justify-end gap-2">
			<AlertDialog.Cancel disabled={busy}>Cancel</AlertDialog.Cancel>
			<AlertDialog.Action
				class={buttonVariants({ variant: 'destructive' })}
				disabled={busy}
				onclick={confirmDelete}>Delete</AlertDialog.Action
			>
		</div>
	</AlertDialog.Content>
</AlertDialog.Root>
