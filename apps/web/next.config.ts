import { fileURLToPath } from "node:url";
import type { NextConfig } from "next";

const isDev = process.env.NODE_ENV === "development";
// Vercel injects its toolbar into Preview deployments only.
const isVercelPreview = process.env.VERCEL_ENV === "preview";

/** The origin of an absolute URL; relative values (same origin) and blanks give null. */
function originOf(value: string | undefined): string | null {
  if (!value) return null;
  try {
    return new URL(value).origin;
  } catch {
    return null;
  }
}

// Mirror the defaults in src/lib/api.ts and src/components/ItineraryMap.tsx.
const apiOrigin = originOf(
  process.env.NEXT_PUBLIC_API_URL ?? (process.env.NODE_ENV === "production" ? undefined : "http://localhost:8000"),
);
const tileOrigin = originOf(process.env.NEXT_PUBLIC_OSM_TILE_URL ?? "https://tile.openstreetmap.org/{z}/{x}/{y}.png");
const sentryOrigin = originOf(process.env.NEXT_PUBLIC_SENTRY_DSN);
// Vercel Analytics and Speed Insights load debug scripts from here outside production.
const vercelScripts = "https://va.vercel-scripts.com";

function directive(name: string, ...sources: (string | null | false)[]) {
  return [name, ...sources.filter(Boolean)].join(" ");
}

// Next.js's documented no-nonce policy: inline scripts stay allowed so pages can be
// statically rendered, but scripts, connections, and frames are limited to known hosts.
const contentSecurityPolicy = [
  directive("default-src", "'self'"),
  directive("script-src", "'self'", "'unsafe-inline'", isDev && "'unsafe-eval'", vercelScripts, isVercelPreview && "https://vercel.live"),
  directive("style-src", "'self'", "'unsafe-inline'", isVercelPreview && "https://vercel.live"),
  directive("img-src", "'self'", "data:", "blob:", tileOrigin, isVercelPreview && "https://vercel.live", isVercelPreview && "https://vercel.com"),
  directive("font-src", "'self'", "data:", isVercelPreview && "https://vercel.live", isVercelPreview && "https://assets.vercel.com"),
  directive("connect-src", "'self'", apiOrigin, tileOrigin, sentryOrigin, vercelScripts, isVercelPreview && "https://vercel.live", isVercelPreview && "wss://ws-us3.pusher.com"),
  directive("worker-src", "'self'", "blob:"),
  directive("frame-src", isVercelPreview ? "https://vercel.live" : "'none'"),
  directive("object-src", "'none'"),
  directive("base-uri", "'self'"),
  directive("form-action", "'self'"),
  directive("frame-ancestors", "'none'"),
].join("; ");

const securityHeaders = [
  { key: "Content-Security-Policy", value: contentSecurityPolicy },
  { key: "X-Frame-Options", value: "DENY" },
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
  // "Use my location" needs geolocation; nothing else is requested.
  { key: "Permissions-Policy", value: "geolocation=(self), camera=(), microphone=(), payment=(), usb=(), browsing-topics=()" },
];

const nextConfig: NextConfig = {
  allowedDevOrigins: ["127.0.0.1"],
  reactStrictMode: true,
  turbopack: {
    root: fileURLToPath(new URL("../../", import.meta.url)),
  },
  async headers() {
    return [{ source: "/:path*", headers: securityHeaders }];
  },
};

export default nextConfig;
