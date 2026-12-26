<script lang="ts">
	// Fits the graph to its pane when `trigger` changes, and when the pane is resized until the reader pans or zooms.
	// It must be rendered inside `<SvelteFlow>`.
	import { useSvelteFlow } from '@xyflow/svelte';
	import { tick, untrack } from 'svelte';
	import { on } from 'svelte/events';

	// The graph is not shrunk below the zoom `floor`: one still larger than the pane is drawn around the node `around`, and
	// the reader pans.
	let { trigger, floor, around }: { trigger: string; floor: number; around: string } = $props();
	const { getNodes, getNodesBounds, setViewport } = useSvelteFlow();

	/** Screen pixels kept free on each side. */
	const GUTTER = 16;

	function framePane(pane: HTMLElement, duration: number): void {
		const bounds = getNodesBounds(getNodes());
		if (bounds.width === 0 || bounds.height === 0) return;
		const byWidth = (pane.clientWidth - 2 * GUTTER) / bounds.width;
		const byHeight = (pane.clientHeight - 2 * GUTTER) / bounds.height;
		const zoom = Math.min(1, Math.max(Math.min(byWidth, byHeight), floor));
		const node = getNodesBounds([around]);

		/** The offset of one axis: the graph centred where it fits, else around the node. */
		const offset = (size: number, from: number, length: number, middle: number): number => {
			if (length * zoom <= size - 2 * GUTTER) return (size - length * zoom) / 2 - from * zoom;
			const atStart = GUTTER - from * zoom;
			const atEnd = size - GUTTER - (from + length) * zoom;
			return Math.max(atEnd, Math.min(atStart, size / 2 - middle * zoom));
		};
		const x = offset(pane.clientWidth, bounds.x, bounds.width, node.x + node.width / 2);
		const y = offset(pane.clientHeight, bounds.y, bounds.height, node.y + node.height / 2);
		void setViewport({ x, y, zoom }, { duration });
	}

	let paneEl = $state<HTMLElement | null>(null);

	/** The trigger last fitted for. */
	let fitted: string | null = null;

	$effect(() => {
		if (paneEl === null || trigger === fitted) return;
		fitted = trigger;
		const at = paneEl;
		void tick().then(() => framePane(at, 400));
	});

	/** Fits again on each resize, until the reader pans or zooms. Without it, a graph mounted before its pane has a
	 *  size, as in an inactive tab, keeps a zoom so small that nothing is visible. */
	function refitOnResize(anchor: HTMLElement) {
		const found = anchor.closest('.svelte-flow');
		if (!(found instanceof HTMLElement)) return;
		const pane: HTMLElement = found;
		untrack(() => (paneEl = pane));

		let userDrives = false;
		let frame = 0;
		const surrender = () => {
			userDrives = true;
		};

		const observer = new ResizeObserver(() => {
			if (userDrives) return;
			// One fit per frame, however often the observer fires.
			cancelAnimationFrame(frame);
			frame = requestAnimationFrame(() => {
				if (userDrives || pane.clientWidth === 0 || pane.clientHeight === 0) return;
				void tick().then(() => framePane(pane, 0));
			});
		});
		observer.observe(pane);
		// `capture`, because a node or an overlay may stop the event.
		const offPointer = on(pane, 'pointerdown', surrender, { capture: true });
		const offWheel = on(pane, 'wheel', surrender, { capture: true, passive: true });

		return () => {
			cancelAnimationFrame(frame);
			observer.disconnect();
			offPointer();
			offWheel();
		};
	}
</script>

<!-- Only there to find the flow's pane from. -->
<span hidden {@attach refitOnResize}></span>
