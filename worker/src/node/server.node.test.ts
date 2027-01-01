/**
 * Node-runtime tests for the self-hosted server entry point (server.ts).
 *
 * Both transports are mocked — `node:http` (the listener never opens a socket)
 * and `@aws-sdk/client-s3` (no S3 endpoint is contacted) — so the real
 * server.ts → s3-source.ts → handleRequest → send-response.ts chain runs
 * in-process. This pins the wiring the FakeSource handler tests cannot see:
 * env bootstrap, /healthz, error-to-status mapping and metadata flow.
 */

import { createHmac } from "node:crypto";
import { Writable } from "node:stream";

import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

const SECRET = "server-node-test-secret-at-least-32-bytes";
const BUCKET = "lectern";

const mocks = vi.hoisted(() => ({
  send: vi.fn(),
  handler: undefined as
    | undefined
    | ((req: Record<string, unknown>, res: unknown) => Promise<void>),
  listen: vi.fn(),
}));

vi.mock("node:http", () => {
  const createServer = vi.fn(
    (handler: (req: Record<string, unknown>, res: unknown) => Promise<void>) => {
      mocks.handler = handler;
      return { listen: mocks.listen };
    },
  );
  return { default: { createServer }, createServer };
});

vi.mock("@aws-sdk/client-s3", () => {
  class GetObjectCommand {
    constructor(public input: Record<string, unknown>) {}
  }
  class S3Client {
    send = mocks.send;
    constructor(public config: Record<string, unknown>) {}
  }
  return { S3Client, GetObjectCommand };
});

function signToken(payload: Record<string, unknown>, expOffsetSeconds = 3600): string {
  const b64 = (b: Buffer) =>
    b.toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");
  const full = { ...payload, exp: Math.floor(Date.now() / 1000) + expOffsetSeconds };
  const payloadB64 = b64(Buffer.from(JSON.stringify(full)));
  const sig = createHmac("sha256", SECRET).update(payloadB64).digest();
  return `${payloadB64}.${b64(sig)}`;
}

interface FakeResponse {
  statusCode: number;
  headers: Record<string, string>;
  bodyText: () => string;
  raw: Writable & Record<string, unknown>;
}

/** A real Writable (pipeline needs a stream) decorated like a ServerResponse. */
function fakeRes(): FakeResponse {
  const chunks: Buffer[] = [];
  const headers: Record<string, string> = {};
  const raw = new Writable({
    write(chunk, _encoding, callback) {
      chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk));
      callback();
    },
  }) as Writable & Record<string, unknown>;
  raw.statusCode = 200;
  raw.headersSent = false;
  raw.destroyed = false;
  raw.setHeader = (name: string, value: string) => {
    headers[name.toLowerCase()] = String(value);
  };
  raw.writeHead = (code: number) => {
    raw.statusCode = code;
    return raw;
  };
  return {
    statusCode: 200,
    headers,
    bodyText: () => Buffer.concat(chunks).toString("utf8"),
    raw,
  };
}

function fakeReq(url: string, headers: Record<string, string> = {}) {
  return { url, method: "GET", headers: { host: "worker.test", ...headers } };
}

/** A GetObject output whose Body streams `text`. */
function s3Response(text: string, overrides: Record<string, unknown> = {}) {
  const bytes = new TextEncoder().encode(text);
  return {
    Body: { transformToWebStream: () => new Response(bytes).body! },
    ContentLength: bytes.byteLength,
    ContentType: "text/plain",
    ...overrides,
  };
}

async function callServer(url: string, headers: Record<string, string> = {}) {
  const res = fakeRes();
  await mocks.handler!(fakeReq(url, headers), res.raw);
  return { statusCode: res.raw.statusCode as number, headers: res.headers, body: res.bodyText() };
}

describe("server.ts bootstrap", () => {
  it("refuses to start with a secret shorter than 32 bytes", async () => {
    vi.resetModules();
    vi.stubEnv("WORKER_ZIP_HMAC_SECRET", "too-short");
    await expect(import("./server.js")).rejects.toThrow(/at least 32 bytes/);
    vi.unstubAllEnvs();
    vi.resetModules();
  });
});

describe("server.ts request handling", () => {
  beforeAll(async () => {
    vi.stubEnv("WORKER_ZIP_HMAC_SECRET", SECRET);
    vi.stubEnv("S3_BUCKET", BUCKET);
    vi.stubEnv("S3_ENDPOINT", "s3.test:8333");
    vi.stubEnv("PORT", "0");
    await import("./server.js");
    expect(mocks.handler).toBeDefined();
    expect(mocks.listen).toHaveBeenCalledOnce();
  });

  afterAll(() => {
    vi.unstubAllEnvs();
  });

  beforeEach(() => {
    mocks.send.mockReset();
  });

  it("answers /healthz without touching storage", async () => {
    const res = await callServer("/healthz");
    expect(res.statusCode).toBe(200);
    expect(res.body).toBe("ok");
    expect(mocks.send).not.toHaveBeenCalled();
  });

  it("404s unknown paths without touching storage", async () => {
    const res = await callServer("/unknown");
    expect(res.statusCode).toBe(404);
    expect(res.body).toBe("Not found");
    expect(mocks.send).not.toHaveBeenCalled();
  });

  it("serves branding assets without a token", async () => {
    mocks.send.mockResolvedValue(s3Response("logo-bytes", { ContentType: "image/png" }));
    const res = await callServer("/branding/logo.txt");
    expect(res.statusCode).toBe(200);
    expect(res.body).toBe("logo-bytes");
    expect(res.headers["cache-control"]).toBe("public, max-age=86400");
    expect(res.headers["content-type"]).toBe("image/png");
    expect(mocks.send).toHaveBeenCalledOnce();
  });

  it("serves a token-authorized file with S3 metadata", async () => {
    mocks.send.mockResolvedValue(s3Response("hello", { ContentType: "text/plain" }));
    const token = signToken({ r2_key: "files/a.txt" });
    const res = await callServer(`/file/files/a.txt?token=${token}`);

    expect(res.statusCode).toBe(200);
    expect(res.body).toBe("hello");
    expect(res.headers["content-type"]).toBe("text/plain");
    expect(res.headers["content-disposition"]).toBe("inline");
    expect(res.headers["cache-control"]).toBe("private, no-store");

    const command = mocks.send.mock.calls[0]?.[0] as { input: Record<string, unknown> };
    expect(command.input).toEqual({ Bucket: BUCKET, Key: "files/a.txt", Range: undefined });
  });

  it("forwards a byte range and maps the partial response to 206", async () => {
    mocks.send.mockResolvedValue(
      s3Response("2345", { ContentRange: "bytes 2-5/10", ContentLength: 4 }),
    );
    const token = signToken({ r2_key: "media" });
    const res = await callServer(`/file/media?token=${token}`, { range: "bytes=2-5" });

    expect(res.statusCode).toBe(206);
    expect(res.body).toBe("2345");
    expect(res.headers["content-range"]).toBe("bytes 2-5/10");
    expect(res.headers["content-length"]).toBe("4");

    const command = mocks.send.mock.calls[0]?.[0] as { input: Record<string, unknown> };
    expect(command.input).toEqual({ Bucket: BUCKET, Key: "media", Range: "bytes=2-5" });
  });

  it("maps a missing S3 key to 404", async () => {
    mocks.send.mockRejectedValue({ name: "NoSuchKey" });
    const token = signToken({ r2_key: "ghost" });
    const res = await callServer(`/file/ghost?token=${token}`);
    expect(res.statusCode).toBe(404);
  });

  it("maps an unsatisfiable S3 range to 416", async () => {
    mocks.send.mockRejectedValue({ $metadata: { httpStatusCode: 416 } });
    const token = signToken({ r2_key: "media" });
    const res = await callServer(`/file/media?token=${token}`, { range: "bytes=50-60" });
    expect(res.statusCode).toBe(416);
    expect(res.headers["content-range"]).toBe("bytes */*");
  });

  it("answers 500 when storage fails before any response is written", async () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(() => {});
    mocks.send.mockRejectedValue(new Error("storage lost"));
    const token = signToken({ r2_key: "k" });
    const res = await callServer(`/file/k?token=${token}`);

    expect(res.statusCode).toBe(500);
    expect(res.body).toBe("Internal error");
    expect(errorSpy).toHaveBeenCalled();
    errorSpy.mockRestore();
  });
});
