import { test as base, expect } from "@playwright/test";

// Existing reader tests exercise a signed-in administrator. Their per-page
// API mocks intentionally catch every path. Stub the preliminary session
// check in this browser context only. Auth tests use the base fixture.
export async function signedIn(page) {
  await page.addInitScript(() => {
    const fetch = window.fetch;
    window.fetch = (resource, options) => {
      if (resource === "/api/auth/accounts" && (!options?.method || options.method === "GET"))
        return Promise.resolve(Response.json({
          accounts: [{ id: 1, username: "tester", role: "admin" }],
          currentId: 1,
        }));
      if (resource === "/api/auth/session" && (!options?.method || options.method === "GET"))
        return Promise.resolve(Response.json({
          user: { id: 1, username: "tester", role: "admin" },
          setupRequired: false,
        }));
      return fetch(resource, options);
    };
  });
}

export const test = base.extend({
  page: async ({ page }, use) => {
    await signedIn(page);
    await use(page);
  },
});
export { expect };
