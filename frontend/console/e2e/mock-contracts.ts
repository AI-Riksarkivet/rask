// Both mock catalogs answer that a table has no contract, unless a test sets another answer.

const DESCRIBE = /^\/management\/v1\/table\/([^/]+)\/contract\/describe$/;

export function contractDoor(req: Request, url: URL): Response | null {
	const match = DESCRIBE.exec(url.pathname);
	if (!match || req.method !== 'POST') return null;
	const table = decodeURIComponent(match[1] ?? '');
	return Response.json({
		table,
		uuid: `uuid-${table}`,
		contract: null,
		set_by: null,
		set_at: null,
	});
}
