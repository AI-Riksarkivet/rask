import { onDestroy } from 'svelte';
import { SvelteURLSearchParams } from 'svelte/reactivity';
import type { PaginationState, SortingState } from '@ui-kit/core/data-table';
import { beforeNavigate, goto } from '$app/navigation';
import { page } from '$app/state';

const PAGE_SIZE = 25;

/** How long typing must pause before the search is taken. */
const PAUSE_MS = 200;

/** Where a list keeps what it is narrowed to. A name given no values is taken away. */
type Params = {
	all(name: string): readonly string[];
	put(changes: Readonly<Record<string, readonly string[]>>): Promise<void>;
};

function put(
	params: URLSearchParams,
	changes: Readonly<Record<string, readonly string[]>>,
): URLSearchParams {
	for (const [name, values] of Object.entries(changes)) {
		params.delete(name);
		for (const value of values) params.append(name, value);
	}
	return params;
}

/** In the page's address, so that a link and the browser's Back bring the list as it was. The entry is replaced, or each
 *  change would be a page to go back through. */
function inAddress(): Params {
	// The address follows a moment after it is asked for, and a second click in that moment builds on the first.
	let asked = $state.raw<URL | null>(null);
	return {
		all: (name) => (asked ?? page.url).searchParams.getAll(name),
		async put(changes) {
			const from = asked ?? page.url;
			const url = new URL(from.href);
			put(url.searchParams, changes);
			if (url.href === from.href) return;
			asked = url;
			try {
				// eslint-disable-next-line svelte/no-navigation-without-resolve -- the current page's own URL with other parameters
				await goto(url, { replace: true, reset: false });
			} finally {
				if (asked === url) asked = null;
			}
		},
	};
}

function inMemory(): Params {
	const params = new SvelteURLSearchParams();
	return {
		all: (name) => params.getAll(name),
		async put(changes) {
			put(params, changes);
		},
	};
}

/** What a list is searched for, narrowed to and sorted by, and the page it is on: `?q=`, `?sort=rows` or `-rows`,
 *  `?page=` from 1, `?size=`, and the picks of each filter under the filter's own name. Make it while a component starts. */
export class ListView {
	readonly #params: Params;
	/** What was typed. `taken` once it stands in the parameters, which a Back can change afterwards. */
	#typing = $state.raw<{ text: string; taken: boolean } | null>(null);
	#timer: ReturnType<typeof setTimeout> | undefined;

	/** `memory` for a panel that shares its page's address with others. */
	constructor(where: 'address' | 'memory' = 'address') {
		this.#params = where === 'address' ? inAddress() : inMemory();
		onDestroy(() => clearTimeout(this.#timer));
		if (where === 'memory') return;
		beforeNavigate(({ type, to }) => {
			if (type !== 'popstate' && to?.url.pathname === page.url.pathname) return;
			// A search taken while the reader is on their way elsewhere would bring them back.
			clearTimeout(this.#timer);
			this.#typing = null;
		});
	}

	/** What is searched for, once the typing has paused. */
	get q(): string {
		return this.#params.all('q')[0] ?? '';
	}

	/** What stands in the search field. */
	get typed(): string {
		const typing = this.#typing;
		return typing === null || (typing.taken && typing.text.trim() !== this.q)
			? this.q
			: typing.text;
	}

	type(text: string): void {
		this.#typing = { text, taken: false };
		clearTimeout(this.#timer);
		this.#timer = setTimeout(async () => {
			await this.#params.put({ q: text.trim() ? [text.trim()] : [], page: [] });
			if (this.#typing?.text === text) this.#typing = { text, taken: true };
		}, PAUSE_MS);
	}

	picks(filter: string): readonly string[] {
		return this.#params.all(filter);
	}

	pick(changes: Readonly<Record<string, readonly string[]>>): void {
		void this.#params.put({ ...changes, page: [] });
	}

	get sorting(): SortingState {
		const sort = this.#params.all('sort')[0];
		if (!sort) return [];
		const desc = sort.startsWith('-');
		return [{ id: desc ? sort.slice(1) : sort, desc }];
	}

	sort([by]: SortingState): void {
		void this.#params.put({ sort: by ? [`${by.desc ? '-' : ''}${by.id}`] : [], page: [] });
	}

	/** `pageIndex` can lie past the last page, since the address is anybody's and rows go. */
	get pagination(): PaginationState {
		const whole = (name: string, otherwise: number): number => {
			const n = Number(this.#params.all(name)[0]);
			return Number.isInteger(n) && n > 0 ? n : otherwise;
		};
		return { pageIndex: whole('page', 1) - 1, pageSize: whole('size', PAGE_SIZE) };
	}

	turn({ pageIndex, pageSize }: PaginationState): void {
		void this.#params.put({
			page: pageIndex > 0 ? [String(pageIndex + 1)] : [],
			size: pageSize === PAGE_SIZE ? [] : [String(pageSize)],
		});
	}
}
