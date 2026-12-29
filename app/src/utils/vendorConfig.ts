import type { AIVendor } from '@/contexts/SettingsContext';

export interface VendorConfig {
  value: AIVendor;
  label: string;
  keyPrefix: string;
  exampleModel: string;
}

export const AI_VENDORS: VendorConfig[] = [
  { value: 'openai', label: 'OpenAI', keyPrefix: 'sk-', exampleModel: 'gpt-6.2-sol' },
  { value: 'google', label: 'Google', keyPrefix: '', exampleModel: 'gemini-helium' },
  { value: 'anthropic', label: 'Anthropic', keyPrefix: 'sk-ant-', exampleModel: 'claude-sonnet-5-6' },
];

export const DEFAULT_MODEL = 'gpt-6.2-sol';

// Names this app used to prefill. Browsers saved them without the user choosing
// them, and the providers have retired them or are about to.
const FORMER_DEFAULT_MODELS: Record<AIVendor, string> = {
  openai: 'gpt-4.1',
  google: 'gemini-3-pro-preview',
  anthropic: 'claude-sonnet-4-5-20250929',
};

export function replaceFormerDefault(modelName: string, vendor: AIVendor): string {
  // The settings form also accepts names with the provider, like "gemini/...".
  const prefix = `${getVendorPrefix(vendor)}/`;
  const bareName = modelName.startsWith(prefix) ? modelName.slice(prefix.length) : modelName;
  if (bareName !== FORMER_DEFAULT_MODELS[vendor]) return modelName;
  return getVendorConfig(vendor)?.exampleModel ?? DEFAULT_MODEL;
}

const VENDOR_PREFIX_MAP: Record<AIVendor, string> = {
  openai: 'openai',
  google: 'gemini',
  anthropic: 'anthropic',
};

export function getVendorPrefix(vendor: AIVendor): string {
  return VENDOR_PREFIX_MAP[vendor] ?? vendor;
}

export function getVendorConfig(vendor: AIVendor): VendorConfig | undefined {
  return AI_VENDORS.find(v => v.value === vendor);
}

export function validateApiKeyFormat(key: string, vendor: AIVendor): string | null {
  if (!key.trim()) {
    return 'Please enter an API key';
  }

  const config = getVendorConfig(vendor);
  if (config?.keyPrefix && !key.startsWith(config.keyPrefix)) {
    return `Invalid API key format. ${config.label} keys should start with "${config.keyPrefix}"`;
  }

  return null;
}
