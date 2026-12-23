import { describe, it, expect } from 'vitest';
import { pathCrumbs } from './breadcrumb.ts';

describe('pathCrumbs', () => {
	it('keeps the domain as the first crumb on a nested path', () => {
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
		// A namespace named `namespaces`.
		expect(pathCrumbs('/catalog/namespaces/namespaces').map((c) => c.id)).toEqual([
			'catalog',
			'catalog/namespaces',
			'catalog/namespaces/namespaces',
		]);
	});

	it('percent-decodes a segment for the label but keeps the href encoded', () => {
		const crumbs = pathCrumbs('/catalog/tables/silver%24features');
		expect(crumbs.at(-1)).toEqual({
			id: 'catalog/tables/silver%24features',
			label: 'silver$features',
			href: '/catalog/tables/silver%24features',
		});
		// A route parameter is a catalog name, so `acme-wh` does not become "Acme wh".
		expect(
			pathCrumbs('/catalog/warehouses/acme-wh', '/catalog/warehouses/[id]').map((c) => c.label),
		).toEqual(['Catalog', 'Warehouses', 'acme-wh']);
	});

	it('writes every segment as it is where the address matches no page', () => {
		expect(pathCrumbs('/projects/acme/nowhere', '/[...missing]').map((c) => c.label)).toEqual([
			'projects',
			'acme',
			'nowhere',
		]);
	});

	it('falls back to the raw segment when the escape is malformed', () => {
		// `decodeURIComponent` throws on a lone `%`.
		expect(pathCrumbs('/catalog/tables/100%').at(-1)?.label).toBe('100%');
	});

	it('returns no crumbs for the root path', () => {
		expect(pathCrumbs('/')).toEqual([]);
		expect(pathCrumbs('')).toEqual([]);
	});
});
