import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig, devices } from '@playwright/test';

const configDir = path.dirname(fileURLToPath(import.meta.url));
const videoFfmpegShim = path.join(configDir, 'tests/fixtures/video-ffmpeg/ffmpeg.bat');

export default defineConfig({
  testDir: './tests',
  testIgnore: ['real-unavailable.spec.ts', 'real-fake.spec.ts', 'real-live.spec.ts'],
  reporter: 'list',
  use: { baseURL: 'http://127.0.0.1:5173', trace: 'retain-on-failure' },
  projects: [{ name: 'chromium', use: { ...devices['Desktop Chrome'] } }],
  webServer: {
    command: 'pnpm --dir ../.. dev',
    url: 'http://127.0.0.1:5173',
    env: {
      OPENMUSIC_DATA_DIR: './storage/playwright',
      OPENMUSIC_MUSIC_BACKEND: 'mock',
      OPENMUSIC_TTS_BACKEND: 'mock',
      OPENMUSIC_FFMPEG_PATH: videoFfmpegShim,
      OPENMUSIC_VIDEO_SHIM_SECONDS: '0.15',
    },
    reuseExistingServer: false,
    timeout: 30000,
  },
});
