import { describe, expect, it } from "vitest";
import { assertComplete, IncompleteDownloadError } from "./download-utils";

describe("assertComplete", () => {
    it("rejects empty and short bodies", () => {
        expect(() => assertComplete(0, new Response(""))).toThrow(IncompleteDownloadError);
        expect(() => assertComplete(3, new Response("abc", {
            headers: { "content-length": "10" },
        }))).toThrow(IncompleteDownloadError);
    });

    it("accepts complete bodies and skips encoded length comparisons", () => {
        expect(() => assertComplete(3, new Response("abc", {
            headers: { "content-length": "3" },
        }))).not.toThrow();
        expect(() => assertComplete(100, new Response("encoded", {
            headers: {
                "content-length": "3",
                "content-encoding": "gzip",
            },
        }))).not.toThrow();
    });
});
