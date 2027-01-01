import { describe, expect, it } from "vitest";

import { sanitizeMcpRedirectUrl } from "./safe-redirect";

describe("sanitizeMcpRedirectUrl", () => {
    it("allows https URLs on any host", () => {
        expect(sanitizeMcpRedirectUrl("https://client.example.com/callback?code=abc")).toBe(
            "https://client.example.com/callback?code=abc",
        );
        expect(sanitizeMcpRedirectUrl("https://localhost/cb")).toBe("https://localhost/cb");
    });

    it("allows plain http solely on loopback hosts", () => {
        expect(sanitizeMcpRedirectUrl("http://localhost:3000/cb")).toBe("http://localhost:3000/cb");
        expect(sanitizeMcpRedirectUrl("http://127.0.0.1:8080/cb")).toBe("http://127.0.0.1:8080/cb");
        expect(sanitizeMcpRedirectUrl("http://[::1]:8080/cb")).toBe("http://[::1]:8080/cb");
    });

    it("rejects plain http on remote or lookalike hosts", () => {
        expect(sanitizeMcpRedirectUrl("http://evil.example.com/steal")).toBeNull();
        expect(sanitizeMcpRedirectUrl("http://localhost.evil.example.com/")).toBeNull();
        expect(sanitizeMcpRedirectUrl("http://127.0.0.1.evil.example.com/")).toBeNull();
    });

    it("rejects URLs embedding username/password credentials", () => {
        expect(sanitizeMcpRedirectUrl("https://user:pass@client.example.com/cb")).toBeNull();
        expect(sanitizeMcpRedirectUrl("https://user@client.example.com/cb")).toBeNull();
        expect(sanitizeMcpRedirectUrl("http://user@localhost:3000/cb")).toBeNull();
    });

    it("rejects non-web schemes", () => {
        expect(sanitizeMcpRedirectUrl("javascript:alert(1)")).toBeNull();
        expect(sanitizeMcpRedirectUrl("data:text/html,<script>alert(1)</script>")).toBeNull();
        expect(sanitizeMcpRedirectUrl("ftp://example.com/x")).toBeNull();
    });

    it("rejects relative and protocol-relative URLs", () => {
        expect(sanitizeMcpRedirectUrl("/relative/callback")).toBeNull();
        expect(sanitizeMcpRedirectUrl("//evil.example.com/x")).toBeNull();
    });

    it("rejects empty or malformed input", () => {
        expect(sanitizeMcpRedirectUrl("")).toBeNull();
        expect(sanitizeMcpRedirectUrl(null)).toBeNull();
        expect(sanitizeMcpRedirectUrl(undefined)).toBeNull();
        expect(sanitizeMcpRedirectUrl("not a url")).toBeNull();
    });
});
