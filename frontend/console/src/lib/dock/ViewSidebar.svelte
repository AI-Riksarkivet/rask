<script lang="ts">
	/**
	 * The saved-views sidebar — select a view, or create one from the current arrangement.
	 *
	 * The modified marker beside the active view is the visible half of the decision `DockViews` makes:
	 * loading a view does NOT redirect autosave at it. Autosave keeps writing the implicit draft, and
	 * the view stays frozen until you press Save. Overwriting on every drag would mean you could never
	 * open a saved arrangement to LOOK at it without destroying it.
	 */
	import { Check, Plus, Save, Trash2 } from '@lucide/svelte';
	import * as Alert from '@riksarkivet/ui/alert';
	import { Button } from '@riksarkivet/ui/button';
	import * as Empty from '@riksarkivet/ui/empty';
	import { Input } from '@riksarkivet/ui/input';
	import type { DockViews } from './views.svelte.ts';

	interface Props {
		views: DockViews;
		onselect: (id: string) => void;
	}
	let { views, onselect }: Props = $props();

	let creating = $state(false);
	let draftName = $state('');

	async function create(): Promise<void> {
		if (draftName.trim() === '') return;
		if (await views.saveAs(draftName)) {
			draftName = '';
			creating = false;
		}
	}
</script>

<!-- Above the dock on a narrow screen (the workbench page stacks them): full width, and short enough
     to leave the panels the height. -->
<aside
	class="border-border bg-background flex w-[200px] flex-none flex-col gap-1 overflow-y-auto border-e p-2 max-md:max-h-36 max-md:w-auto max-md:border-e-0 max-md:border-b"
>
	<header class="flex items-center justify-between">
		<span class="text-muted-foreground text-[0.6875rem] tracking-[0.04em] uppercase">Views</span>
		<Button
			variant="ghost"
			size="icon-xs"
			title="Save the current arrangement as a new view"
			aria-label="New view"
			onclick={() => (creating = !creating)}
		>
			<Plus size={14} />
		</Button>
	</header>

	{#if creating}
		<form
			onsubmit={(e) => {
				e.preventDefault();
				void create();
			}}
		>
			<!-- The field appears on an explicit click, so focusing it is what the click asked for. -->
			<Input
				bind:value={draftName}
				type="text"
				class="h-7 text-[0.8125rem]"
				placeholder="Name this view…"
				aria-label="View name"
				autofocus
			/>
		</form>
	{/if}

	{#if views.lastError !== null}
		<Alert.Root live="assertive" variant="destructive" size="sm" class="text-[0.8125rem]"
			><Alert.Title>{views.lastError}</Alert.Title></Alert.Root
		>
	{/if}

	{#if views.phase === 'unreadable'}
		<!-- Never rendered as "no saved views": that reads as empty and invites the user to recreate
		     work that is still there. -->
		<Alert.Root variant="destructive" size="sm" class="text-[0.8125rem]">
			<Alert.Title>
				Your saved views could not be read ({views.detail}). They have not been changed.
			</Alert.Title>
		</Alert.Root>
		<Button
			variant="outline"
			size="xs"
			class="mx-0.5 self-start"
			disabled={views.busy}
			title="Discard the saved views that could not be read, so views can be saved again"
			onclick={() => void views.reset()}
		>
			Reset views
		</Button>
	{:else if views.views.length === 0}
		<Empty.Root size="sm" align="start" class="px-0.5 py-1">
			<Empty.Title>No saved views yet. Arrange the dock, then press +.</Empty.Title>
		</Empty.Root>
	{:else}
		<ul class="m-0 flex list-none flex-col gap-px p-0">
			{#each views.views as v (v.id)}
				{@const isActive = v.id === views.activeId}
				<li class="flex items-center gap-0.5">
					<Button
						variant={isActive ? 'secondary' : 'ghost'}
						size="sm"
						class="min-w-0 flex-1 justify-start"
						onclick={() => onselect(v.id)}
					>
						{#if isActive}<Check size={13} />{/if}
						<span class="truncate">{v.name}</span>
						<!-- The whole point of the state model, in one dot. -->
						{#if isActive && views.dirty}<span
								class="text-warning flex-none text-[9px]"
								title="Modified since it was saved">●</span
							>{/if}
					</Button>
					{#if isActive}
						<Button
							variant="ghost"
							size="icon-xs"
							title="Save the current arrangement into this view"
							aria-label="Save view"
							disabled={!views.dirty || views.busy}
							onclick={() => void views.save()}
						>
							<Save size={13} />
						</Button>
					{/if}
					<Button
						variant="ghost"
						size="icon-xs"
						title="Delete this view"
						aria-label="Delete view"
						disabled={views.busy}
						onclick={() => void views.remove(v.id)}
					>
						<Trash2 size={13} />
					</Button>
				</li>
			{/each}
		</ul>
	{/if}
</aside>
