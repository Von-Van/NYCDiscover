import { describe, expect, it } from "vitest";
import { safeExternalUrl } from "./safe-url";

describe("safeExternalUrl", () => {
  it("keeps absolute http(s) links unchanged", () => {
    expect(safeExternalUrl("https://www.nyc.gov/events/concert")).toBe("https://www.nyc.gov/events/concert");
    expect(safeExternalUrl("http://example.org")).toBe("http://example.org");
  });

  it("rejects script, data, relative, and malformed links", () => {
    for (const value of ["javascript:alert(1)", "JaVaScRiPt:alert(1)", "java\tscript:alert(1)", "data:text/html,<script>alert(1)</script>", "/relative", "not a url", "", null, undefined]) {
      expect(safeExternalUrl(value)).toBeNull();
    }
  });
});
