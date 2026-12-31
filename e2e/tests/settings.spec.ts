import { test, expect } from '@playwright/test';
import { getBaseUrl } from '../config/urls';

const STORAGE_KEY = 'queryweaver_ai_settings';

// Browsers keep the model name this app used to prefill, with or without its provider.
// The same name under another vendor was typed in by the user, so it is kept.
test.describe('Saved AI model', () => {
  const cases = [
    { vendor: 'openai', saved: 'gpt-4.1', expected: 'gpt-6.2-sol' },
    { vendor: 'google', saved: 'gemini/gemini-3-pro-preview', expected: 'gemini-helium' },
    { vendor: 'anthropic', saved: 'anthropic/claude-sonnet-4-5-20250929', expected: 'claude-sonnet-5-6' },
    { vendor: 'openai', saved: 'openai/claude-sonnet-4-5-20250929', expected: 'openai/claude-sonnet-4-5-20250929' },
  ];

  for (const { vendor, saved, expected } of cases) {
    test(`${vendor}: ${saved} loads as ${expected}`, async ({ page }) => {
      await page.addInitScript(
        ([key, value]) => localStorage.setItem(key, value),
        [STORAGE_KEY, JSON.stringify({ vendor, modelName: saved, seeded: true })],
      );
      await page.goto(getBaseUrl());
      // The app saves its settings again as it starts, which drops "seeded".
      await expect.poll(() => page.evaluate(
        key => JSON.parse(localStorage.getItem(key) ?? '{}'), STORAGE_KEY,
      )).toEqual({ vendor, modelName: expected });
    });
  }
});
