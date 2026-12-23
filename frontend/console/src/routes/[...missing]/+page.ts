import { error } from '@sveltejs/kit';
import type { PageLoad } from './$types';

/** Every address no other route matches. Without this route the sign-in's return to such an address would be refused. */
export const load: PageLoad = ({ url }) => {
	error(404, { message: `Nothing in the console has the address ${url.pathname}.` });
};
