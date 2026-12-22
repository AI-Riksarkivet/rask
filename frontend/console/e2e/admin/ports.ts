/** The ports of the tests in `e2e/admin/`. They must differ from those in `../ports.ts`, which says why. */

/** The console with sign-in on. */
export const AUTH_ON_PORT = 5295;
/** The mock catalog behind it. */
export const MOCK_CATALOG_PORT = 5292;

export const AUTH_ON = `http://localhost:${AUTH_ON_PORT}`;
export const MOCK_CATALOG = `http://localhost:${MOCK_CATALOG_PORT}`;
