import { defineConfig, devices } from '@playwright/test';

export default defineConfig({
  testDir: './tests',
  testMatch: 'real-unavailable.spec.ts',
  reporter: 'list',
  use: { baseURL: 'http://127.0.0.1:5173', trace: 'retain-on-failure' },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: 'pnpm --dir ../.. dev',
    url: 'http://127.0.0.1:5173',
    env: {
      OPENMUSIC_DATA_DIR: './storage/playwright-acestep',
      OPENMUSIC_MUSIC_BACKEND: 'acestep',
      ACESTEP_API_URL: 'http://127.0.0.1:1',
    },
    reuseExistingServer: false,
    timeout: 30000,
  },
});
