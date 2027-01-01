/**
 * Node-runtime tests for the real S3 {@link ObjectSource} adapter.
 *
 * The S3 client is a stub: no network is involved. These tests pin the
 * error-mapping contract (S3/SeaweedFS failures → null / RangeNotSatisfiableError
 * / rethrow) and the metadata forwarding that server.ts relies on, so a
 * regression in s3-source.ts fails here instead of in a live deployment.
 */

import { GetObjectCommand, S3Client } from "@aws-sdk/client-s3";
import { describe, expect, it, vi } from "vitest";

import { RangeNotSatisfiableError } from "../handler.js";
import { s3Source } from "./s3-source.js";

const BUCKET = "lectern";

type SendImpl = (command: GetObjectCommand) => Promise<unknown>;

function fakeClient(impl: SendImpl) {
  const send = vi.fn(impl);
  return { client: { send } as unknown as S3Client, send };
}

/** A minimal GetObject output whose Body streams `bytes`. */
function s3Response(overrides: Record<string, unknown> = {}) {
  const bytes = new TextEncoder().encode("payload");
  return {
    Body: { transformToWebStream: () => new Response(bytes).body! },
    ContentLength: bytes.byteLength,
    ContentType: "text/plain",
    ...overrides,
  };
}

describe("s3Source — request forwarding", () => {
  it("passes bucket, key and range to GetObjectCommand", async () => {
    const { client, send } = fakeClient(async () => s3Response());
    const source = s3Source(client, BUCKET);

    await source.get("dir/file.txt", "bytes=2-5");
    await source.get("dir/other.txt");

    const first = send.mock.calls[0]?.[0] as GetObjectCommand;
    const second = send.mock.calls[1]?.[0] as GetObjectCommand;
    expect(first.input).toEqual({ Bucket: BUCKET, Key: "dir/file.txt", Range: "bytes=2-5" });
    expect(second.input).toEqual({ Bucket: BUCKET, Key: "dir/other.txt", Range: undefined });
  });
});

describe("s3Source — error mapping", () => {
  it.each([
    ["name NoSuchKey", { name: "NoSuchKey" }],
    ["name NotFound", { name: "NotFound" }],
    ["Code NoSuchKey", { Code: "NoSuchKey" }],
    ["HTTP 404", { $metadata: { httpStatusCode: 404 } }],
  ])("maps %s to null (missing object)", async (_label, error) => {
    const { client } = fakeClient(async () => {
      throw error;
    });
    const source = s3Source(client, BUCKET);

    await expect(source.get("ghost")).resolves.toBeNull();
  });

  it.each([
    ["name InvalidRange", { name: "InvalidRange" }],
    ["Code InvalidRange", { Code: "InvalidRange" }],
    ["HTTP 416", { $metadata: { httpStatusCode: 416 } }],
  ])("maps %s to RangeNotSatisfiableError", async (_label, error) => {
    const { client } = fakeClient(async () => {
      throw error;
    });
    const source = s3Source(client, BUCKET);

    await expect(source.get("k", "bytes=50-60")).rejects.toBeInstanceOf(
      RangeNotSatisfiableError,
    );
  });

  it("rethrows unrelated storage errors unchanged", async () => {
    const failure = new Error("connection reset");
    const { client } = fakeClient(async () => {
      throw failure;
    });
    const source = s3Source(client, BUCKET);

    await expect(source.get("k")).rejects.toBe(failure);
  });

  it("returns null when the response has no body", async () => {
    const { client } = fakeClient(async () => ({ ContentLength: 10 }));
    const source = s3Source(client, BUCKET);

    await expect(source.get("k")).resolves.toBeNull();
  });
});

describe("s3Source — metadata and body", () => {
  it("exposes size, encoding, etag and content range", async () => {
    const { client } = fakeClient(async () =>
      s3Response({
        ContentEncoding: "gzip",
        ETag: '"abc123"',
        ContentRange: "bytes 2-5/10",
        ContentLength: 4,
      }),
    );
    const source = s3Source(client, BUCKET);

    const object = await source.get("k", "bytes=2-5");
    expect(object).not.toBeNull();
    expect(object!.size).toBe(4);
    expect(object!.contentEncoding).toBe("gzip");
    expect(object!.etag).toBe('"abc123"');
    expect(object!.contentRange).toBe("bytes 2-5/10");
  });

  it("streams the transformed web body", async () => {
    const { client } = fakeClient(async () => s3Response());
    const source = s3Source(client, BUCKET);

    const object = await source.get("k");
    expect(await new Response(object!.body).text()).toBe("payload");
  });

  it("writes every stored HTTP metadata header that is present", async () => {
    const { client } = fakeClient(async () =>
      s3Response({
        ContentType: "application/pdf",
        ContentEncoding: "gzip",
        ContentDisposition: 'attachment; filename="cours.pdf"',
        CacheControl: "max-age=60",
        ContentLanguage: "fr",
      }),
    );
    const source = s3Source(client, BUCKET);

    const object = await source.get("k");
    const headers = new Headers();
    object!.writeHttpMetadata(headers);

    expect(headers.get("Content-Type")).toBe("application/pdf");
    expect(headers.get("Content-Encoding")).toBe("gzip");
    expect(headers.get("Content-Disposition")).toBe('attachment; filename="cours.pdf"');
    expect(headers.get("Cache-Control")).toBe("max-age=60");
    expect(headers.get("Content-Language")).toBe("fr");
  });

  it("leaves absent metadata headers unset", async () => {
    const { client } = fakeClient(async () => s3Response({ ContentType: undefined }));
    const source = s3Source(client, BUCKET);

    const object = await source.get("k");
    const headers = new Headers();
    object!.writeHttpMetadata(headers);

    expect(headers.get("Content-Type")).toBeNull();
    expect(headers.get("Content-Encoding")).toBeNull();
    expect(headers.get("Content-Disposition")).toBeNull();
    expect(headers.get("Cache-Control")).toBeNull();
    expect(headers.get("Content-Language")).toBeNull();
  });
});
