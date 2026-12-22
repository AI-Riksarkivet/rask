/**
 * The ports of the browser tests; `admin/ports.ts` has those of `e2e/admin/`. No two may be equal: outside CI Playwright
 * uses a server that already listens on a port (`reuseExistingServer`), so a test would talk to the wrong one without an
 * error.
 */

/** The console with sign-in off. */
export const AUTH_OFF_PORT = 5293;
/** The console with sign-in on, for `home/`, `projects/`, `settings/` and `activity/`. */
export const AUTH_ON_PORT = 5288;
/** The mock catalog behind `AUTH_ON_PORT`. */
export const MOCK_CATALOG_PORT = 5287;
/** The mock issuer, which both consoles with sign-in on serve under `/oidc`. */
export const MOCK_OIDC_PORT = 5284;

export const AUTH_OFF = `http://localhost:${AUTH_OFF_PORT}`;
export const AUTH_ON = `http://localhost:${AUTH_ON_PORT}`;
export const MOCK_CATALOG = `http://localhost:${MOCK_CATALOG_PORT}`;
