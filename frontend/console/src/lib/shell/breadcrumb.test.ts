import { describe, it, expect } from 'vitest';
import { pathCrumbs } from './breadcrumb.ts';

// Every path segment of the route is a crumb, the area first.
describe('pathCrumbs', () => {
	it('keeps the domain as the first crumb on a nested path', () => {
		// /catalog/tables -> Catalog > Tables (the domain must NOT be dropped)
		expect(pathCrumbs('/catalog/tables')).toEqual([
			{ id: 'catalog', label: 'Catalog', href: '/catalog' },
			{ id: 'catalog/tables', label: 'Tables', href: '/catalog/tables' },
		]);
	});

	it('yields a single domain crumb for a bare domain landing', () => {
		expect(pathCrumbs('/workbench')).toEqual([
			{ id: 'workbench', label: 'Workbench', href: '/workbench' },
		]);
	});

	it('keeps repeated segments unique', () => {
		// A namespace named `namespaces` repeats its route's segment.
		expect(pathCrumbs('/catalog/namespaces/namespaces').map((c) => c.id)).toEqual([
			'catalog',
			'catalog/namespaces',
			'catalog/namespaces/namespaces',
		]);
	});

	it('percent-decodes a segment for the label but keeps the href encoded', () => {
		// A table id reaches the URL encoded (silver$features -> silver%24features); the crumb must READ
		// as the id, while still linking to the path that resolves.
		const crumbs = pathCrumbs('/catalog/tables/silver%24features');
		expect(crumbs.at(-1)).toEqual({
			id: 'catalog/tables/silver%24features',
			label: 'silver$features',
			href: '/catalog/tables/silver%24features',
		});
		// A segment the route declares a parameter is a catalog name, printed as written even when it
		// looks like route words: no un-dashing, no casing.
		expect(
			pathCrumbs('/catalog/warehouses/acme-wh', '/catalog/warehouses/[id]').map((c) => c.label),
		).toEqual(['Catalog', 'Warehouses', 'acme-wh']);
		// A route group names no path segment, so it does not shift the pairing.
		expect(
			pathCrumbs('/catalog/warehouses/acme-wh', '/(lakehouse)/catalog/warehouses/[id]').map(
				(c) => c.label,
			),
		).toEqual(['Catalog', 'Warehouses', 'acme-wh']);
	});

	it('falls back to the raw segment when the escape is malformed', () => {
		// decodeURIComponent throws on a lone '%': the trail must still render.
		expect(pathCrumbs('/catalog/tables/100%').at(-1)?.label).toBe('100%');
	});

	it('returns no crumbs for the root path', () => {
		expect(pathCrumbs('/')).toEqual([]);
		expect(pathCrumbs('')).toEqual([]);
	});
});
