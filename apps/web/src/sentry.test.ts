import type { ErrorEvent } from "@sentry/nextjs";
import { describe, expect, it } from "vitest";
import { beforeBreadcrumb, beforeSend, beforeSendTransaction, type TransactionEvent } from "./sentry";

describe("Sentry privacy scrubber", () => {
  it("drops sensitive request and user fields and normalizes share IDs", () => {
    const event = {
      request: {
        url: "https://nycdiscover.vercel.app/share/abcdefghijklmnopqrstuv",
        data: { location_label: "Private origin" },
        cookies: { session: "secret" },
        headers: { authorization: "Bearer secret" },
        query_string: "token=secret",
      },
      user: { ip_address: "203.0.113.8" },
    } as unknown as ErrorEvent;

    const scrubbed = beforeSend(event);
    expect(scrubbed.request?.url).toBe("https://nycdiscover.vercel.app/share/:id");
    expect(scrubbed.request?.data).toBeUndefined();
    expect(scrubbed.request?.cookies).toBeUndefined();
    expect(scrubbed.request?.headers).toBeUndefined();
    expect(scrubbed.request?.query_string).toBeUndefined();
    expect(scrubbed.user).toBeUndefined();
  });
});

describe("Sentry breadcrumb and transaction scrubbers", () => {
  it("removes geocoder queries and share IDs from breadcrumbs", () => {
    const fetchCrumb = beforeBreadcrumb({
      category: "fetch",
      data: { url: "/api/v1/geocode?q=123%20Secret%20Street", method: "GET", "http.query": "q=123" },
    });
    expect(fetchCrumb.data).toEqual({ url: "/api/v1/geocode", method: "GET" });

    const navigation = beforeBreadcrumb({
      category: "navigation",
      data: { from: "/", to: "/share/abcdefghijklmnopqrstuv" },
    });
    expect(navigation.data?.to).toBe("/share/:id");

    const console = beforeBreadcrumb({ category: "console", message: "GET /api/v1/shares/abcdefghijklmnopqrstuv failed. Retry?" });
    expect(console.message).toBe("GET /api/v1/shares/:id failed. Retry?");
  });

  it("scrubs performance events, which skip beforeSend", () => {
    const event = {
      type: "transaction",
      transaction: "/share/abcdefghijklmnopqrstuv",
      request: { url: "https://nycdiscover.vercel.app/share/abcdefghijklmnopqrstuv?ref=x", query_string: "ref=x" },
      contexts: { trace: { data: { url: "/share/abcdefghijklmnopqrstuv?ref=x" } } },
      spans: [{ description: "GET /api/v1/geocode?q=Secret%20Street", data: { "http.url": "/api/v1/geocode?q=Secret", "http.query": "q=Secret" } }],
      breadcrumbs: [{ category: "fetch", data: { url: "/api/v1/geocode?q=Secret" } }],
      user: { ip_address: "203.0.113.8" },
    } as unknown as TransactionEvent;

    const scrubbed = beforeSendTransaction(event);
    expect(scrubbed.transaction).toBe("/share/:id");
    expect(scrubbed.request?.url).toBe("https://nycdiscover.vercel.app/share/:id");
    expect(scrubbed.request?.query_string).toBeUndefined();
    expect(scrubbed.contexts?.trace?.data?.url).toBe("/share/:id");
    expect(scrubbed.spans?.[0].description).toBe("GET /api/v1/geocode");
    expect(scrubbed.spans?.[0].data).toEqual({ "http.url": "/api/v1/geocode" });
    expect(scrubbed.breadcrumbs?.[0].data?.url).toBe("/api/v1/geocode");
    expect(scrubbed.user).toBeUndefined();
  });
});
