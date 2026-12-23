<script lang="ts">
	// The workbench's saved views. A view changes only when the reader saves it; until then a dot marks that the layout
	// on screen differs from it.
	import { Check, Plus, Save, Trash2 } from '@lucide/svelte';
	import * as Alert from '@ui-kit/core/alert';
	import { Button } from '@ui-kit/core/button';
	import { Input } from '@ui-kit/core/input';
	import type { DockViews } from './views.svelte.ts';
	import NothingHere from '#lib/NothingHere.svelte';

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

<aside
	class="border-border bg-background flex w-[200px] flex-none flex-col gap-1 overflow-y-auto border-e p-2"
>
	<header class="flex items-center justify-between">
		<span class="text-muted-foreground text-xs font-medium">Views</span>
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
			<Input
				bind:value={draftName}
				type="text"
				size="sm"
				placeholder="Name this view…"
				aria-label="View name"
				autofocus
			/>
		</form>
	{/if}

	{#if views.lastError !== null}
		<Alert.Root live="assertive" variant="destructive" size="sm" class="text-sm"
			><Alert.Title>{views.lastError}</Alert.Title></Alert.Root
		>
	{/if}

	{#if views.phase === 'unreadable'}
		<Alert.Root variant="destructive" size="sm" class="text-sm">
			<Alert.Title>
				Your saved views could not be read ({views.detail}). They have not been changed.
			</Alert.Title>
		</Alert.Root>
		<Button
			variant="secondary"
			size="xs"
			class="mx-0.5 self-start"
			disabled={views.busy}
			title="Discard the saved views that could not be read, so views can be saved again"
			onclick={() => void views.reset()}
		>
			Reset views
		</Button>
	{:else if views.views.length === 0}
		<NothingHere class="px-0.5 py-1"
			>No saved views yet. Arrange the dock, then press +.</NothingHere
		>
	{:else}
		<ul class="m-0 flex list-none flex-col gap-px p-0">
			{#each views.views as v (v.id)}
				{@const isActive = v.id === views.activeId}
				<li class="flex items-center gap-0.5">
					<Button
						variant="ghost"
						aria-pressed={isActive}
						size="sm"
						class="min-w-0 flex-1 justify-start"
						onclick={() => onselect(v.id)}
					>
						{#if isActive}<Check size={13} />{/if}
						<span class="truncate">{v.name}</span>
						{#if isActive && views.dirty}<span
								class="bg-warning size-1.5 flex-none rounded-full"
								title="Modified since it was saved"
							></span>{/if}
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
