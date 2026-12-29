import { test, expect } from '@playwright/test';
import { getBaseUrl } from '../config/urls';

const STORAGE_KEY = 'queryweaver_ai_settings';

// Browsers keep the model name this app used to prefill, with or without its provider.
test.describe('Saved AI model', () => {
  const cases = [
    { vendor: 'openai', saved: 'gpt-4.1', expected: 'gpt-6.2-sol' },
    { vendor: 'google', saved: 'gemini/gemini-3-pro-preview', expected: 'gemini-helium' },
    { vendor: 'anthropic', saved: 'anthropic/claude-sonnet-4-5-20250929', expected: 'claude-sonnet-5-6' },
  ];

  for (const { vendor, saved, expected } of cases) {
    test(`${saved} becomes ${expected}`, async ({ page }) => {
      await page.addInitScript(
        ([key, value]) => localStorage.setItem(key, value),
        [STORAGE_KEY, JSON.stringify({ vendor, modelName: saved })],
      );
      await page.goto(getBaseUrl());
      // The app saves its settings again as it starts.
      await expect.poll(() => page.evaluate(
        key => JSON.parse(localStorage.getItem(key) ?? '{}').modelName, STORAGE_KEY,
      )).toBe(expected);
    });
  }
});
