<script lang="ts">
	// A column between the menu and the page. Hidden, it leaves a strip with the button that brings it back.
	import { PanelLeftClose, PanelLeftOpen } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import type { Snippet } from 'svelte';
	import {
		DEFAULT_WIDTH,
		LEAST_WIDTH,
		mostWidth,
		type SidePaneState,
	} from './side-pane-state.svelte.ts';

	let {
		title,
		column,
		room,
		children,
	}: {
		title: string;
		column: SidePaneState;
		/** The width in pixels that the column and the page share. */
		room: number;
		children: Snippet;
	} = $props();

	const uid = $props.id();
	const most = $derived(mostWidth(room));
	const fit = (width: number) => Math.min(Math.max(width, LEAST_WIDTH), most);

	const STEP = 16;
	const BIG_STEP = 64;

	/** While the divider is held: where the drag began, and the width it has reached. */
	let drag = $state.raw<{ x: number; from: number; to: number } | null>(null);
	const width = $derived(fit(drag?.to ?? column.width));

	function resizeTo(next: number): void {
		const drawn = fit(next);
		// At the limit of a small window, the wider column that the reader set in a larger one is kept.
		if (drawn < most || column.width < most) column.resizeTo(drawn);
	}

	function grab(event: PointerEvent & { currentTarget: HTMLElement }): void {
		if (event.button !== 0) return;
		event.currentTarget.setPointerCapture(event.pointerId);
		drag = { x: event.clientX, from: width, to: width };
	}

	function pull(event: PointerEvent): void {
		if (drag) drag = { ...drag, to: fit(drag.from + event.clientX - drag.x) };
	}

	function release(): void {
		if (!drag) return;
		const { from, to } = drag;
		drag = null;
		if (to !== from) resizeTo(to);
	}

	function onkeydown(event: KeyboardEvent): void {
		const step = event.shiftKey ? BIG_STEP : STEP;
		const next = {
			ArrowLeft: width - step,
			ArrowRight: width + step,
			Home: LEAST_WIDTH,
			End: most,
		}[event.key];
		if (next === undefined) return;
		event.preventDefault();
		resizeTo(next);
	}
</script>

<nav
	aria-label={title}
	data-slot="side-pane"
	class={['border-border/60 flex min-h-0 shrink-0 flex-col border-r', { 'w-10': !column.open }]}
	style:width={column.open ? `${width}px` : undefined}
>
	<div
		class={[
			'flex h-11 shrink-0 items-center',
			column.open ? 'justify-between pr-2 pl-4' : 'justify-center',
		]}
	>
		{#if column.open}
			<!-- The landmark already has this name. -->
			<span aria-hidden="true" class="text-muted-foreground truncate text-[0.6875rem] uppercase"
				>{title}</span
			>
		{/if}
		<Button
			variant="ghost"
			size="icon-sm"
			class="text-muted-foreground hover:text-foreground aria-expanded:not-hover:bg-transparent"
			aria-label={title}
			aria-expanded={column.open}
			aria-controls={column.open ? uid : undefined}
			title={column.open ? `Hide ${title.toLowerCase()}` : `Show ${title.toLowerCase()}`}
			onclick={() => column.toggle()}
		>
			{#if column.open}<PanelLeftClose />{:else}<PanelLeftOpen />{/if}
		</Button>
	</div>
	{#if column.open}
		<div id={uid} class="min-h-0 flex-1 overflow-y-auto px-2 pb-4">
			{@render children()}
		</div>
	{/if}
</nav>
{#if column.open}
	<!-- Lies over the column's border, so it takes no room of its own. -->
	<!-- svelte-ignore a11y_no_interactive_element_to_noninteractive_role (a separator that takes the focus is a control) -->
	<button
		type="button"
		role="separator"
		aria-label="Width of {title.toLowerCase()}"
		aria-orientation="vertical"
		aria-controls={uid}
		aria-valuemin={LEAST_WIDTH}
		aria-valuemax={most}
		aria-valuenow={width}
		aria-valuetext="{width} pixels"
		title="Drag to resize, double-click to reset"
		data-dragging={drag !== null}
		class="group/divider focus-visible:ring-ring relative z-10 -mx-1.5 w-3 shrink-0 cursor-col-resize touch-none outline-none focus-visible:ring-2 focus-visible:ring-inset"
		onpointerdown={grab}
		onpointermove={pull}
		onpointerup={release}
		onlostpointercapture={release}
		ondblclick={() => resizeTo(DEFAULT_WIDTH)}
		{onkeydown}
	>
		<span
			aria-hidden="true"
			class="group-hover/divider:bg-field-line group-data-[dragging=true]/divider:bg-foreground absolute inset-y-0 left-1/2 w-px -translate-x-1/2 transition-colors duration-(--duration-fast) ease-(--ease-ui-out)"
		></span>
		<span
			aria-hidden="true"
			class="bg-field-line group-hover/divider:bg-foreground group-data-[dragging=true]/divider:bg-foreground absolute top-1/2 left-1/2 h-6 w-1 -translate-1/2 transition-colors duration-(--duration-fast) ease-(--ease-ui-out)"
		></span>
	</button>
{/if}
