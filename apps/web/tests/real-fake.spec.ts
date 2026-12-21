import { test, expect } from '@playwright/test';

test('ACE-Step mode generates, plays, switches versions and exports through a local fake server', async ({ page }) => {
  await page.goto('/');
  await expect(page.locator('.backend-chip')).toContainText('ACE-Step engine', { timeout: 30000 });
  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill('ACE-Step integration');
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  await page.getByRole('link', { name: /Models/ }).click();
  const ace = page.locator('article').filter({ has: page.getByRole('heading', { name: 'ACE-Step 1.5', exact: true }) });
  await expect(ace.getByText(/Read and accept the archived license/)).toBeVisible({ timeout: 30000 });
  const acceptResponse = page.waitForResponse(
    (response) =>
      response.request().method() === 'POST'
      && response.url().includes('/api/models/ace-step-1.5/accept-license'),
  );
  await ace.getByRole('button', { name: 'Accept license' }).click();
  await ace.getByRole('button', { name: 'I have read and accept' }).click();
  expect((await acceptResponse).status()).toBe(200);
  await expect(ace.getByText(/License snapshot accepted for this archive hash/)).toBeVisible();
  await page.goto('/');
  await expect(page.locator('.backend-chip')).toContainText('ACE-Step engine', { timeout: 30000 });
  await page.getByRole('button', { name: /Advanced settings/ }).click();
  await page.getByRole('button', { name: 'Decrease variants' }).click();
  await page.getByLabel('Describe your song').fill('local test song');
  const generate = page.getByRole('button', { name: /Generate song/ });
  await expect(generate).toBeEnabled({ timeout: 30000 });
  await generate.click();
  await expect(page.locator('.generation-card')).toContainText(/Running|Queued/, { timeout: 15000 });
  await expect(page).toHaveURL(/\/songs\//, { timeout: 20000 });
  const audio = page.locator('audio');
  await expect(audio).toHaveCount(1);
  await page.getByRole('button', { name: /Play song|Pause song/ }).click();
  if (await audio.evaluate((node: HTMLAudioElement) => node.paused)) {
    await page.getByRole('button', { name: /Play song/ }).click();
  }
  await expect.poll(() => audio.evaluate((node: HTMLAudioElement) => node.currentTime)).toBeGreaterThan(0);
  await page.getByRole('button', { name: /New version/ }).first().click();
  await expect(page.getByRole('tab', { name: 'Version 2' })).toBeVisible({ timeout: 20000 });
  await page.getByRole('tab', { name: 'Version 1' }).click();
  await expect(page.getByRole('tab', { name: 'Version 1' })).toHaveAttribute('aria-selected', 'true');
  await page.getByRole('button', { name: '↧ Export', exact: true }).click();
  const download = page.waitForEvent('download');
  await page.getByRole('menuitem', { name: /WAV/ }).click();
  expect((await download).suggestedFilename()).toMatch(/\.wav$/);
});
