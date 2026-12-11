import { defineConfig, devices } from '@playwright/test'

/**
 * Playwright configuration for E2E testing.
 * See https://playwright.dev/docs/test-configuration
 */
export default defineConfig({
  testDir: './e2e',
  /* Run tests in files in parallel */
  fullyParallel: true,
  /* Fail the build on CI if you accidentally left test.only in the source code */
  forbidOnly: !!process.env.CI,
  /* Retry on CI only */
  retries: process.env.CI ? 2 : 0,
  /* Opt out of parallel tests on CI */
  workers: process.env.CI ? 1 : undefined,
  /* Reporter to use */
  reporter: 'html',
  /* Shared settings for all the projects below */
  use: {
    /* Base URL to use in actions like `await page.goto('/')` */
    baseURL: 'http://localhost:5173',
    /* Installed Google Chrome, never a bundled Playwright browser (BROWSER-STANDARD.md) */
    channel: 'chrome',
    /* Trace is the failure evidence; video needs a bundled ffmpeg build, so it stays off */
    trace: 'retain-on-failure',
    video: 'off',
    /* Screenshot on failure */
    screenshot: 'only-on-failure',
  },

  /* Installed Chrome only (BROWSER-STANDARD.md). channel is repeated in each project because a
   * device descriptor spread could otherwise drop it. */
  projects: [
    {
      name: 'chromium',
      use: { ...devices['Desktop Chrome'], channel: 'chrome' },
    },
    /* Test against a mobile viewport */
    {
      name: 'Mobile Chrome',
      use: { ...devices['Pixel 5'], channel: 'chrome' },
    },
  ],

  /* Run your local dev server before starting the tests */
  webServer: {
    command: 'npm run dev',
    url: 'http://localhost:5173',
    reuseExistingServer: !process.env.CI,
    timeout: 120 * 1000,
  },
})
