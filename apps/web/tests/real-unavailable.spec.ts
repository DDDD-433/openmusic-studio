import { test, expect } from '@playwright/test';

test('real mode stays selected when ACE-Step is down', async ({ page }) => {
  await page.goto('/');
  const health = await (await page.request.get('/api/health')).json();
  expect(health.backends.music).toBe('acestep');
  expect(health.backends.music_available).toBe(false);
  await expect(page.locator('.backend-unavailable')).toContainText('local service is unavailable');
  await expect(page.locator('.backend-chip')).toContainText('ACE-Step unavailable');
  await expect(page.getByRole('button', { name: /Generate song/ })).toBeDisabled();
  const project = await (await page.request.post('/api/projects', { data: { name: 'offline' } })).json();
  const song = await page.request.post('/api/songs', { data: {
    project_id: project.id, title: 'Offline', prompt: 'test', model_id: 'ace-step-1.5',
  } });
  expect(song.status()).toBe(503);
  expect((await song.json()).error.message).toContain('not available');
});

test('unavailable ACE-Step can switch explicitly to mock mode and back', async ({ page }) => {
  await page.goto('/');
  await expect(page.locator('.backend-unavailable')).toBeVisible();

  await page.getByRole('button', { name: 'Check again' }).click();
  await expect(page.locator('.backend-unavailable')).toBeVisible();
  const retriedHealth = await (await page.request.get('/api/health')).json();
  expect(retriedHealth.backends.music).toBe('acestep');
  expect(retriedHealth.backends.music_available).toBe(false);

  await page.getByRole('button', { name: 'Use mock mode' }).click();
  await expect(page.locator('.backend-chip')).toContainText('Mock engine');
  await expect(page.locator('.backend-mock')).toBeVisible();
  const mockHealth = await (await page.request.get('/api/health')).json();
  expect(mockHealth.backends.music).toBe('mock');
  expect(mockHealth.backends.music_available).toBe(true);

  await page.getByRole('button', { name: 'Create project', exact: true }).first().click();
  await page.getByLabel('Project name').fill(`Mock connect test ${Date.now()}`);
  await page.getByRole('dialog').getByRole('button', { name: /Create project/ }).click();
  await expect(page.getByLabel('Current project')).not.toHaveValue('');
  await page.getByLabel('Describe your song').fill('Mock mode connection test');
  await expect(page.getByRole('button', { name: /Generate song/ })).toBeEnabled();

  await page.getByRole('button', { name: 'Connect ACE-Step' }).click();
  await expect(page.locator('.backend-unavailable')).toBeVisible();
  await expect(page.locator('.backend-chip')).toContainText('ACE-Step unavailable');
  const restoredHealth = await (await page.request.get('/api/health')).json();
  expect(restoredHealth.backends.music).toBe('acestep');
  expect(restoredHealth.backends.music_available).toBe(false);
});
