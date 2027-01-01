import React, { act, useSyncExternalStore } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createRoot, type Root } from "react-dom/client";
import { apiFetchWithResponse } from "@/lib/api-client";
import { PRList } from "./pr-list";
import type { PullRequestOut } from "@/components/home/types";
import { settleQueries, withQueryClient } from "@/test/query";

// Like Next: useSearchParams follows window.history.
const urlListeners = new Set<() => void>();
const replaceState = window.history.replaceState.bind(window.history);
window.history.replaceState = (...args: Parameters<History["replaceState"]>) => {
  replaceState(...args);
  urlListeners.forEach((listener) => listener());
};
vi.mock("next/navigation", () => ({
  useSearchParams: () => {
    const search = useSyncExternalStore(
      (listener) => {
        urlListeners.add(listener);
        return () => urlListeners.delete(listener);
      },
      () => window.location.search,
    );
    return new URLSearchParams(search);
  },
}));
vi.mock("next-intl", () => {
  const translate = Object.assign((key: string) => key, { has: () => true });
  return {
    useTranslations: () => translate,
    useLocale: () => "en",
  };
});
vi.mock("@/lib/api-client", () => ({
  apiFetch: vi.fn().mockResolvedValue({ open: 1, approved: 0, rejected: 0, cancelled: 0, mine: 0 }),
  apiFetchWithResponse: vi.fn(),
}));
vi.mock("@/lib/sse-client", () => ({
  subscribeToSSE: () => ({ close: vi.fn() }),
}));
vi.mock("@/lib/stores", () => ({
  usePRStore: { getState: () => ({ setOpenPRCount: vi.fn(), setListSearch: vi.fn() }) },
  useAuthStore: (selector: (state: { user: null; isAuthenticated: boolean }) => unknown) =>
    typeof selector === "function"
      ? selector({ user: null, isAuthenticated: false })
      : { user: null, isAuthenticated: false },
}));
vi.mock("./pr-card", () => ({
  PRCard: ({ pr }: { pr: PullRequestOut }) => <article>{pr.title}</article>,
}));

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const pr = (title: string, id = title) => ({ id, title, type: "create_material", created_at: new Date().toISOString() }) as PullRequestOut;
const result = (data: PullRequestOut[], total = data.length) => ({
  data,
  response: new Response(null, { headers: { "X-Total-Count": String(total) } }),
});

describe("PRList", () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.history.replaceState(null, "", "/pull-requests");
    container = document.createElement("div");
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.clearAllMocks();
  });

  it("keeps contributions visible while a different status loads", async () => {
    let resolveApproved: ((value: ReturnType<typeof result>) => void) | undefined;
    const approved = new Promise<ReturnType<typeof result>>((resolve) => {
      resolveApproved = resolve;
    });
    vi.mocked(apiFetchWithResponse).mockImplementation((url) => {
      const path = String(url);
      if (path.includes("status=approved")) return approved as never;
      return Promise.resolve(result([pr("Open contribution")])) as never;
    });

    await act(async () => {
      root.render(withQueryClient(<PRList />));
    });
    await settleQueries();

    const approvedButton = Array.from(container.querySelectorAll("button"))
      .find((button) => button.textContent?.includes("approved"));
    await act(async () => {
      approvedButton?.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    });
    await settleQueries();

    expect(container.textContent).toContain("Open contribution");
    expect(container.querySelector('[aria-busy="true"]')).not.toBeNull();

    await act(async () => {
      resolveApproved?.(result([pr("Approved contribution")]));
      await approved;
    });
    await settleQueries();
    expect(container.textContent).toContain("Approved contribution");
  });

  it("sends the search query to the server and shows its results", async () => {
    vi.mocked(apiFetchWithResponse).mockImplementation((url) => {
      const all = [pr("Mathematics Exam 2024", "pr-1"), pr("Physics Lecture Notes", "pr-2")];
      const search = new URL(String(url), "http://test").searchParams.get("search");
      return Promise.resolve(
        result(search ? all.filter((item) => item.title.includes(search)) : all),
      ) as never;
    });

    await act(async () => {
      root.render(withQueryClient(<PRList />));
    });
    await settleQueries();

    expect(container.textContent).toContain("Mathematics Exam 2024");
    expect(container.textContent).toContain("Physics Lecture Notes");

    const searchInput = container.querySelector("input[type='text']") as HTMLInputElement;
    expect(searchInput).not.toBeNull();

    await act(async () => {
      const nativeSetter = Object.getOwnPropertyDescriptor(
        window.HTMLInputElement.prototype,
        "value",
      )?.set;
      nativeSetter?.call(searchInput, "Physics");
      searchInput.dispatchEvent(new Event("input", { bubbles: true }));
      searchInput.dispatchEvent(new Event("change", { bubbles: true }));
      // Let the search debounce elapse.
      await new Promise((resolve) => setTimeout(resolve, 350));
    });
    await settleQueries();

    expect(
      vi.mocked(apiFetchWithResponse).mock.calls.some(([url]) => String(url).includes("search=Physics")),
    ).toBe(true);
    expect(container.textContent).toContain("Physics Lecture Notes");
    expect(container.textContent).not.toContain("Mathematics Exam 2024");
  });

  const listCalls = () =>
    vi.mocked(apiFetchWithResponse).mock.calls.map(([url]) => new URL(String(url), "http://test").searchParams);
  const button = (text: string) =>
    Array.from(container.querySelectorAll("button")).find((item) => item.textContent?.includes(text))!;

  it("restores the page and filters from the URL, and keeps them there", async () => {
    vi.mocked(apiFetchWithResponse).mockResolvedValue(result([pr("Some contribution")], 100) as never);
    window.history.replaceState(null, "", "/pull-requests?status=approved&type=move_item&page=3");

    await act(async () => root.render(withQueryClient(<PRList />)));
    await settleQueries();
    expect(Object.fromEntries(listCalls()[0])).toMatchObject({ status: "approved", op_type: "move_item", page: "3" });

    await act(async () => button("older").click());
    await settleQueries();
    expect(window.location.search).toBe("?status=approved&type=move_item&page=4");

    await act(async () => button("rejected").click());
    await settleQueries();
    expect(window.location.search).toBe("?status=rejected&type=move_item");
  });

  it("resets filters and refetches when the URL returns to the plain list", async () => {
    vi.mocked(apiFetchWithResponse).mockResolvedValue(result([pr("Some contribution")]) as never);
    window.history.replaceState(null, "", "/pull-requests?status=approved&search=maths");
    await act(async () => root.render(withQueryClient(<PRList />)));
    await settleQueries();

    // No link inside PRList targets the plain list: this mimics an external
    // link (e.g. the navigation bar's) to /pull-requests, which changes the URL
    // under the mounted component (see usePRListFilters) rather than a click.
    await act(async () => window.history.replaceState(null, "", "/pull-requests"));
    await act(async () => new Promise((resolve) => setTimeout(resolve, 350)));
    await settleQueries();

    expect(window.location.search).toBe("");
    expect(listCalls().at(-1)!.has("status")).toBe(false);
    expect(listCalls().at(-1)!.has("search")).toBe(false);
  });

  it("goes back to the first page when the page in the URL is empty", async () => {
    vi.mocked(apiFetchWithResponse).mockImplementation((url) =>
      Promise.resolve(String(url).includes("page=9") ? result([], 1) : result([pr("Only one")])) as never);
    window.history.replaceState(null, "", "/pull-requests?page=9");
    await act(async () => root.render(withQueryClient(<PRList />)));
    await settleQueries();
    await settleQueries();
    expect(container.textContent).toContain("Only one");
    expect(window.location.search).toBe("");
  });
});
