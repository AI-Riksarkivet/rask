import { expect, test } from 'vitest';
import { arrange } from './arrange.ts';

const BOX = { width: 200, height: 46 };
const LABEL = { width: 40, height: 18 };

test.each([
	{ beside: 'above', held: ['role', 'warehouse'], quarter: 1 / 4 },
	{ beside: 'below', held: ['warehouse', 'role'], quarter: 3 / 4 },
])(
	'in a ring, the edge that runs back meets the facing sides $beside the one that runs forward',
	({ held, quarter }) => {
		const { nodes, routes } = arrange(
			['project', ...held].map((id) => ({ id, ...BOX })),
			[
				...held.map((id) => ({ id: `holds ${id}`, source: 'project', target: id })),
				{ id: 'admin', source: 'role', target: 'project' },
			].map((edge) => ({ ...edge, label: LABEL })),
		);

		const project = nodes.get('project');
		const role = nodes.get('role');
		if (project === undefined || role === undefined) throw new Error('a node was not placed');
		const ends = (id: string) => [routes.get(id)?.points.at(0), routes.get(id)?.points.at(-1)];

		expect(ends('holds role')).toEqual([
			{ x: project.x + BOX.width, y: project.y + BOX.height / 2 },
			{ x: role.x, y: role.y + BOX.height / 2 },
		]);
		expect(ends('admin')).toEqual([
			{ x: role.x, y: role.y + BOX.height * quarter },
			{ x: project.x + BOX.width, y: project.y + BOX.height * quarter },
		]);
	},
);
