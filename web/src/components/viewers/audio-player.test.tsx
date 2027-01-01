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
    expect(fetchMaterialBlob).toHaveBeenCalledWith("m", "k");
  });

  it("reads metadata that arrived before the event could be heard", async () => {
    const prototype = HTMLMediaElement.prototype;
    vi.spyOn(prototype, "readyState", "get").mockReturnValue(1);
    vi.spyOn(prototype, "duration", "get").mockReturnValue(60);
    await act(async () => root.render(<AudioPlayer materialId="cached" fileKey="k" />));
    expect(fetchMaterialBlob).toHaveBeenCalledWith("cached", "k");
  });

  it.each([2 * 60 * 60, Infinity])("never downloads a %d s recording to decode it", async (s) => {
    await announceDuration(s);
    expect(host.querySelector("audio")?.getAttribute("src")).toBe(
      "/api/materials/m/file?file_key=k",
    );
    expect(fetchMaterialBlob).not.toHaveBeenCalled();
  });

  it("expose le seek comme un slider accessible au clavier", async () => {
    await announceDuration(60);
    const slider = host.querySelector('[role="slider"]') as HTMLElement | null;
    expect(slider).not.toBeNull();
    expect(slider?.tabIndex).toBe(0);
    expect(slider?.getAttribute("aria-label")).toBe("seek");
    expect(slider?.getAttribute("aria-valuemin")).toBe("0");
    expect(slider?.getAttribute("aria-valuemax")).toBe("60");
    expect(slider?.getAttribute("aria-valuenow")).toBe("0");
  });

  it("flèches/Home/End déplacent la position de lecture (pas de 10 s, borné)", async () => {
    await announceDuration(60);
    const slider = host.querySelector('[role="slider"]') as HTMLElement;
    const press = async (key: string) =>
      act(async () => {
        slider.dispatchEvent(
          new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }),
        );
      });

    await press("ArrowRight");
    expect(slider.getAttribute("aria-valuenow")).toBe("10");
    await press("ArrowRight");
    expect(slider.getAttribute("aria-valuenow")).toBe("20");
    await press("ArrowLeft");
    expect(slider.getAttribute("aria-valuenow")).toBe("10");
    await press("End");
    expect(slider.getAttribute("aria-valuenow")).toBe("60");
    await press("ArrowRight"); // borné à la durée
    expect(slider.getAttribute("aria-valuenow")).toBe("60");
    await press("Home");
    expect(slider.getAttribute("aria-valuenow")).toBe("0");
    await press("ArrowLeft"); // borné à 0
    expect(slider.getAttribute("aria-valuenow")).toBe("0");
  });

  it("chaque bouton a un nom accessible", () => {
    const buttons = Array.from(host.querySelectorAll("button"));
    expect(buttons.length).toBeGreaterThan(0);
    for (const btn of buttons) {
      const name = btn.getAttribute("aria-label") ?? btn.textContent?.trim();
      expect(name, `bouton sans nom accessible: ${btn.outerHTML.slice(0, 120)}`).toBeTruthy();
    }
    expect(host.querySelector('button[aria-label="skipBack"]')).not.toBeNull();
    expect(host.querySelector('button[aria-label="play"]')).not.toBeNull();
    expect(host.querySelector('button[aria-label="skipForward"]')).not.toBeNull();
    expect(host.querySelector('button[aria-label="mute"]')).not.toBeNull();
  });

  it("le curseur de volume a un label accessible", () => {
    const range = host.querySelector('input[type="range"]');
    expect(range?.getAttribute("aria-label")).toBe("volume");
  });

  it("axe-core (button-name, label, aria-input-field-name, aria-valid-attr-value) ne remonte aucune violation", async () => {
    await announceDuration(60);
    document.body.appendChild(host);
    try {
      const axe = (
        await import(
          "../../../node_modules/.pnpm/axe-core@4.14.1/node_modules/axe-core/axe.js"
        )
      ).default;
      const results = await axe.run(host, {
        runOnly: {
          type: "rule",
          values: ["button-name", "label", "aria-input-field-name", "aria-valid-attr-value"],
        },
      });
      expect(
        results.violations.map((v) => `${v.id} (${v.nodes.length} nœud(s))`),
      ).toEqual([]);
    } finally {
      host.remove();
    }
  });
});
