import http from "node:http";
import type { AddressInfo } from "node:net";

import { afterEach, describe, expect, it, vi } from "vitest";

import { sendResponse } from "./send-response.js";

let server: http.Server | undefined;

/** Serve `body` once and resolve with how `sendResponse` settled. */
async function serve(body: ReadableStream) {
  let settle!: (error: unknown) => void;
  const settled = new Promise<unknown>((resolve) => (settle = resolve));
  server = http.createServer((_req, res) => {
    sendResponse(new Response(body), res).then(() => settle(undefined), settle);
  });
  await new Promise<void>((resolve) => server!.listen(0, "127.0.0.1", resolve));
  return { url: `http://127.0.0.1:${(server.address() as AddressInfo).port}`, settled };
}

afterEach(() => {
  server?.closeAllConnections();
  server?.close();
});

describe("sendResponse", () => {
  it("reports a storage failure and closes the connection", async () => {
    const { url, settled } = await serve(
      new ReadableStream({
        pull(controller) {
          if (controller.desiredSize === 1) controller.enqueue(new Uint8Array(10));
          controller.error(new Error("storage lost"));
        },
      }),
    );
    await expect(fetch(url).then((res) => res.arrayBuffer())).rejects.toThrow();
    expect(await settled).toMatchObject({ message: "storage lost" });
  });

  it("releases the storage stream when the client leaves", async () => {
    const cancel = vi.fn();
    const { url, settled } = await serve(
      new ReadableStream({
        pull(controller) {
          controller.enqueue(new Uint8Array(64 * 1024));
        },
        cancel,
      }),
    );
    const client = new AbortController();
    const res = await fetch(url, { signal: client.signal });
    await res.body!.getReader().read();
    client.abort();
    expect(await settled).toMatchObject({ code: "ERR_STREAM_PREMATURE_CLOSE" });
    expect(cancel).toHaveBeenCalledOnce();
  });
});
