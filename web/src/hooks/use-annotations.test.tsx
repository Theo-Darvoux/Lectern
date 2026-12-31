import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";

import { useAnnotations, type AnnotationsAPI } from "./use-annotations";

const { apiFetch, subscribeToSSE } = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  subscribeToSSE: vi.fn(),
}));
vi.mock("@/lib/api-client", () => ({ apiFetch }));
vi.mock("@/lib/sse-client", () => ({ subscribeToSSE }));
vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));
vi.mock("next-intl", () => {
  const t = (key: string) => key;
  return { useTranslations: () => t };
});

const annotation = (id: string, materialId: string) => ({
  id,
  material_id: materialId,
  thread_id: id,
  reply_to_id: null,
  body: id,
});
const page = (materialId: string, ...ids: string[]) => ({
  items: ids.map((id) => ({ root: annotation(id, materialId), replies: [] })),
  total: ids.length,
  next_cursor: null,
});

describe("useAnnotations", () => {
  let root: Root;
  let api: AnnotationsAPI;

  function Probe({ materialId }: { materialId: string }) {
    api = useAnnotations(materialId);
    return null;
  }
  const open = (materialId: string) =>
    act(async () => root.render(<Probe materialId={materialId} />));
  const shown = () => api.threads.map((thread) => thread.root.id);

  beforeEach(() => {
    root = createRoot(document.createElement("div"));
    subscribeToSSE.mockReturnValue({ close: vi.fn() });
  });
  afterEach(() => {
    act(() => root.unmount());
    vi.resetAllMocks();
  });

  it("shows only the annotations of the open document after a quick change", async () => {
    let answerFirst: (value: unknown) => void = () => {};
    apiFetch.mockImplementation((path: string) =>
      path.startsWith("/materials/first/")
        ? new Promise((resolve) => (answerFirst = resolve))
        : Promise.resolve(page("second", "b")),
    );
    await open("first");
    await open("second");
    await act(async () => answerFirst(page("first", "a")));

    expect(shown()).toEqual(["b"]);
    expect(api.loading).toBe(false);
  });

  it("drops an annotation created on the previous document", async () => {
    let answerCreate: (value: unknown) => void = () => {};
    apiFetch.mockImplementation((path: string, init?: RequestInit) =>
      init?.method === "POST"
        ? new Promise((resolve) => (answerCreate = resolve))
        : Promise.resolve(page(path.split("/")[2])),
    );
    await open("first");
    const creation = api.createAnnotation("late");
    await open("second");
    await act(async () => {
      answerCreate(annotation("late", "first"));
      await creation;
    });
    expect(shown()).toEqual([]);
  });

  it("keeps the annotation when the server refuses to delete it", async () => {
    apiFetch.mockResolvedValue(page("doc", "a"));
    await open("doc");
    apiFetch.mockRejectedValue(new Error("forbidden"));
    await act(async () => api.deleteAnnotation("a"));

    expect(shown()).toEqual(["a"]);
    expect(toast.error).toHaveBeenCalledWith("deleteFailed");
  });

  it("counts a deletion once when the live event arrives too", async () => {
    apiFetch.mockResolvedValue(page("doc", "a", "b"));
    await open("doc");
    const { listeners } = subscribeToSSE.mock.calls.at(-1)![0];
    await act(async () => api.deleteAnnotation("a"));
    await act(async () =>
      listeners.annotation_deleted({ data: JSON.stringify({ id: "a", thread_id: "a" }) }),
    );

    expect(shown()).toEqual(["b"]);
    expect(api.total).toBe(1);
  });
});
