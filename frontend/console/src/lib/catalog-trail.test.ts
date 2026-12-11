import { describe, expect, it } from 'vitest';

import { catalogPath, catalogTrail } from './catalog-trail';

describe('catalogPath', () => {
	it('names an object by its path, warehouse first, with no delimiter in sight', () => {
		expect(catalogPath('acme$bronze$e2e_crash_ds')).toBe('acme › bronze › e2e_crash_ds');
	});
});

describe('catalogTrail', () => {
	it('starts at the project and leads a table back through its namespace and its warehouse', () => {
		expect(
			catalogTrail('/projects/[project]/tables/[table]', {
				project: 'p1',
				table: 'acme$bronze$orders',
			})?.map((c) => [c.label, c.href, c.page]),
		).toEqual([
			['p1', '/projects/p1', true],
			['acme', '/projects/p1/warehouses/acme', true],
			['bronze', '/projects/p1/namespaces/acme%24bronze', true],
			['orders', '/projects/p1/tables/acme%24bronze%24orders', true],
		]);
	});

	it('gives each nested namespace a crumb of its own', () => {
		expect(
			catalogTrail('/projects/[project]/namespaces/[namespace]', {
				project: 'p1',
				namespace: 'acme$raw$audio',
			})?.map((c) => c.href),
		).toEqual([
			'/projects/p1',
			'/projects/p1/warehouses/acme',
			'/projects/p1/namespaces/acme%24raw',
			'/projects/p1/namespaces/acme%24raw%24audio',
		]);
	});

	it('names a project page after the project', () => {
		expect(
			catalogTrail('/projects/[project]/access', { project: 'p1' })?.map((c) => c.label),
		).toEqual(['p1', 'Access']);
	});

	it('starts what lies in the estate’s own warehouse at the Estate group', () => {
		expect(
			catalogTrail('/estate/tables/[table]', { table: 'lance_catalog$provenance$runs' })?.map(
				(c) => [c.label, c.page],
			),
		).toEqual([
			['Estate', false],
			['lance_catalog', true],
			['provenance', true],
			['runs', true],
		]);
	});

	it('leaves every other route to the path', () => {
		expect(catalogTrail('/settings/access', {})).toBeNull();
	});
});
