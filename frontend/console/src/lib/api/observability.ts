import type { HandleClientError } from '@sveltejs/kit/hooks';

/** One unhandled error, as a flat JSON log line. */
export interface ErrorReport {
	app: string;
	message: string;
	/** Made per occurrence and shown to the person, so what they quote finds this line. */
	eventId: string;
	/** The route's id (`/table/[id]`), not the URL. */
	routeId: string | null;
	url: string;
	status?: number | undefined;
	stack?: string | undefined;
}

export type ErrorSink = (report: ErrorReport) => void;

export const consoleSink: ErrorSink = (report) => {
	console.error(`[console-error] ${JSON.stringify(report)}`);
};

/** What the person sees. Never the raw message, which can carry an upstream URL or a token fragment. */
const userMessage = (eventId: string) => `Something went wrong. Reference: ${eventId}`;

function toReport(
	app: string,
	error: unknown,
	event: { url: URL; route: { id: string | null } },
	status: number | undefined,
	eventId: string,
): ErrorReport {
	const err = error instanceof Error ? error : undefined;
	return {
		app,
		message: err?.message ?? String(error),
		eventId,
		routeId: event.route.id,
		// The sign-in callback's query holds the authorization code, which must not be logged.
		url: event.url.pathname + (event.url.pathname.startsWith('/auth/') ? '' : event.url.search),
		status,
		stack: err?.stack,
	};
}

/** The `handleError` hook. An app error (`error(status, message)`) passes through unreported, a framework
 *  error (a 404) is reported and keeps its message, and any other error's message is replaced. */
export function makeClientErrorHandler(
	app: string,
	sink: ErrorSink = consoleSink,
): HandleClientError {
	return (caught) => {
		if (caught.kind === 'app') return caught.error;
		const eventId = crypto.randomUUID();
		if (caught.kind === 'framework') {
			sink(toReport(app, caught.error.message, caught.event, caught.error.status, eventId));
			return caught.error;
		}
		// An unknown error renders as 500, SvelteKit's default for it.
		sink(toReport(app, caught.error, caught.event, 500, eventId));
		return { message: userMessage(eventId) };
	};
}
