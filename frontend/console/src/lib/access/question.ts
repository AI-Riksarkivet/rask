/** A question to the access explorer, and the addresses on the Users & roles page. */

export const ASKS = ['why', 'who', 'what'] as const;
export type Ask = (typeof ASKS)[number];

export type Question =
	| { ask: 'why'; user: string; relation: string; object: string }
	| { ask: 'who'; relation: string; object: string }
	| { ask: 'what'; user: string; relation: string; type: string };

/** The question an address asks, or `null` when it asks none or leaves a part of one out. */
export function questionIn(params: Pick<URLSearchParams, 'get'>): Question | null {
	const part = (name: string): string => params.get(name)?.trim() ?? '';
	const ask = part('q');
	const [user, relation, object, type] = [
		part('user'),
		part('relation'),
		part('object'),
		part('type'),
	];
	if (relation === '') return null;
	if (ask === 'why' && user && object) return { ask, user, relation, object };
	if (ask === 'who' && object) return { ask, relation, object };
	if (ask === 'what' && user && type) return { ask, user, relation, type };
	return null;
}

export function questionQuery({ ask, ...parts }: Question): string {
	return new URLSearchParams({ q: ask, ...parts }).toString();
}

// Each is a query on the page itself.

export const askHref = (question: Question): string => `?tab=explorer&${questionQuery(question)}`;

/** The graph of the grants around a node, named as the store names it, or by its catalog name. */
export const graphHref = (node: string): string =>
	`?${new URLSearchParams({ tab: 'explorer', from: node }).toString()}`;

/** Everything one person or account holds. */
export const personHref = (key: string): string =>
	`?${new URLSearchParams({ person: key }).toString()}`;
