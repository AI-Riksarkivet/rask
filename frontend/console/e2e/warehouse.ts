import type { components } from '../src/lib/api/generated/catalog';

type Warehouse = components['schemas']['WarehouseResponse'];

/** A warehouse of project `acme` as the catalog answers it. Its bucket has its name, and what is dropped in it can be
 *  restored for 7 days. */
export function warehouse(id: string, over: Partial<Warehouse> = {}): Warehouse {
	const bucket = over.bucket ?? id;
	return {
		id,
		project: 'acme',
		bucket,
		root_uri: `s3://${bucket}`,
		status: 'active',
		created_at: '2023-07-01T00:00:00Z',
		effective_delete_profile: { mode: 'soft', grace_days: 7 },
		...over,
	};
}
