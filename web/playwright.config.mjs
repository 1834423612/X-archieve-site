import { defineConfig } from "@playwright/test";

const port = Number(process.env.READER_TEST_PORT || 38810);
export default defineConfig({
  testDir: "./tests",
  timeout: 30000,
  use: {
    baseURL: `http://127.0.0.1:${port}`,
    viewport: { width: 1440, height: 960 },
    trace: "retain-on-failure",
  },
  webServer: {
    command: `npm run start -- --port ${port}`,
    url: `http://127.0.0.1:${port}`,
    reuseExistingServer: false,
    timeout: 30000,
  },
});
