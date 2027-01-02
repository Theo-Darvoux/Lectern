import { describe, expect, it } from "vitest";
import { getContributionPreviewViewerType } from "./preview-viewer";

describe("getContributionPreviewViewerType", () => {
    it("keeps active HTML source-only during contribution review", () => {
        expect(getContributionPreviewViewerType("text/html", "app.html")).toBe("code");
        expect(getContributionPreviewViewerType("text/plain", "app.htm")).toBe("code");
    });

    it("keeps existing direct preview types unchanged", () => {
        expect(getContributionPreviewViewerType("text/markdown", "notes.md")).toBe("markdown");
        expect(getContributionPreviewViewerType("text/plain", "notes.txt")).toBe("code");
    });
});
