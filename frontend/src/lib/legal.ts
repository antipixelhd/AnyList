export interface LegalConfig {
  operator_name: string; operator_address: string; contact_email: string; privacy_email: string;
  hosting_details: string; retention_details: string; transfer_details: string;
}
export const emptyLegalConfig: LegalConfig = {operator_name:'', operator_address:'', contact_email:'', privacy_email:'', hosting_details:'', retention_details:'', transfer_details:''};
export type LegalPublication = LegalConfig & {enabled: boolean};
let cached: Promise<LegalPublication> | undefined;
let expires = 0;
const RETRY_TTL = 5000;
// Development keeps the short retry window so edits and tests are visible.
// Production SSR can safely reuse a published disclosure for ten minutes.
const SUCCESS_TTL = process.env.NODE_ENV === 'production' ? 10 * 60 * 1000 : RETRY_TTL;

/** Public disclosures only. Share requests across footers; retry failures after five seconds. */
export function legalConfig(): Promise<LegalPublication> {
  if (cached && Date.now() < expires) return cached;
  // Keep the in-flight request shared immediately. The promise extends its
  // own lifetime after a successful response and retries quickly on failure.
  expires = Date.now() + RETRY_TTL;
  cached = (async () => {
    const empty = {...emptyLegalConfig, enabled:false};
    try {
      const response = await fetch(`http://127.0.0.1:${process.env.BACKEND_PORT || '7331'}/legal/config`, {signal:AbortSignal.timeout(1000)});
      if (!response.ok) return empty;
      const data = await response.json();
      const config = Object.fromEntries(Object.keys(emptyLegalConfig).map(key => [key, typeof data[key] === 'string' ? data[key] : ''])) as unknown as LegalConfig;
      config.privacy_email ||= config.contact_email;
      const result = data.enabled === true && !legalDraft(config) ? {...config, enabled:true} : empty;
      expires = Date.now() + (result.enabled ? SUCCESS_TTL : RETRY_TTL);
      return result;
    } catch { return empty; }
  })();
  cached.catch(() => { expires = Date.now() + RETRY_TTL; });
  return cached;
}
export function legalDraft(config: LegalConfig): boolean {
  return Object.keys(emptyLegalConfig).some(key => !config[key as keyof LegalConfig].trim());
}
export function legalHref(pathname: string, page: string): string {
  return `${pathname.startsWith('/dev/') ? '/dev' : ''}/${page}`;
}
