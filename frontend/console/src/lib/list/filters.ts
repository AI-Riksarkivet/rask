export type FilterOption = { value: string; label: string };
export type Filter = {
	/** The name its picks have in the list's address. */
	name: string;
	label: string;
	options: readonly FilterOption[];
};
