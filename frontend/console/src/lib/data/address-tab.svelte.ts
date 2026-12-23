import { goto } from '$app/navigation';
import { page } from '$app/state';

/** The tab of a page whose address names it (`?tab=`). It is read from the address and not kept beside it: state that an
 *  effect writes back to the address can lose a `?tab=` link on load. */
export type AddressTab = {
	/** The first tab when the address names none of the page's. */
	readonly active: string;
	select(tab: string): void;
};

export function addressTab(tabs: readonly [string, ...string[]]): AddressTab {
	return {
		get active() {
			const wanted = page.url.searchParams.get('tab');
			return tabs.find((tab) => tab === wanted) ?? tabs[0];
		},
		select(tab) {
			const url = new URL(page.url.href);
			if (tab === tabs[0]) url.searchParams.delete('tab');
			else url.searchParams.set('tab', tab);
			// eslint-disable-next-line svelte/no-navigation-without-resolve -- the current page's own URL with a new tab parameter
			void goto(url, { replace: true, reset: false });
		},
	};
}
