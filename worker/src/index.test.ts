import worker from "./index.js";
import { createExecutionContext, env, SELF, waitOnExecutionContext } from "cloudflare:test";
import { afterEach, describe, expect, it, vi } from "vitest";

// Must match the HMAC_SECRET binding in vitest.config.ts
const TEST_SECRET = "test-hmac-secret-at-least-32-bytes";

/**
 * Signs a raw JSON text with the real HMAC, in the format the worker expects:
 *   b64url(json).b64url(hmac_sha256_sig)
 * Uses TEST_SECRET unless another secret is passed (negative tests).
 */
async function signPayloadJson(json: string, secret = TEST_SECRET): Promise<string> {
  const bytes = new TextEncoder().encode(json);
  let binary = "";
  for (const b of bytes) binary += String.fromCharCode(b);
  const b64 = btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");

  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const sigBuf = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(b64));
  let sigBin = "";
  for (const b of new Uint8Array(sigBuf)) sigBin += String.fromCharCode(b);
  const sig = btoa(sigBin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");

  return `${b64}.${sig}`;
}

/**
 * Produces a signed token in the same format the worker expects:
 *   b64url(json_payload).b64url(hmac_sha256_sig)
 */
async function signToken(
  payload: Record<string, unknown>,
  expOffsetSeconds = 3600,
  secret = TEST_SECRET,
): Promise<string> {
  const full = { ...payload, exp: Math.floor(Date.now() / 1000) + expOffsetSeconds };
  return signPayloadJson(JSON.stringify(full), secret);
}

/** Signs a payload as-is — no exp added — for malformed-payload contract tests. */
async function signTokenRaw(payload: unknown): Promise<string> {
  return signPayloadJson(JSON.stringify(payload));
}

/**
 * Calls the worker's fetch handler directly (bypassing SELF service binding)
 * so we can flush ctx.waitUntil() tasks before assertions.
 * Required for /file/ tests because the route calls ctx.waitUntil(cache.put(...)).
 */
async function workerFetch(url: string, init?: RequestInit): Promise<Response> {
  const ctx = createExecutionContext();
  const res = await worker.fetch(new Request(url, init), env as any, ctx);
  await waitOnExecutionContext(ctx);
  return res;
}

// Each test uses a unique R2 key so no cross-test state leaks.
// reset() is intentionally omitted: it races with Miniflare's internal ZIP
// response buffering and produces spurious "Unspecified error (0)" rejections.
//
// vi.spyOn doubles on caches.default / env.BUCKET are restored between tests;
// this afterEach only undoes spies — no Miniflare reset() is involved.
afterEach(() => {
  vi.restoreAllMocks();
});

// ---------------------------------------------------------------------------
// Routing
// ---------------------------------------------------------------------------
describe("routing", () => {
  it("returns 404 for unknown paths", async () => {
    const res = await SELF.fetch("http://worker/unknown");
    expect(res.status).toBe(404);
  });

  it("returns CORS headers for OPTIONS preflight", async () => {
    const res = await SELF.fetch("http://worker/file/k?token=x", { method: "OPTIONS" });
    expect(res.status).toBe(200);
    expect(res.headers.get("Access-Control-Allow-Origin")).toBe("*");
    expect(res.headers.get("Access-Control-Allow-Methods")).toBe("GET");
    expect(res.headers.get("Access-Control-Allow-Headers")).toBe("Range");
  });

  it("returns 405 for non-GET requests", async () => {
    const res = await SELF.fetch("http://worker/file/k?token=x", { method: "POST" });
    expect(res.status).toBe(405);
  });
});

// ---------------------------------------------------------------------------
// /branding/ — public, no token required
// ---------------------------------------------------------------------------
describe("/branding/", () => {
  it("serves the asset with public Cache-Control and CORS", async () => {
    await env.BUCKET.put("branding/logo.txt", "fake-logo-data", {
      httpMetadata: { contentType: "text/plain" },
    });

    const res = await SELF.fetch("http://worker/branding/logo.txt");

    expect(res.status).toBe(200);
    expect(res.headers.get("Cache-Control")).toBe("public, max-age=86400");
    expect(res.headers.get("Access-Control-Allow-Origin")).toBe("*");
    expect(await res.text()).toBe("fake-logo-data");
  });

  it("returns 404 for a missing branding asset", async () => {
    const res = await SELF.fetch("http://worker/branding/missing.png");
    expect(res.status).toBe(404);
  });
});

// ---------------------------------------------------------------------------
// /file/ — single file, HMAC-token authenticated, edge-cached
//
// Each test uses a unique r2Key so that cache entries from one test cannot
// bleed into another (the route caches canonical bytes by a versioned path key).
// Tests use workerFetch() (direct handler) and await waitOnExecutionContext,
// so ctx.waitUntil(cache.put(...)) tasks complete before assertions run.
// ---------------------------------------------------------------------------
describe("/file/", () => {
  it("returns 401 when no token is provided", async () => {
    const res = await SELF.fetch("http://worker/file/some-key");
    expect(res.status).toBe(401);
  });

  it("returns 401 for an invalid token signature", async () => {
    const r2Key = "files/bad-signature.txt";
    await env.BUCKET.put(r2Key, "signature-bytes", {
      httpMetadata: { contentType: "text/plain" },
    });
    // One payload, two tokens that differ ONLY in the signature part.
    const payloadJson = JSON.stringify({
      r2_key: r2Key,
      exp: Math.floor(Date.now() / 1000) + 3600,
    });
    const validToken = await signPayloadJson(payloadJson);
    const forgedToken = await signPayloadJson(
      payloadJson,
      "forged-secret-not-the-configured-one",
    );

    // Witness: the same payload with a valid signature is served (200), so
    // neither the payload shape nor a missing object can explain the 401 below.
    const witness = await workerFetch(`http://worker/file/${r2Key}?token=${validToken}`);
    expect(witness.status).toBe(200);
    expect(await witness.text()).toBe("signature-bytes");

    const res = await workerFetch(`http://worker/file/${r2Key}?token=${forgedToken}`);
    expect(res.status).toBe(401);
  });

  it("rejects tokens when the configured HMAC key is too weak", async () => {
    const r2Key = "files/weak-secret.txt";
    await env.BUCKET.put(r2Key, "weak-secret-bytes");
    // Signed with the weak key itself, for an existing object: without the
    // minimum-length guard this token would verify and return 200, so the
    // 401 below discriminates the guard, not a signature mismatch.
    const token = await signToken({ r2_key: r2Key }, 3600, "weak");
    const ctx = createExecutionContext();
    const res = await worker.fetch(
      new Request(`http://worker/file/${r2Key}?token=${token}`),
      { ...(env as any), HMAC_SECRET: "weak" },
      ctx,
    );
    await waitOnExecutionContext(ctx);
    expect(res.status).toBe(401);
  });

  it("returns 404 when the R2 object does not exist", async () => {
    const token = await signToken({ r2_key: "ghost-key" });
    const res = await workerFetch(`http://worker/file/ghost-key?token=${token}`);
    expect(res.status).toBe(404);
  });

  it("serves the file with private, no-store Cache-Control and CORS", async () => {
    const r2Key = "files/serve-test.txt";
    await env.BUCKET.put(r2Key, "hello world", { httpMetadata: { contentType: "text/plain" } });
    const token = await signToken({ r2_key: r2Key });

    const res = await workerFetch(`http://worker/file/${r2Key}?token=${token}`);

    expect(res.status).toBe(200);
    expect(res.headers.get("Cache-Control")).toBe("private, no-store");
    expect(res.headers.get("Access-Control-Allow-Origin")).toBe("*");
    expect(res.headers.get("Access-Control-Expose-Headers")).toContain("Content-Range");
    expect(await res.text()).toBe("hello world");
  });

  it("binds a capability to the decoded file path before consulting cache", async () => {
    const matchSpy = vi.spyOn(caches.default, "match");
    const putSpy = vi.spyOn(caches.default, "put");
    const getSpy = vi.spyOn(env.BUCKET, "get");
    const allowedKey = "files/cache-binding-allowed.txt";
    const protectedKey = "files/cache-binding-protected.txt";
    await env.BUCKET.put(allowedKey, "allowed");
    await env.BUCKET.put(protectedKey, "protected");

    const protectedToken = await signToken({ r2_key: protectedKey });
    const primed = await workerFetch(
      `http://worker/file/${protectedKey}?token=${protectedToken}`,
    );
    expect(await primed.text()).toBe("protected");
    // Priming really warmed the shared cache: one match (miss), one storage
    // read, one cache put.
    expect(matchSpy).toHaveBeenCalledTimes(1);
    expect(getSpy).toHaveBeenCalledTimes(1);
    expect(putSpy).toHaveBeenCalledTimes(1);

    const allowedToken = await signToken({ r2_key: allowedKey });
    const attack = await workerFetch(
      `http://worker/file/${protectedKey}?token=${allowedToken}`,
    );
    expect(attack.status).toBe(403);
    expect(await attack.text()).not.toContain("protected");
    // The path/token binding is enforced before the cache is consulted: the
    // warm entry for protectedKey is never matched, read from storage, or
    // rewritten.
    expect(matchSpy).toHaveBeenCalledTimes(1);
    expect(getSpy).toHaveBeenCalledTimes(1);
    expect(putSpy).toHaveBeenCalledTimes(1);
  });

  it("applies response variants after a shared body-cache hit", async () => {
    const matchSpy = vi.spyOn(caches.default, "match");
    const putSpy = vi.spyOn(caches.default, "put");
    const getSpy = vi.spyOn(env.BUCKET, "get");
    const r2Key = "files/cache-header-variant.pdf";
    await env.BUCKET.put(r2Key, "pdf-bytes", {
      httpMetadata: { contentType: "application/pdf" },
    });

    const firstToken = await signToken({ r2_key: r2Key, filename: "First.pdf" });
    const first = await workerFetch(`http://worker/file/${r2Key}?token=${firstToken}`);
    expect(first.headers.get("Content-Disposition")).toContain('filename="First.pdf"');
    await first.arrayBuffer();

    const secondToken = await signToken({
      r2_key: r2Key,
      filename: 'Second "safe".pdf',
      force_download: true,
      content_type: "application/octet-stream",
    });
    const second = await workerFetch(`http://worker/file/${r2Key}?token=${secondToken}`);
    expect(second.headers.get("Content-Disposition")).toContain("attachment");
    expect(second.headers.get("Content-Disposition")).toContain(
      'filename="Second _safe_.pdf"',
    );
    expect(second.headers.get("Content-Type")).toBe("application/octet-stream");
    expect(await second.text()).toBe("pdf-bytes");

    // Prove the second response came from the shared body cache, not from a
    // storage re-read: a single storage read and a single cache put across
    // both requests, and the second match() returned the cached 200 response.
    expect(getSpy).toHaveBeenCalledTimes(1);
    expect(putSpy).toHaveBeenCalledTimes(1);
    expect(matchSpy).toHaveBeenCalledTimes(2);
    const secondMatch = (await matchSpy.mock.results[1]?.value) as Response | undefined;
    expect(secondMatch).toBeInstanceOf(Response);
    expect(secondMatch?.status).toBe(200);
  });

  it("sets inline Content-Disposition by default", async () => {
    const r2Key = "files/inline-test.pdf";
    await env.BUCKET.put(r2Key, "pdf-bytes", { httpMetadata: { contentType: "application/pdf" } });
    const token = await signToken({ r2_key: r2Key });

    const res = await workerFetch(`http://worker/file/${r2Key}?token=${token}`);

    expect(res.headers.get("Content-Disposition")).toBe("inline");
  });

  it("sets attachment Content-Disposition with force_download", async () => {
    const r2Key = "files/force-download-test.pdf";
    await env.BUCKET.put(r2Key, "pdf-bytes", { httpMetadata: { contentType: "application/pdf" } });
    const token = await signToken({ r2_key: r2Key, force_download: true });

    const res = await workerFetch(`http://worker/file/${r2Key}?token=${token}`);

    expect(res.headers.get("Content-Disposition")).toBe("attachment");
  });

  it("sets RFC 5987 Content-Disposition when a filename is provided", async () => {
    const r2Key = "files/filename-test.pdf";
    await env.BUCKET.put(r2Key, "pdf-bytes", { httpMetadata: { contentType: "application/pdf" } });
    // Non-ASCII (é) → _ in ASCII fallback; encoded as %C3%A9 in filename*
    const token = await signToken({ r2_key: r2Key, filename: "Cours Réseaux.pdf" });

    const res = await workerFetch(`http://worker/file/${r2Key}?token=${token}`);
    const disposition = res.headers.get("Content-Disposition") ?? "";

    expect(disposition).toContain("inline");
    expect(disposition).toContain('filename="Cours R_seaux.pdf"');
    expect(disposition).toContain("filename*=UTF-8''Cours%20R%C3%A9seaux.pdf");
  });

  it("overrides Content-Type from the token payload", async () => {
    const r2Key = "files/content-type-test.pdf";
    await env.BUCKET.put(r2Key, "pdf-bytes", { httpMetadata: { contentType: "application/pdf" } });
    const token = await signToken({ r2_key: r2Key, content_type: "application/octet-stream" });

    const res = await workerFetch(`http://worker/file/${r2Key}?token=${token}`);

    expect(res.headers.get("Content-Type")).toBe("application/octet-stream");
  });

  it("decompresses gzip content and removes content-encoding header", async () => {
    const r2Key = "files/gzip-test.txt";
    const original = "hello from compressed file";
    const cs = new CompressionStream("gzip");
    const writer = cs.writable.getWriter();
    await writer.write(new TextEncoder().encode(original));
    await writer.close();
    const compressed = await new Response(cs.readable).arrayBuffer();

    await env.BUCKET.put(r2Key, compressed, {
      httpMetadata: { contentType: "text/plain", contentEncoding: "gzip" },
    });
    const token = await signToken({ r2_key: r2Key });

    const res = await workerFetch(`http://worker/file/${r2Key}?token=${token}`);

    expect(res.status).toBe(200);
    expect(res.headers.get("content-encoding")).toBeNull();
    expect(res.headers.get("content-length")).toBeNull();
    expect(res.headers.get("Accept-Ranges")).toBe("none");
    expect(await res.text()).toBe(original);
  });

  it("passes a byte range through R2 and returns a partial response", async () => {
    const r2Key = "files/range-video.bin";
    await env.BUCKET.put(r2Key, "0123456789", {
      httpMetadata: { contentType: "video/mp4" },
    });
    const token = await signToken({ r2_key: r2Key, content_type: "video/mp4" });

    const res = await workerFetch(`http://worker/file/${r2Key}?token=${token}`, {
      headers: { Range: "bytes=2-5" },
    });

    expect(res.status).toBe(206);
    expect(res.headers.get("Accept-Ranges")).toBe("bytes");
    expect(res.headers.get("Content-Range")).toBe("bytes 2-5/10");
    expect(res.headers.get("Content-Length")).toBe("4");
    expect(await res.text()).toBe("2345");
  });

  it("returns 416 with the object size for an unsatisfiable R2 range", async () => {
    const r2Key = "files/range-too-far.bin";
    await env.BUCKET.put(r2Key, "0123456789");
    const token = await signToken({ r2_key: r2Key });

    const res = await workerFetch(`http://worker/file/${r2Key}?token=${token}`, {
      headers: { Range: "bytes=50-60" },
    });

    expect(res.status).toBe(416);
    expect(res.headers.get("Content-Range")).toBe("bytes */10");
  });
});

// ---------------------------------------------------------------------------
// Token payload contract — every token below is signed with the real HMAC,
// so only payload shape is under test, never the signature check.
// The positive control (a well-formed payload is served with 200) is the
// /file/ serve test above, which also asserts the response headers.
// ---------------------------------------------------------------------------
describe("token payload contract", () => {
  const futureExp = () => Math.floor(Date.now() / 1000) + 3600;

  const rejected: Array<[string, unknown]> = [
    ["exp absent", { r2_key: "k" }],
    ["exp non-numeric string", { r2_key: "k", exp: "abc" }],
    ["exp numeric string", { r2_key: "k", exp: String(futureExp()) }],
    ["exp null", { r2_key: "k", exp: null }],
    ["exp boolean", { r2_key: "k", exp: true }],
    ["exp in the past", { r2_key: "k", exp: Math.floor(Date.now() / 1000) - 10 }],
    ["exp array", { r2_key: "k", exp: [futureExp()] }],
    ["exp object", { r2_key: "k", exp: { value: futureExp() } }],
    ["r2_key absent", { exp: futureExp() }],
    ["r2_key non-string", { r2_key: 42, exp: futureExp() }],
    ["r2_key empty string", { r2_key: "", exp: futureExp() }],
    ["payload null", null],
    ["payload array", [{ r2_key: "k", exp: futureExp() }]],
    ["payload string", "not-an-object"],
    ["payload number", 42],
  ];

  it.each(rejected)("returns 401 for %s", async (_label, payload) => {
    const token = await signTokenRaw(payload);
    const res = await SELF.fetch(`http://worker/file/k?token=${token}`);
    expect(res.status).toBe(401);
  });

  it("returns 401 for a non-finite exp (JSON 1e999 parses to Infinity)", async () => {
    const token = await signPayloadJson('{"r2_key":"k","exp":1e999}');
    const res = await SELF.fetch(`http://worker/file/k?token=${token}`);
    expect(res.status).toBe(401);
  });
});
