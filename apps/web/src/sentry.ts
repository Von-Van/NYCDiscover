import type { Breadcrumb, ErrorEvent, init } from "@sentry/nextjs";

// @sentry/nextjs does not re-export TransactionEvent, so take it from the init options.
type SentryOptions = NonNullable<Parameters<typeof init>[0]>;
export type TransactionEvent = Parameters<NonNullable<SentryOptions["beforeSendTransaction"]>>[0];

const SHARE_ID = /(\/shares?\/)[A-Za-z0-9_-]+/g;
// A "?" glued to a URL or path, plus everything up to the next whitespace or quote.
const QUERY = /(?<=\S)\?[^\s"'<>]+/g;
// Span and breadcrumb fields that carry raw query strings or fragments.
const QUERY_KEYS = ["http.query", "http.fragment", "query_string"];

/** Drop query strings and normalize share IDs inside a URL or log message. */
export function scrubText(value: string): string {
  return value.replace(SHARE_ID, "$1:id").replace(QUERY, "");
}

function scrubData(data: unknown) {
  if (!data || typeof data !== "object") return;
  const record = data as Record<string, unknown>;
  for (const key of QUERY_KEYS) delete record[key];
  for (const [key, value] of Object.entries(record)) {
    if (typeof value === "string") record[key] = scrubText(value);
  }
}

function scrubRequest(event: ErrorEvent | TransactionEvent) {
  if (event.request) {
    delete event.request.data;
    delete event.request.cookies;
    delete event.request.headers;
    delete event.request.query_string;
    if (event.request.url) event.request.url = scrubText(event.request.url);
  }
  delete event.user;
  event.breadcrumbs?.forEach(beforeBreadcrumb);
}

/** Fetch and navigation breadcrumbs carry typed geocoder queries and share URLs. */
export function beforeBreadcrumb(breadcrumb: Breadcrumb): Breadcrumb {
  if (breadcrumb.message) breadcrumb.message = scrubText(breadcrumb.message);
  scrubData(breadcrumb.data);
  return breadcrumb;
}

export function beforeSend(event: ErrorEvent): ErrorEvent {
  scrubRequest(event);
  return event;
}

/** Performance events skip beforeSend, so they need the same scrubbing. */
export function beforeSendTransaction(event: TransactionEvent): TransactionEvent {
  scrubRequest(event);
  if (event.transaction) event.transaction = scrubText(event.transaction);
  scrubData(event.contexts?.trace?.data);
  for (const span of event.spans ?? []) {
    if (span.description) span.description = scrubText(span.description);
    scrubData(span.data);
  }
  return event;
}
