/** A piece of a sentence: plain words, or words or a moment that stand out, as a link where there is an address. The
 *  spaces belong to the plain words, because Svelte drops one at the edge of a block. */
export type Piece =
	| string
	| { words: string; title?: string | null; href?: string }
	| { at: string; href?: string };

/** `a, b and c`. */
export const listed = (items: readonly Piece[]): Piece[] =>
	items.flatMap((item, i) => (i === 0 ? [item] : [i === items.length - 1 ? ' and ' : ', ', item]));

/** Text with its full stop, which a detail from the catalog may have already. */
export const asSentence = (text: string): string => `${text}${/[.!?]$/.test(text) ? '' : '.'}`;
