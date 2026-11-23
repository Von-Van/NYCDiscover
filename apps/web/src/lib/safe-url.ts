/**
 * Provider listings and shared plans supply link targets, so only absolute http(s)
 * URLs become anchors. Returns the original value so rendered hrefs stay unchanged.
 */
export function safeExternalUrl(value: string | null | undefined): string | null {
  if (!value) return null;
  try {
    const { protocol } = new URL(value);
    return protocol === "http:" || protocol === "https:" ? value : null;
  } catch {
    return null;
  }
}
