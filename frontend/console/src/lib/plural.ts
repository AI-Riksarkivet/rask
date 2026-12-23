/** `n` with its thousands apart: `1,240`. */
export const figure = (n: number): string => n.toLocaleString('en');

/** `n` and its noun: `1 grant`, `2 grants`. A noun that does not just add an s gives its plural. */
export const plural = (n: number, one: string, many = `${one}s`): string =>
	`${figure(n)} ${n === 1 ? one : many}`;
