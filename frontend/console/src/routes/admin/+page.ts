import { redirect } from '@sveltejs/kit';

// Events is the only page under `/admin`.
export const load = () => redirect(307, '/admin/events');
