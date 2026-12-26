<script lang="ts">
	// What a project holds and who runs it, in one line under its name.
	import { principalKey } from '#lib/access/principal.ts';
	import { seesAsMember, type ProjectSummary } from '#lib/catalog.ts';
	import type { TablePlaces } from '#lib/data/table-places.ts';
	import { countOf, figure } from '#lib/plural.ts';
	import { warehousesInWords } from '#lib/projects.ts';
	import { principalLabel } from '#lib/remote/principal-names.svelte.ts';
	import { projectHref } from '#lib/scope.ts';
	import { listed, type Piece } from '#lib/sentence.ts';
	import Sentence from '#lib/Sentence.svelte';

	let {
		detail,
		places,
	}: {
		detail: ProjectSummary;
		/** `undefined` while the tables are counted. */
		places: TablePlaces | undefined;
	} = $props();

	const NAMED = 4;

	const { project, warehouses, admins } = $derived(detail);
	const counted = $derived.by((): Piece[] => {
		if (warehouses.length === 0 || places === undefined) return [];
		if (places.unread.length > 0 && places.tables === 0) return [];
		const words = countOf(places.tables, 'table');
		return [
			', ',
			{
				words: places.unread.length > 0 ? `at least ${words}` : words,
				href: projectHref(project, 'tables'),
			},
		];
	});
	const runBy = $derived.by((): Piece[] => {
		if (!seesAsMember(detail))
			return [' You are not a member, so you see only what you were given access to.'];
		if (admins === null) return [' Who runs it could not be read.'];
		if (admins.length === 0) return [' Nobody is its admin.'];
		const named = admins.slice(0, NAMED).map((admin): Piece => {
			const { text, title } = principalLabel(principalKey(admin));
			return { words: text, title };
		});
		const rest = admins.length - named.length;
		const more: Piece[] =
			rest > 0 ? [{ words: `${figure(rest)} more`, href: projectHref(project, 'members') }] : [];
		return [' Run by ', ...listed([...named, ...more]), '.'];
	});
</script>

<Sentence
	pieces={[
		{
			words: warehousesInWords(warehouses.length),
			href: projectHref(project, 'warehouses'),
		},
		...counted,
		'.',
		...runBy,
	]}
/>
