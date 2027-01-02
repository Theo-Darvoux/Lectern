import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { apiRequest, apiFetchRetry, isRetriableError, getClientId, getMaterialFileUrl, getMaterialTextContentPath, invalidateMaterialFileUrl, clearMaterialFileUrlCache, ApiError } from "./api-client";
import { getAccessToken, setAccessToken, clearAccessToken } from "./auth-tokens";
import type { UserBrief } from "./guest";
import { useAuthStore } from "./stores";

// Mock auth-tokens
vi.mock("./auth-tokens", () => ({
  getAccessToken: vi.fn(),
  setAccessToken: vi.fn(),
  clearAccessToken: vi.fn(),
  decodeToken: vi.fn(() => ({ exp: Date.now() / 1000 + 3600 })),
}));

// Mock fetch
global.fetch = vi.fn();

function jsonResponse(status: number, body: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ "content-type": "application/json" }),
    json: async () => body,
  } as Response;
}

function signIn(id: string) {
  const user: UserBrief = {
    id,
    email: `${id}@example.fr`,
    display_name: id,
    avatar_url: null,
    role: "member",
    onboarded: true,
    auto_approve: false,
  };
  useAuthStore.getState().setUser(user);
}

/** What nginx/Cloudflare return while the API container is down: an HTML
 *  error page and, over HTTP/2, an empty statusText. */
function gatewayErrorResponse(status: number): Response {
  return {
    ok: false,
    status,
    statusText: "",
    headers: new Headers({ "content-type": "text/html" }),
    json: async () => { throw new SyntaxError("Unexpected token <"); },
  } as unknown as Response;
}

describe("api-client", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    useAuthStore.getState().logout();
    clearMaterialFileUrlCache();
  });

  describe("getClientId", () => {
    it("generates and persists a client id", () => {
      const id1 = getClientId();
      expect(id1).toBeDefined();
      expect(localStorage.getItem("lectern_client_id")).toBe(id1);
      
      const id2 = getClientId();
      expect(id2).toBe(id1);
    });
  });

  describe("apiRequest", () => {
    it("adds Authorization header if token exists", async () => {
      vi.mocked(getAccessToken).mockReturnValue("test-token");
      vi.mocked(fetch).mockResolvedValue({
        ok: true,
        status: 200,
        json: async () => ({}),
      } as Response);

      await apiRequest("/test");

      const [url, options] = vi.mocked(fetch).mock.calls[0];
      expect(url).toContain("/test");
      const headers = options?.headers as Headers;
      expect(headers.get("Authorization")).toBe("Bearer test-token");
      expect(headers.get("X-Client-ID")).toBeDefined();
    });

    it("handles 401 and refreshes token", async () => {
      vi.mocked(getAccessToken).mockReturnValue("old-token");
      
      // 1. Initial 401
      vi.mocked(fetch).mockResolvedValueOnce({
        ok: false,
        status: 401,
      } as Response);

      // 2. Refresh call
      vi.mocked(fetch).mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({ access_token: "new-token" }),
      } as Response);

      // 3. Retry success
      vi.mocked(fetch).mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({ success: true }),
      } as Response);

      const res = await apiRequest("/test");
      const data = await res.json();

      expect(data.success).toBe(true);
      expect(setAccessToken).toHaveBeenCalledWith("new-token");
      expect(fetch).toHaveBeenCalledTimes(3);
      
      // Verify retry used the new token
      const lastCallHeaders = vi.mocked(fetch).mock.calls[2][1]?.headers as Headers;
      expect(lastCallHeaders.get("Authorization")).toBe("Bearer new-token");
    });

    describe("with Web Locks", () => {
      beforeEach(() => {
        vi.stubGlobal("navigator", {
          locks: { request: (_name: string, run: () => Promise<unknown>) => run() },
        });
      });
      afterEach(() => vi.unstubAllGlobals());

      it("does not reuse the unexpired token the API just refused", async () => {
        vi.mocked(getAccessToken).mockReturnValue("revoked-token");
        vi.mocked(fetch)
          .mockResolvedValueOnce(jsonResponse(401, {}))
          .mockResolvedValueOnce(jsonResponse(200, { access_token: "new-token" }))
          .mockResolvedValueOnce(jsonResponse(200, {}));

        await apiRequest("/test");

        expect(vi.mocked(fetch).mock.calls[1][0]).toContain("/auth/refresh");
        const retry = vi.mocked(fetch).mock.calls[2][1]?.headers as Headers;
        expect(retry.get("Authorization")).toBe("Bearer new-token");
      });

      it("reuses a token that another request obtained in the meantime", async () => {
        vi.mocked(getAccessToken).mockReturnValueOnce("old-token").mockReturnValue("newer-token");
        vi.mocked(fetch)
          .mockResolvedValueOnce(jsonResponse(401, {}))
          .mockResolvedValueOnce(jsonResponse(200, {}));

        await apiRequest("/test");

        expect(fetch).toHaveBeenCalledTimes(2);
        const retry = vi.mocked(fetch).mock.calls[1][1]?.headers as Headers;
        expect(retry.get("Authorization")).toBe("Bearer newer-token");
      });
    });

    it("handles 401 and fails on transient refresh errors without clearing session", async () => {
      vi.mocked(getAccessToken).mockReturnValue("old-token");

      // 1. Initial 401
      vi.mocked(fetch).mockResolvedValueOnce({
        ok: false,
        status: 401,
      } as Response);

      // 2. Refresh call returns 502 Bad Gateway
      vi.mocked(fetch).mockResolvedValueOnce({
        ok: false,
        status: 502,
        statusText: "Bad Gateway",
      } as Response);

      await expect(apiRequest("/test")).rejects.toThrow(ApiError);
      expect(clearAccessToken).not.toHaveBeenCalled();
    });

    it("handles 401 and clears session on permanent refresh errors", async () => {
      vi.mocked(getAccessToken).mockReturnValue("old-token");

      // 1. Initial 401
      vi.mocked(fetch).mockResolvedValueOnce({
        ok: false,
        status: 401,
      } as Response);

      // 2. Refresh call returns 400 Bad Request
      vi.mocked(fetch).mockResolvedValueOnce({
        ok: false,
        status: 400,
        statusText: "Bad Request",
      } as Response);

      await expect(apiRequest("/test")).rejects.toThrow(ApiError);
      expect(clearAccessToken).toHaveBeenCalled();
    });

    it("throws ApiError on failure", async () => {
      vi.mocked(fetch).mockResolvedValue({
        ok: false,
        status: 400,
        json: async () => ({ detail: "Bad Request" }),
      } as Response);

      await expect(apiRequest("/test")).rejects.toThrow(ApiError);
    });

    it("passes an AbortSignal to fetch when timeoutMs is set", async () => {
      vi.mocked(fetch).mockResolvedValue(jsonResponse(200, {}));

      await apiRequest("/test", { timeoutMs: 5000 });

      const opts = vi.mocked(fetch).mock.calls[0][1];
      expect(opts?.signal).toBeInstanceOf(AbortSignal);
    });

    it("gives a 401 retry a fresh timeout signal", async () => {
      vi.mocked(getAccessToken).mockReturnValue("old-token");

      vi.mocked(fetch)
        .mockResolvedValueOnce({
          ok: false,
          status: 401,
        } as Response)
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ access_token: "new-token" }),
        } as Response)
        .mockResolvedValueOnce({
          ok: true,
          status: 200,
          json: async () => ({ success: true }),
        } as Response);

      await apiRequest("/test", { timeoutMs: 5000 });

      const initialSignal = vi.mocked(fetch).mock.calls[0][1]?.signal;
      const retrySignal = vi.mocked(fetch).mock.calls[2][1]?.signal;

      expect(initialSignal).toBeInstanceOf(AbortSignal);
      expect(retrySignal).toBeInstanceOf(AbortSignal);
      expect(retrySignal).not.toBe(initialSignal);
    });

    it("does not attach a signal when neither timeoutMs nor signal is provided", async () => {
      vi.mocked(fetch).mockResolvedValue(jsonResponse(200, {}));

      await apiRequest("/test");

      const opts = vi.mocked(fetch).mock.calls[0][1];
      expect(opts?.signal).toBeUndefined();
    });

    it("dispatches lectern-api-reachable on successful response", async () => {
      const dispatchSpy = vi.spyOn(window, "dispatchEvent");
      vi.mocked(fetch).mockResolvedValue(jsonResponse(200, {}));

      await apiRequest("/test");

      expect(dispatchSpy).toHaveBeenCalledWith(
        expect.objectContaining({ type: "lectern-api-reachable" }),
      );
    });

    it("dispatches lectern-api-unreachable on network failure", async () => {
      const dispatchSpy = vi.spyOn(window, "dispatchEvent");
      vi.mocked(fetch).mockRejectedValue(new TypeError("Failed to fetch"));

      await expect(apiRequest("/test")).rejects.toThrow(TypeError);

      expect(dispatchSpy).toHaveBeenCalledWith(
        expect.objectContaining({ type: "lectern-api-unreachable" }),
      );
    });

    it("treats a proxy 502 error page as unreachable, with a non-empty message", async () => {
      const dispatchSpy = vi.spyOn(window, "dispatchEvent");
      vi.mocked(fetch).mockResolvedValue(gatewayErrorResponse(502));

      const err = await apiRequest("/test").catch((e: unknown) => e);

      expect(err).toBeInstanceOf(ApiError);
      expect((err as ApiError).message).toBe("HTTP 502");
      expect(dispatchSpy).toHaveBeenCalledWith(
        expect.objectContaining({ type: "lectern-api-unreachable" }),
      );
      expect(dispatchSpy).not.toHaveBeenCalledWith(
        expect.objectContaining({ type: "lectern-api-reachable" }),
      );
    });

    it("treats the API's own JSON 503 as reachable", async () => {
      const dispatchSpy = vi.spyOn(window, "dispatchEvent");
      vi.mocked(fetch).mockResolvedValue(jsonResponse(503, { detail: "Backup in progress" }));

      await expect(apiRequest("/test")).rejects.toThrow("Backup in progress");

      expect(dispatchSpy).toHaveBeenCalledWith(
        expect.objectContaining({ type: "lectern-api-reachable" }),
      );
    });

    it("does not dispatch lectern-api-unreachable when request is aborted", async () => {
      const dispatchSpy = vi.spyOn(window, "dispatchEvent");
      const controller = new AbortController();
      controller.abort();
      vi.mocked(fetch).mockRejectedValue(new DOMException("The user aborted a request.", "AbortError"));

      await expect(apiRequest("/test", { signal: controller.signal })).rejects.toThrow(DOMException);

      expect(dispatchSpy).not.toHaveBeenCalledWith(
        expect.objectContaining({ type: "lectern-api-unreachable" }),
      );
    });
  });

  describe("isRetriableError", () => {
    it("treats fetch network failures (TypeError) as retriable", () => {
      expect(isRetriableError(new TypeError("Failed to fetch"))).toBe(true);
    });

    it("treats timeouts and aborts as retriable", () => {
      expect(isRetriableError(new DOMException("timed out", "TimeoutError"))).toBe(true);
      expect(isRetriableError(new DOMException("aborted", "AbortError"))).toBe(true);
    });

    it("treats 5xx and connection (0) errors as retriable", () => {
      expect(isRetriableError(new ApiError(500, "boom"))).toBe(true);
      expect(isRetriableError(new ApiError(503, "down"))).toBe(true);
      expect(isRetriableError(new ApiError(0, "net"))).toBe(true);
    });

    it("does not retry deterministic 4xx errors", () => {
      expect(isRetriableError(new ApiError(400, "bad"))).toBe(false);
      expect(isRetriableError(new ApiError(404, "missing"))).toBe(false);
      expect(isRetriableError(new ApiError(403, "forbidden"))).toBe(false);
    });

    it("does not retry arbitrary errors", () => {
      expect(isRetriableError(new Error("nope"))).toBe(false);
      expect(isRetriableError("just a string")).toBe(false);
      expect(isRetriableError(null)).toBe(false);
    });
  });

  describe("apiFetchRetry", () => {
    it("returns the parsed body without retrying on success", async () => {
      vi.mocked(fetch).mockResolvedValueOnce(jsonResponse(200, { value: 42 }));

      const data = await apiFetchRetry<{ value: number }>("/x", { retryBaseDelayMs: 0 });

      expect(data).toEqual({ value: 42 });
      expect(fetch).toHaveBeenCalledTimes(1);
    });

    it("retries a transient 5xx then resolves", async () => {
      vi.mocked(fetch)
        .mockResolvedValueOnce(jsonResponse(503, { detail: "down" }))
        .mockResolvedValueOnce(jsonResponse(200, { ok: true }));

      const data = await apiFetchRetry<{ ok: boolean }>("/x", { retryBaseDelayMs: 0 });

      expect(data).toEqual({ ok: true });
      expect(fetch).toHaveBeenCalledTimes(2);
    });

    it("retries a network error then resolves", async () => {
      vi.mocked(fetch)
        .mockRejectedValueOnce(new TypeError("Failed to fetch"))
        .mockResolvedValueOnce(jsonResponse(200, { ok: true }));

      const data = await apiFetchRetry<{ ok: boolean }>("/x", { retryBaseDelayMs: 0 });

      expect(data).toEqual({ ok: true });
      expect(fetch).toHaveBeenCalledTimes(2);
    });

    it("does not retry a deterministic 4xx", async () => {
      vi.mocked(fetch).mockResolvedValue(jsonResponse(404, { detail: "missing" }));

      await expect(apiFetchRetry("/x", { retryBaseDelayMs: 0 })).rejects.toThrow(ApiError);
      expect(fetch).toHaveBeenCalledTimes(1);
    });

    it("gives up after the configured number of retries", async () => {
      vi.mocked(fetch).mockResolvedValue(jsonResponse(500, { detail: "boom" }));

      await expect(
        apiFetchRetry("/x", { retries: 2, retryBaseDelayMs: 0 }),
      ).rejects.toThrow(ApiError);
      // 1 initial attempt + 2 retries
      expect(fetch).toHaveBeenCalledTimes(3);
    });

    it("stops immediately when the caller's signal is already aborted", async () => {
      vi.mocked(fetch).mockRejectedValue(new TypeError("Failed to fetch"));
      const controller = new AbortController();
      controller.abort();

      await expect(
        apiFetchRetry("/x", { retries: 3, retryBaseDelayMs: 0, signal: controller.signal }),
      ).rejects.toThrow();
      expect(fetch).toHaveBeenCalledTimes(1);
    });
  });

  describe("material text content path", () => {
    it("pins the requested draft key", () => {
      expect(getMaterialTextContentPath("mat", "cas/draft key")).toBe(
        "/materials/mat/text-content?file_key=cas%2Fdraft%20key",
      );
      expect(getMaterialTextContentPath("mat")).toBe("/materials/mat/text-content");
    });
  });

  describe("material file URL cache", () => {
    it("reuses signed URLs until explicitly invalidated", async () => {
      vi.mocked(fetch)
        .mockResolvedValueOnce(jsonResponse(200, { url: "https://cdn.test/first" }))
        .mockResolvedValueOnce(jsonResponse(200, { url: "https://cdn.test/second" }));

      await expect(getMaterialFileUrl("cache-test-material")).resolves.toBe("https://cdn.test/first");
      await expect(getMaterialFileUrl("cache-test-material")).resolves.toBe("https://cdn.test/first");
      expect(fetch).toHaveBeenCalledOnce();

      invalidateMaterialFileUrl("cache-test-material");
      await expect(getMaterialFileUrl("cache-test-material")).resolves.toBe("https://cdn.test/second");
      expect(fetch).toHaveBeenCalledTimes(2);
    });

    it("transmet file_key, isole le cache par owner et le purge", async () => {
      vi.mocked(fetch)
        .mockResolvedValueOnce(jsonResponse(200, { url: "https://cdn.test/A" }))
        .mockResolvedValueOnce(jsonResponse(200, { url: "https://cdn.test/B" }))
        .mockResolvedValueOnce(jsonResponse(200, { url: "https://cdn.test/B-new" }));
      signIn("A");

      await expect(getMaterialFileUrl("mat", undefined, "cas/draft key")).resolves.toBe("https://cdn.test/A");
      await expect(getMaterialFileUrl("mat", undefined, "cas/draft key")).resolves.toBe("https://cdn.test/A");
      expect(fetch).toHaveBeenCalledTimes(1);
      expect(vi.mocked(fetch).mock.calls[0][0]).toContain(
        "/materials/mat/inline?file_key=cas%2Fdraft%20key",
      );

      // Un changement de compte sans purge ne doit jamais recevoir l'URL de A.
      signIn("B");
      await expect(getMaterialFileUrl("mat", undefined, "cas/draft key")).resolves.toBe("https://cdn.test/B");
      expect(fetch).toHaveBeenCalledTimes(2);

      clearMaterialFileUrlCache();
      await expect(getMaterialFileUrl("mat", undefined, "cas/draft key")).resolves.toBe("https://cdn.test/B-new");
      expect(fetch).toHaveBeenCalledTimes(3);
    });
  });
});
