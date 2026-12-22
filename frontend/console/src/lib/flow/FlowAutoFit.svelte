<script lang="ts">
	// Fits the graph to its pane when `trigger` changes, and when the pane is resized until the reader pans or zooms.
	// It must be rendered inside `<SvelteFlow>`.
	import { useNodesInitialized, useSvelteFlow, type FitViewOptions } from '@xyflow/svelte';
	import { tick, untrack } from 'svelte';
	import { on } from 'svelte/events';

	// With `floor`, the graph fits the pane's width but is not shrunk below that zoom to fit its height: a taller graph
	// is drawn from its top, and the reader pans down.
	let {
		trigger,
		padding = 0.22,
		maxZoom = 1,
		floor = undefined,
	}: {
		trigger: string;
		padding?: FitViewOptions['padding'];
		maxZoom?: number;
		floor?: number | undefined;
	} = $props();
	const { fitView, getNodes, getNodesBounds, setViewport } = useSvelteFlow();
	const initialized = useNodesInitialized();

	/** Screen pixels kept free on each side when `floor` is set. */
	const GUTTER = 16;

	function framePane(pane: HTMLElement | null, duration: number): void {
		if (floor === undefined || pane === null) {
			void fitView({ padding, duration, maxZoom });
			return;
		}
		const bounds = getNodesBounds(getNodes());
		if (bounds.width === 0 || bounds.height === 0) return;
		const width = pane.clientWidth - 2 * GUTTER;
		const height = pane.clientHeight - 2 * GUTTER;
		const byWidth = width / bounds.width;
		const byHeight = height / bounds.height;
		const zoom = Math.min(maxZoom, byWidth, Math.max(byHeight, floor));
		const x = (pane.clientWidth - bounds.width * zoom) / 2 - bounds.x * zoom;
		const tall = bounds.height * zoom > height;
		const y = tall
			? GUTTER - bounds.y * zoom
			: (pane.clientHeight - bounds.height * zoom) / 2 - bounds.y * zoom;
		void setViewport({ x, y, zoom }, { duration });
	}

	let paneEl = $state<HTMLElement | null>(null);

	$effect(() => {
		void trigger;
		// With `floor`, the fit is computed from the measured nodes and the pane.
		if (floor !== undefined && (!initialized.current || paneEl === null)) return;
		const at = paneEl;
		tick().then(() => framePane(at, 400));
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
