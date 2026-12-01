import { describe, expect, it } from 'vitest';

import { tablesByProject } from './home';

describe('tablesByProject', () => {
	it('counts each project’s tables, projects by name and the estate’s own last', () => {
		const projects: Record<string, string> = { acme: 'acme', beta: 'beta' };
		const rows = tablesByProject(
			[
				'lance_catalog$provenance$events',
				'beta$raw$d',
				'acme$raw$a',
				'acme$raw$b',
				'acme$curated$c',
			],
			(id) => projects[id.split('$')[0] ?? ''] ?? null,
		);
		expect(rows).toEqual([
			{ project: 'acme', total: 3 },
			{ project: 'beta', total: 1 },
			{ project: null, total: 1 },
		]);
	});
});
