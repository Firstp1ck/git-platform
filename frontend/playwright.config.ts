import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./tests",
  testMatch: "**/*.spec.ts",
  workers: 1,
  timeout: 15000,
  use: {
    headless: true,
    browserName: "chromium",
    baseURL: "http://127.0.0.1:8000",
    viewport: { width: 1280, height: 820 },
  },
});
