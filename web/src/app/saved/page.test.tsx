import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import SavedPage from "./page";
import { settleQueries, withQueryClient } from "@/test/query";

const api = vi.hoisted(() => ({
  fetchSavedLibrary: vi.fn(),
  fetchCollections: vi.fn(),
  fetchCollection: vi.fn(),
}));

vi.mock("@/lib/collections", async (original) => ({
  ...(await original<typeof import("@/lib/collections")>()),
  ...api,
}));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("@/components/confirm-dialog", () => ({ useConfirmDialog: () => ({ show: vi.fn() }) }));
vi.mock("@/components/saved/saved-card", () => ({
  SavedCard: ({ item }: { item: { title: string } }) => <p>{item.title}</p>,
}));
vi.mock("@/components/saved/saved-batch-bar", () => ({
  SavedBatchBar: ({ onActionComplete }: { onActionComplete: () => void }) => (
    <button data-batch onClick={onActionComplete} />
  ),
}));

const item = (title: string) => ({
  target_type: "material" as const,
  target_id: title,
  title,
  item_type: "document",
  description: null,
  href: `/browse/${title}`,
  added_at: "2026-12-31T00:00:00Z",
});
const collection = (id: string, titles: string[]) => ({
  id,
  name: `Collection ${id}`,
  item_count: titles.length,
  created_at: "",
  updated_at: "",
  contains_target: false,
  items: titles.map(item),
});

describe("SavedPage", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(async () => {
    localStorage.clear();
    host = document.body.appendChild(document.createElement("div"));
    root = createRoot(host);
    api.fetchSavedLibrary.mockResolvedValue({ items: [item("saved-doc")] });
    api.fetchCollections.mockResolvedValue([collection("a", []), collection("b", [])]);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
    vi.resetAllMocks();
  });

  const render = async () => {
    await act(async () => root.render(withQueryClient(<SavedPage />)));
    await settleQueries();
  };
  const open = (name: string) =>
    act(async () => {
      [...host.querySelectorAll("button")].find((b) => b.textContent === name)?.click();
    });

  it("refreshes the open collection after a batch action", async () => {
    api.fetchCollection.mockResolvedValue(collection("a", ["kept", "removed"]));
    await render();
    await open("Collection a");
    await settleQueries();
    expect(host.textContent).toContain("removed");

    api.fetchCollection.mockResolvedValue(collection("a", ["kept"]));
    await act(async () => host.querySelector<HTMLButtonElement>("[data-batch]")?.click());
    await settleQueries();
    expect(host.textContent).toContain("kept");
    expect(host.textContent).not.toContain("removed");
  });

  it("ignores a late answer for a collection that is no longer open", async () => {
    let answerA: (value: unknown) => void = () => {};
    api.fetchCollection.mockImplementation((id: string) =>
      id === "a"
        ? new Promise((resolve) => (answerA = resolve))
        : Promise.resolve(collection("b", ["from-b"])),
    );
    await render();
    await open("Collection a");
    await open("Collection b");
    await act(async () => answerA(collection("a", ["from-a"])));
    await settleQueries();
    expect(host.textContent).toContain("from-b");
    expect(host.textContent).not.toContain("from-a");
  });

  it("shows an error, not an empty library, when loading fails", async () => {
    api.fetchSavedLibrary.mockRejectedValue(new Error("down"));
    await render();
    expect(host.querySelector("[role=alert]")?.textContent).toContain("errors.load");
    expect(host.textContent).not.toContain("emptySaved");
  });
});
