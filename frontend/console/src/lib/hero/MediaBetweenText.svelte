<script lang="ts">
	import type { Attachment } from 'svelte/attachments';
	import { gsap } from 'gsap';
	import { on } from 'svelte/events';
	import { cn } from '@ui-kit/core/utils';

	// Two words that open to show an image between them. It uses only inline elements, so it may stand in a heading.

	interface Props {
		firstText: string;
		secondText: string;
		mediaSrc: string;
		/** Read out between the two words; leave it empty for a decoration. */
		alt?: string;
		/** The image's width in pixels on a screen of 640 px or more; `SMALL_FACTOR` of it on a smaller one. */
		targetWidth?: number;
		class?: string;
	}

	let {
		firstText,
		secondText,
		mediaSrc,
		alt = '',
		targetWidth = 100,
		class: className,
	}: Props = $props();

	/** The style below has the same factor. */
	const SMALL_FACTOR = 0.4;

	// The closed width is set in the style below: `gsap.from()` would show the image open for one frame first.
	// `small` and `large` together must match every width, because GSAP calls back only while some query matches, and
	// the image stays closed until it does.
	function openCurtain(target: number): Attachment<HTMLElement> {
		return (node) => {
			const mm = gsap.matchMedia();
			mm.add(
				{
					small: '(max-width: 639px)',
					large: '(min-width: 640px)',
					reduce: '(prefers-reduced-motion: reduce)',
				},
				(ctx) => {
					const { small = false, reduce = false } = ctx.conditions ?? {};
					const width = small ? Math.round(target * SMALL_FACTOR) : target;
					if (reduce) {
						gsap.set(node, { width });
						return;
					}
					gsap.fromTo(node, { width: 0 }, { width, duration: 1, delay: 0.1, ease: 'power4.out' });
				},
			);
			return () => mm.revert();
		};
	}

	// Moves only `y` and `rotate`, and `hoverLift` only `scale`, so that the two can run at once. The delay lets the
	// opening finish.
	const idleBob: Attachment<HTMLElement> = (node) => {
		const mm = gsap.matchMedia();
		mm.add('(prefers-reduced-motion: no-preference)', () => {
			const tl = gsap
				.timeline({ repeat: -1, yoyo: true, delay: 1.2 })
				.to(node, { y: -4, rotate: 2.5, duration: 1.8, ease: 'sine.inOut' });
			return () => tl.kill();
		});
		return () => mm.revert();
	};

	const hoverLift: Attachment<HTMLElement> = (node) => {
		const mm = gsap.matchMedia();
		mm.add('(prefers-reduced-motion: no-preference)', () => {
			const to = (vars: gsap.TweenVars) => gsap.to(node, { duration: 0.35, ...vars });
			const offEnter = on(node, 'pointerenter', () => to({ scale: 1.18, ease: 'back.out(2.5)' }));
			const offLeave = on(node, 'pointerleave', () => to({ scale: 1, ease: 'power2.out' }));
			return () => {
				offEnter();
				offLeave();
			};
		});
		return () => mm.revert();
	};
</script>

<span class={cn('inline-flex flex-row items-center justify-center', className)}>
	<span>{firstText}</span>
	<span
		class="curtain mx-1 shrink-0 cursor-pointer overflow-hidden rounded-lg sm:mx-1.5"
		style:--curtain-h="{targetWidth}px"
		{@attach openCurtain(targetWidth)}
		{@attach idleBob}
		{@attach hoverLift}
	>
		<img class="h-full w-full object-cover" src={mediaSrc} {alt} />
	</span>
	<span>{secondText}</span>
</span>

<style>
	/* Closed until `openCurtain` opens it. The height is fixed, so the line does not move while the width grows. */
	.curtain {
		width: 0;
		height: calc(var(--curtain-h) * 0.4);
	}

	@media (min-width: 640px) {
		.curtain {
			height: var(--curtain-h);
		}
	}
</style>
