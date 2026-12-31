import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { AudioPlayer } from "./audio-player";

const fetchMaterialBlob = vi.hoisted(() => vi.fn());
vi.mock("@/lib/api-client", () => ({ API_BASE: "/api", fetchMaterialBlob }));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("next-themes", () => ({ useTheme: () => ({ resolvedTheme: "light" }) }));
vi.mock("./viewer-shell", () => ({
  ViewerShell: ({ children }: { children: React.ReactNode }) => children,
}));

describe("AudioPlayer", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(async () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    fetchMaterialBlob.mockReturnValue(new Promise(() => {}));
    host = document.createElement("div");
    root = createRoot(host);
    await act(async () => root.render(<AudioPlayer materialId="m" fileKey="k" />));
  });
  afterEach(() => {
    act(() => root.unmount());
    vi.restoreAllMocks();
    fetchMaterialBlob.mockReset();
  });

  const announceDuration = (seconds: number) =>
    act(async () => {
      const audio = host.querySelector("audio")!;
      Object.defineProperty(audio, "duration", { configurable: true, value: seconds });
      audio.dispatchEvent(new Event("loadedmetadata"));
    });

  it("decodes a short recording for the waveform", async () => {
    await announceDuration(60);
    expect(fetchMaterialBlob).toHaveBeenCalledWith("m");
  });

  it("reads metadata that arrived before the event could be heard", async () => {
    const prototype = HTMLMediaElement.prototype;
    vi.spyOn(prototype, "readyState", "get").mockReturnValue(1);
    vi.spyOn(prototype, "duration", "get").mockReturnValue(60);
    await act(async () => root.render(<AudioPlayer materialId="cached" fileKey="k" />));
    expect(fetchMaterialBlob).toHaveBeenCalledWith("cached");
  });

  it.each([2 * 60 * 60, Infinity])("never downloads a %d s recording to decode it", async (s) => {
    await announceDuration(s);
    expect(host.querySelector("audio")?.getAttribute("src")).toBe("/api/materials/m/file?v=k");
    expect(fetchMaterialBlob).not.toHaveBeenCalled();
  });
});
