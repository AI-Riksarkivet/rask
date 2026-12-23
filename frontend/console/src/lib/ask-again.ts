/** The first wait. Each one after it is twice as long, up to the longest. */
const FIRST_WAIT_MS = 2000;
const LONGEST_WAIT_MS = 30_000;

/** Calls `ask` after a wait, and again after each longer one, until the function it returns is called. Nothing tells the
 *  console that an outage is over. */
export function askAgain(ask: () => void): () => void {
	let wait = FIRST_WAIT_MS;
	let timer = setTimeout(function again() {
		ask();
		wait = Math.min(wait * 2, LONGEST_WAIT_MS);
		timer = setTimeout(again, wait);
	}, wait);
	return () => clearTimeout(timer);
}
