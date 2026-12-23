<script lang="ts">
	// A picture, whole. The wheel, a double click, the buttons and the keys + and − enlarge it, 0 fits it again, and a drag or
	// the arrow keys move an enlarged one. Adapted from Baby UI's `lightbox` (https://github.com/kanakkholwal/baby-ui,
	// Apache-2.0).
	import { Maximize, Minus, Plus } from '@lucide/svelte';
	import { Button } from '@ui-kit/core/button';
	import type { Attachment } from 'svelte/attachments';
	import { showing } from './object-url.ts';
	import { clamped, FIT, fitted, zoomed, type Size, type View } from './zoom.ts';

	let {
		blob,
		alt,
		onmeasured,
		onbroken,
	}: {
		blob: Blob;
		alt: string;
		onmeasured: (size: Size) => void;
		/** The browser could not draw it. */
		onbroken: () => void;
	} = $props();

	const STEP = 1.4;
	/** How far an arrow key moves an enlarged picture, in px. */
	const PAN = 80;
	const MIDDLE = { x: 0, y: 0 };

	let natural = $state.raw<Size>({ w: 0, h: 0 });
	let stage = $state.raw<Size>({ w: 0, h: 0 });
	let wanted = $state.raw<View>(FIT);
	let drag = $state.raw<{ x: number; y: number; from: View } | null>(null);

	const base = $derived(fitted(natural, stage));
	const view = $derived(clamped(wanted, natural, base, stage));
	const enlarged = $derived(view.scale > 1);
	const percent = $derived(
		natural.w > 0 ? Math.round((100 * base.w * view.scale) / natural.w) : 100,
	);

	const zoomBy = (factor: number, point = MIDDLE): void => {
		wanted = zoomed(view, factor, point, { natural, base, stage });
	};
	const moveBy = (x: number, y: number): void => {
		wanted = { ...view, x: view.x + x, y: view.y + y };
	};

	function pointOf(event: MouseEvent, element: Element): { x: number; y: number } {
		const box = element.getBoundingClientRect();
		return {
			x: event.clientX - box.left - box.width / 2,
			y: event.clientY - box.top - box.height / 2,
		};
	}

	const measured: Attachment<HTMLElement> = (element) => {
		const watcher = new ResizeObserver(() => {
			stage = { w: element.clientWidth, h: element.clientHeight };
		});
		watcher.observe(element);
		// Svelte's own wheel handlers are passive, and this one keeps the page from scrolling.
		const onwheel = (event: WheelEvent): void => {
			event.preventDefault();
			zoomBy(Math.exp(-event.deltaY * 0.0015), pointOf(event, element));
		};
		element.addEventListener('wheel', onwheel, { passive: false });
		return () => {
			watcher.disconnect();
			element.removeEventListener('wheel', onwheel);
		};
	};

	const ARROWS: Readonly<Record<string, [number, number]>> = {
		ArrowLeft: [PAN, 0],
		ArrowRight: [-PAN, 0],
		ArrowUp: [0, PAN],
		ArrowDown: [0, -PAN],
	};

	/** Whether it had a use for the key. */
	export function press(key: string): boolean {
		const arrow = ARROWS[key];
		if (key === '+' || key === '=') zoomBy(STEP);
		else if (key === '-') zoomBy(1 / STEP);
		else if (key === '0') wanted = FIT;
		else if (arrow !== undefined && enlarged) moveBy(...arrow);
		else return false;
		return true;
	}

	function onpointerdown(event: PointerEvent & { currentTarget: HTMLElement }): void {
		if (!enlarged) return;
		event.currentTarget.setPointerCapture(event.pointerId);
		drag = { x: event.clientX, y: event.clientY, from: view };
	}
	function onpointermove(event: PointerEvent): void {
		if (drag === null) return;
		const { from, x, y } = drag;
		wanted = { ...from, x: from.x + event.clientX - x, y: from.y + event.clientY - y };
	}
	const drop = (): void => {
		drag = null;
	};
</script>

<div class="relative min-h-0 overflow-hidden">
	<!-- The keys and the buttons do all that the pointer does. -->
	<!-- svelte-ignore a11y_no_static_element_interactions -->
	<div
		class={[
			'bg-muted grid size-full place-items-center overflow-hidden rounded-md',
			enlarged && (drag === null ? 'cursor-grab' : 'cursor-grabbing'),
		]}
		data-testid="picture-stage"
		{@attach measured}
		{onpointerdown}
		{onpointermove}
		onpointerup={drop}
		onpointercancel={drop}
		ondblclick={(event) => {
			if (enlarged) wanted = FIT;
			else zoomBy(2.5, pointOf(event, event.currentTarget));
		}}
	>
		<img
			{alt}
			draggable="false"
			class="max-w-none select-none"
			style:width="{base.w}px"
			style:height="{base.h}px"
			style:transform="translate({view.x}px, {view.y}px) scale({view.scale})"
			{@attach showing(blob)}
			onload={(event) => {
				const { naturalWidth: w, naturalHeight: h } = event.currentTarget as HTMLImageElement;
				natural = { w, h };
				onmeasured(natural);
			}}
			onerror={onbroken}
		/>
	</div>
	<div
		class="bg-popover shadow-float absolute bottom-3 left-1/2 flex -translate-x-1/2 items-center gap-1 rounded-lg p-1"
	>
		<Button
			variant="ghost"
			size="icon-sm"
			aria-label="Smaller"
			disabled={!enlarged}
			onclick={() => zoomBy(1 / STEP)}><Minus aria-hidden="true" /></Button
		>
		<span class="w-12 text-center text-xs tabular-nums" data-testid="picture-scale">{percent}%</span
		>
		<Button variant="ghost" size="icon-sm" aria-label="Larger" onclick={() => zoomBy(STEP)}
			><Plus aria-hidden="true" /></Button
		>
		<Button
			variant="ghost"
			size="icon-sm"
			aria-label="Fit the window"
			disabled={!enlarged}
			onclick={() => (wanted = FIT)}><Maximize aria-hidden="true" /></Button
		>
	</div>
</div>
