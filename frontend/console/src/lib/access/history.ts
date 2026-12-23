// The questions asked on the access explorer lately, kept in this browser.
//
// An entry holds only the query string the address bar already showed. An answer must not be stored: every script on
// the origin can read localStorage.
import * as v from 'valibot';
import { questionIn, questionQuery, type Question } from './question.ts';

const KEY = 'rask.access.history.v1';
const MAX = 12;
/** What is kept: the query of each question. Anything else under the key reads as nothing asked. */
const KeptSchema = v.fallback(
	v.pipe(v.string(), v.parseJson(), v.array(v.string())),
	() => [] as string[],
);

/** `localStorage` throws where the browser refuses storage; the page then remembers nothing. */
function stored<T>(use: (store: Storage) => T, otherwise: T): T {
	try {
		return use(localStorage);
	} catch {
		return otherwise;
	}
}

export function loadHistory(): Question[] {
	const kept = v.parse(
		KeptSchema,
		stored((store) => store.getItem(KEY), null),
	);
	return kept
		.map((query) => questionIn(new URLSearchParams(query)))
		.filter((question) => question !== null)
		.slice(0, MAX);
}

/** Puts a question first and returns the new list. One asked before moves to the front. */
export function recordQuestion(question: Question): Question[] {
	const asked = questionQuery(question);
	const next = [question, ...loadHistory().filter((q) => questionQuery(q) !== asked)].slice(0, MAX);
	stored((store) => store.setItem(KEY, JSON.stringify(next.map(questionQuery))), undefined);
	return next;
}

export function clearHistory(): Question[] {
	stored((store) => store.removeItem(KEY), undefined);
	return [];
}
