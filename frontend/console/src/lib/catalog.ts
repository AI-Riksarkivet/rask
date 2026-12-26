import type { components } from '#lib/api/generated/catalog.ts';

/** A project, its warehouses that the reader may see, and its admins, which are `[]` where authorization is off. */
export type ProjectSummary = components['schemas']['ProjectResponse'];

/** Whether the reader is a member of the project, or sees every project of the estate. The catalog names the admins to
 *  them, and answers none, without saying that they could not be read, to whoever only sees something in the project. */
export const seesAsMember = ({ admins, admins_unanswered }: ProjectSummary): boolean =>
	admins !== null || admins_unanswered === true;
