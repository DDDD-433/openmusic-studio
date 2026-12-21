import { test, expect } from '@playwright/test';

const GENERATION_TIMEOUT = 180000;
const START_TIMEOUT = 60000;

test('live ACE-Step generates, plays, switches versions and exports WAV', async ({ page }, testInfo) => {
  test.setTimeout(300000);

  const externalRequests: string[] = [];
  page.on('request', (request) => {
    let url: URL;
    try {
      url = new URL(request.url());
    } catch {
      return;
    }
    if (!['http:', 'https:', 'ws:', 'wss:'].includes(url.protocol)) return;
    if (!['127.0.0.1', 'localhost'].includes(url.hostname)) externalRequests.push(request.url());
  });

  await page.goto('/');
  await expect(page.locator('.backend-chip')).not.toContainText('API offline', { timeout: 60000 });

  const healthResponse = await page.request.get('/api/health');
  expect(healthResponse.ok()).toBe(true);
  const health = await healthResponse.json();
  test.skip(
    health.backends.music !== 'acestep',
    'The live acceptance spec requires the dedicated ACE-Step config.',
  );
  expect(health.backends.music).toBe('acestep');
  expect(health.backends.music_available).toBe(true);
  await expect(page.locator('.backend-chip')).toContainText('ACE-Step engine');

  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill(`Live ACE-Step acceptance ${Date.now()}`);
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  await expect(page.getByLabel('Current project')).toHaveValue(/.+/);

  await page.getByRole('button', { name: /Advanced settings/ }).click();
  const durationInput = page.locator('#duration');
  await durationInput.press('Home');
  await durationInput.press('ArrowRight');
  await durationInput.press('ArrowRight');
  await expect(durationInput).toHaveValue('20');
  await expect(page.locator('.duration-number')).toHaveText('20 sec');

  await page.getByLabel('Describe your song').fill(
    'warm analog synth arpeggio with soft tape hiss and a steady 92 BPM groove',
  );
  await page.getByRole('button', { name: /Generate song/ }).click();

  const generationCard = page.locator('.generation-card');
  await expect(generationCard).toBeVisible({ timeout: START_TIMEOUT });
  await expect(generationCard).toContainText(/Queued|Running/);
  expect(
    externalRequests,
    `external requests after page load: ${externalRequests.join(', ')}`,
  ).toEqual([]);

  await expect(page).toHaveURL(/\/songs\//, { timeout: GENERATION_TIMEOUT });
  await expect(page.getByRole('tab', { name: 'Version 1' })).toBeVisible({ timeout: GENERATION_TIMEOUT });

  const audio = page.locator('audio');
  await expect(audio).toHaveCount(1);
  await expect(audio).toHaveAttribute('src', /\/api\/assets\/.+\/file/);

  const playButton = page.getByRole('button', { name: /Play song|Pause song/ });
  await expect(playButton).toBeVisible();
  await playButton.click();
  if (await audio.evaluate((node: HTMLAudioElement) => node.paused)) {
    await page.getByRole('button', { name: /Play song/ }).click();
  }
  await expect.poll(
    () => audio.evaluate((node: HTMLAudioElement) => node.currentTime),
    { timeout: 30000 },
  ).toBeGreaterThan(0);

  await expect.poll(
    () => audio.evaluate((node: HTMLAudioElement) => Number.isFinite(node.duration) && node.duration > 0),
    { timeout: 30000 },
  ).toBe(true);
  const audioDuration = await audio.evaluate((node: HTMLAudioElement) => node.duration);
  expect(Number.isFinite(audioDuration)).toBe(true);
  expect(audioDuration).toBeGreaterThanOrEqual(10);
  expect(audioDuration).toBeLessThanOrEqual(30);

  await page.getByRole('button', { name: /New version/ }).first().click();
  await expect(generationCard).toBeVisible({ timeout: START_TIMEOUT });
  await expect(generationCard).toContainText(/Queued|Running/);

  const versionTwo = page.getByRole('tab', { name: 'Version 2' });
  await expect(versionTwo).toBeVisible({ timeout: GENERATION_TIMEOUT });
  await expect(versionTwo).toHaveAttribute('aria-selected', 'true');

  await page.getByRole('tab', { name: 'Version 1' }).click();
  await expect(page.getByRole('tab', { name: 'Version 1' })).toHaveAttribute('aria-selected', 'true');

  await page.getByRole('button', { name: '↧ Export', exact: true }).click();
  const downloadPromise = page.waitForEvent('download', { timeout: GENERATION_TIMEOUT });
  await page.getByRole('menuitem', { name: /WAV/ }).click();
  const download = await downloadPromise;
  const filename = download.suggestedFilename();
  expect(filename).toMatch(/\.wav$/);

  const stream = await download.createReadStream();
  expect(stream).not.toBeNull();
  let bytes = 0;
  for await (const chunk of stream!) bytes += chunk.length;
  expect(bytes).toBeGreaterThan(0);

  expect(
    externalRequests,
    `external requests during live run: ${externalRequests.join(', ')}`,
  ).toEqual([]);

  const screenshot = await page.screenshot({ fullPage: true });
  await testInfo.attach('p1-live-final.png', { body: screenshot, contentType: 'image/png' });
  await testInfo.attach('p1-live-evidence.json', {
    body: JSON.stringify({
      backend: health.backends,
      requestedDurationS: 20,
      audioDurationS: audioDuration,
      wavFilename: filename,
      wavBytes: bytes,
      externalRequests,
      finalUrl: page.url(),
    }, null, 2),
    contentType: 'application/json',
  });
});
