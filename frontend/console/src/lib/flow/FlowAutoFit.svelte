<script lang="ts">
	// Rendered INSIDE <SvelteFlow> so it can use the flow context (svelte-flow rule 5).
	// Re-frames the viewport whenever the node-set signature (`trigger`) changes — i.e. when nodes are
	// added/removed or the view switches — but NOT on every data poll, so it never fights a user pan/zoom.
	import { useNodesInitialized, useSvelteFlow, type FitViewOptions } from '@xyflow/svelte';
	import { tick, untrack } from 'svelte';
	import { on } from 'svelte/events';

	// `padding` is the caller's screen-space gutter (px per side) so the re-fit reserves the same
	// room for the floating overlays — toggle Panel, Controls, MiniMap — as the initial fitView.
	// `maxZoom` defaults to 1 — never scale a card ABOVE its natural size; a three-node estate used
	// to be blown up to fill the canvas, which read as "the graph is enormous". A caller whose canvas
	// is the page's main surface (the access explorer) may raise it a notch so a small graph does not
	// float in a sea of empty canvas.
	//
	// `floor` frames for READING rather than for the whole picture: the graph always fits the pane's
	// width, but a graph taller than the pane is not shrunk below `floor` to fit its height; it is
	// drawn from its top and the reader pans down. A tall tree fitted whole is a picture of boxes
	// whose labels nobody can read.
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

	/** The gutter, in screen pixels, `floor` framing keeps on each side. */
	const GUTTER = 16;

	/** Frame the graph in `pane`: the whole of it, or with a `floor`, its width and its top. */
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

	/** The flow's pane, once the anchor below has found it. */
	let paneEl = $state<HTMLElement | null>(null);

	$effect(() => {
		void trigger; // track the signature
		// Framing by the nodes' measured sizes needs them measured, and the pane found, first.
		if (floor !== undefined && (!initialized.current || paneEl === null)) return;
		const at = paneEl;
		tick().then(() => framePane(at, 400));
	});

	/**
	 * Re-fit when the CONTAINER resizes, until the user takes over.
	 *
	 * `fitView` frames the graph against whatever the pane measured at that instant. Mount it somewhere
	 * that is sized LATER — a dock panel, an inactive tab, a collapsed section — and the fit is computed
	 * against a box that is empty or wrong, and the bad zoom then sticks forever. Measured in the
	 * lakehouse dock: six real nodes, a live renderer, and a viewport pinned at `scale(0.1)` — a graph
	 * that is present, correct and completely invisible, which reads as "the panel is broken".
	 *
	 * Re-fitting on resize is also just right on its own terms: dragging a dock sash is an explicit
	 * request for a different amount of room, and a graph should use it.
	 *
	 * The `trigger` effect above deliberately does NOT fight a user's pan/zoom, and neither does this:
	 * the first pointer or wheel gesture on the pane retires the observer for good. Until then the
	 * viewport is still the framing this component chose, so re-deriving it costs the user nothing.
	 */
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
			// Coalesce a burst (a sash drag fires continuously) into one fit on the next frame, and
			// skip while the pane has no area — fitting against 0×0 is the bug this exists to avoid.
			cancelAnimationFrame(frame);
			frame = requestAnimationFrame(() => {
				if (userDrives || pane.clientWidth === 0 || pane.clientHeight === 0) return;
				void tick().then(() => framePane(pane, 0));
			});
		});
		observer.observe(pane);
		// `capture` so a gesture counts even when a node or an overlay swallows it. `on` rather than
		// addEventListener: it returns its own unsubscribe, which is what the teardown below wants.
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

<!-- A zero-box anchor: this component renders no UI, but it needs a node to find the flow pane from. -->
<span hidden {@attach refitOnResize}></span>
