<script lang="ts">
	import type { Attachment } from 'svelte/attachments';
	import { gsap } from 'gsap';
	import { cn } from '@ui-kit/core/utils';

	// A background of dots, in the text colour that the caller sets with a `text-*` class.

	interface Props {
		/** Horizontal spacing between dots. */
		width?: number;
		/** Vertical spacing between dots. */
		height?: number;
		/** Offset of the whole pattern. */
		x?: number;
		y?: number;
		/** Offset of a dot inside its cell. */
		cx?: number;
		cy?: number;
		/** Dot radius. */
		cr?: number;
		/** Fades a few dots in and out, unless the reader prefers reduced motion. */
		glow?: boolean;
		class?: string;
	}

	let {
		width = 16,
		height = 16,
		x = 0,
		y = 0,
		cx = 1,
		cy = 1,
		cr = 1,
		glow = false,
		class: className,
	}: Props = $props();

	// Two patterns with one id on a page would both be drawn as the same one.
	const uid = $props.id();
	const patternId = `dots-${uid}`;

	const GLOW_DOTS = 14;

	/** A random generator that gives the same dots on every mount. */
	function seeded(seed: number): () => number {
		let s = seed;
		return () => {
			s = (s * 1664525 + 1013904223) % 4294967296;
			return s / 4294967296;
		};
	}

	const glowDots = $derived.by(() => {
		const random = seeded(20260807);
		return Array.from({ length: GLOW_DOTS }, (_, i) => ({
			id: i,
			left: `${Math.round(random() * 100)}%`,
			top: `${Math.round(random() * 100)}%`,
			delay: random() * 6,
		}));
	});

	const breathe: Attachment<SVGElement> = (node) => {
		const mm = gsap.matchMedia();
		mm.add('(prefers-reduced-motion: no-preference)', () => {
			const dots = node.querySelectorAll('[data-glow-dot]');
			const tweens = [...dots].map((dot, i) =>
				gsap.to(dot, {
					opacity: 0.9,
					duration: 2.4,
					delay: Number((dot as SVGElement).dataset.delay ?? i * 0.3),
					repeat: -1,
					yoyo: true,
					ease: 'sine.inOut',
				}),
			);
			return () => tweens.forEach((t) => t.kill());
		});
		return () => mm.revert();
	};
</script>

<svg
	class={cn('pointer-events-none absolute inset-0 h-full w-full', className)}
	aria-hidden="true"
	{@attach glow ? breathe : () => {}}
>
	<defs>
		<pattern
			id={patternId}
			{width}
			{height}
			patternUnits="userSpaceOnUse"
			patternContentUnits="userSpaceOnUse"
			{x}
			{y}
		>
			<circle {cx} {cy} r={cr} fill="currentColor" />
		</pattern>
	</defs>
	<rect width="100%" height="100%" fill="url(#{patternId})" />
	{#if glow}
		{#each glowDots as dot (dot.id)}
			<circle
				data-glow-dot
				data-delay={dot.delay}
				cx={dot.left}
				cy={dot.top}
				r={cr * 1.6}
				fill="currentColor"
				opacity="0.15"
			/>
		{/each}
	{/if}
</svg>
