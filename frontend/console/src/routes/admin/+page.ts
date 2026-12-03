import { redirect } from '@sveltejs/kit';

// `/admin` is a GROUP, not a page: Events owns its one surface.
export const load = () => redirect(307, '/admin/events');
