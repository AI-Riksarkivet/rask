<script lang="ts" module>
	import type { ActivityEntryLike } from './nav-config.ts';

	type DayGroup = { key: string; heading: string; entries: ActivityEntryLike[] };

	const dayKey = (at: number): string => new Date(at).toDateString();

	/** `entries` must be newest first. */
	function groupByDay(entries: readonly ActivityEntryLike[], now: number): DayGroup[] {
		const today = dayKey(now);
		const yesterday = dayKey(now - 24 * 60 * 60 * 1000);
		const groups: DayGroup[] = [];
		for (const entry of entries) {
			const key = dayKey(entry.at);
			let group = groups.at(-1);
			if (group?.key !== key) {
				const heading =
					key === today
						? 'Today'
						: key === yesterday
							? 'Yesterday'
							: new Date(entry.at).toLocaleDateString(undefined, {
									weekday: 'long',
									month: 'short',
									day: 'numeric',
								});
				group = { key, heading, entries: [] };
				groups.push(group);
			}
			group.entries.push(entry);
		}
		return groups;
	}

	/** Whether the write may have been made all the same: nothing answered, or the server failed. */
	const unconfirmed = (entry: ActivityEntryLike): boolean =>
		!entry.ok && entry.status !== null && (entry.status === 0 || entry.status >= 500);

	function outcome(entry: ActivityEntryLike): string {
		if (entry.ok) return 'Succeeded';
		if (entry.status === null) return 'Failed';
		if (entry.status === 0) return 'Not confirmed (no answer)';
		return `${unconfirmed(entry) ? 'Not confirmed' : 'Failed'} (HTTP ${entry.status})`;
	}
</script>

<script lang="ts">
	import type { Snippet } from 'svelte';
	import { Bell, CircleCheck, CircleHelp, CircleX } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import * as Popover from '@ui-kit/core/popover';
	import { cn, formatZoned } from '@ui-kit/core/utils';
	import NothingHere from '#lib/NothingHere.svelte';

	// The bell and its panel: the writes the reader made in this console and how each ended.
	let {
		entries,
		unread,
		onopen,
		onclear,
		principal,
		clock = Date.now,
		class: className,
	}: {
		/** Newest first. */
		entries: readonly ActivityEntryLike[];
		/** How many entries were added since the panel was last opened. */
		unread: number;
		onopen?: () => void;
		onclear?: () => void;
		/** Draws a principal key. Without it the key is printed. */
		principal?: Snippet<[string]>;
		clock?: () => number;
		class?: string;
	} = $props();

	// Set when the panel opens, so that "Today" is right in a tab left open past midnight.
	let openedAt = $state(0);
	const groups = $derived(groupByDay(entries, openedAt));
	const badge = $derived(unread > 99 ? '99+' : String(unread));
</script>

<Popover.Root
	onOpenChange={(open) => {
		if (!open) return;
		openedAt = clock();
		onopen?.();
	}}
>
	<Popover.Trigger>
		{#snippet child({ props })}
			<Button
				{...props}
				variant="ghost"
				size="icon"
				class={cn('relative rounded-full', className)}
				aria-label={unread > 0 ? `Activity, ${unread} new` : 'Activity'}
			>
				<Bell class="size-4" aria-hidden="true" />
				{#if unread > 0}
					<span
						data-slot="activity-count"
						class="bg-destructive absolute -top-0.5 -right-0.5 flex h-4 min-w-4 items-center justify-center rounded-full px-1 text-[0.625rem] leading-none text-destructive-foreground tabular-nums"
					>
						{badge}
					</span>
				{/if}
			</Button>
		{/snippet}
	</Popover.Trigger>
	<!-- Bits UI sets `aria-haspopup="dialog"` on the trigger but no role on the content. -->
	<Popover.Content
		class="w-96 max-w-[calc(100vw-2rem)] p-0"
		align="end"
		role="dialog"
		aria-label="Activity"
	>
		<div class="border-border/60 flex items-center gap-2 border-b px-3 py-2">
			<p class="text-sm font-medium">Activity</p>
			<span class="text-muted-foreground text-xs">Your writes in this tab</span>
			<Button
				variant="ghost"
				size="xs"
				class="ml-auto"
				disabled={entries.length === 0}
				onclick={() => onclear?.()}
			>
				Clear
			</Button>
		</div>
		<div class="max-h-[60svh] overflow-y-auto" data-slot="activity-list">
			{#if entries.length === 0}
				<NothingHere>Nothing yet. What you change here is listed with its outcome.</NothingHere>
			{:else}
				{#each groups as group (group.key)}
					<section aria-label={group.heading}>
						<h3 class="text-muted-foreground bg-muted/40 px-3 py-1 text-xs">
							{group.heading}
						</h3>
						<ul class="divide-border/60 divide-y">
							{#each group.entries as entry (entry.id)}
								<li class="flex items-start gap-2.5 px-3 py-2.5" data-slot="activity-entry">
									{#if entry.ok}
										<CircleCheck class="text-success mt-0.5 size-4 shrink-0" aria-hidden="true" />
									{:else if unconfirmed(entry)}
										<CircleHelp class="text-warning mt-0.5 size-4 shrink-0" aria-hidden="true" />
									{:else}
										<CircleX class="text-destructive mt-0.5 size-4 shrink-0" aria-hidden="true" />
									{/if}
									<div class="min-w-0 flex-1">
										<p class="text-sm font-medium break-words">{entry.label}</p>
										{#if entry.principals?.length}
											<p class="flex flex-wrap gap-1 text-xs" data-slot="activity-principals">
												{#each entry.principals as key (key)}
													{#if principal}{@render principal(key)}{:else}<span class="font-mono"
															>{key}</span
														>{/if}
												{/each}
											</p>
										{/if}
										<time
											class="text-muted-foreground block text-xs tabular-nums"
											datetime={new Date(entry.at).toISOString()}
										>
											{formatZoned(entry.at)}
										</time>
										<p
											class={[
												'text-xs',
												entry.ok
													? 'text-success'
													: unconfirmed(entry)
														? 'text-foreground'
														: 'text-destructive-ink',
											]}
										>
											{outcome(entry)}
										</p>
										<!-- Where nothing answered, the detail is the browser's own error. -->
										{#if !entry.ok && entry.detail && entry.status !== 0}
											<p class="text-muted-foreground mt-0.5 text-xs break-words">
												{entry.detail}
											</p>
										{/if}
									</div>
								</li>
							{/each}
						</ul>
					</section>
				{/each}
			{/if}
		</div>
	</Popover.Content>
</Popover.Root>
