import type { components } from '#lib/api/generated/catalog.ts';

/** One project's warehouses and its effective admins, `[]` when OpenFGA is off or unavailable. */
export type ProjectSummary = components['schemas']['ProjectResponse'];
