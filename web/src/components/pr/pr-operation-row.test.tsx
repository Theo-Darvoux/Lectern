import React, { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PRLocationBreadcrumb, PRMoveTransition } from "./pr-location-breadcrumb";
import { PROperationThumbnail } from "./pr-operation-thumbnail";
import { PRDetailPageContent } from "./pr-detail-page-content";
import { ApiError, apiFetch } from "@/lib/api-client";
import { toast } from "sonner";
import { useAuthStore } from "@/lib/stores";
import { settleQueries, withQueryClient } from "@/test/query";

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
  .IS_REACT_ACT_ENVIRONMENT = true;

global.ResizeObserver = class ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
} as unknown as typeof ResizeObserver;

vi.mock("next/navigation", () => ({
  usePathname: () => "/pull-requests/test-pr-id",
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
}));

vi.mock("next-intl", () => ({
  useTranslations: (ns: string) => {
    const t = (key: string, values?: Record<string, unknown>) => {
      if (values) {
        const parts = Object.entries(values).map(([k, v]) => `${k}=${v}`).join(", ");
        return `${ns}.${key} [${parts}]`;
      }
      return `${ns}.${key}`;
    };
    t.rich = (key: string) => `${ns}.${key}`;
    t.raw = (key: string) => `${ns}.${key}`;
    t.has = () => true;
    return t;
  },
  useLocale: () => "en",
}));

vi.mock("@/lib/api-client", () => ({
  apiFetch: vi.fn(),
  ApiError: class ApiError extends Error {
    constructor(public status: number, message: string) {
      super(message);
    }
  },
}));

vi.mock("sonner", () => ({ toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }));

vi.mock("@/lib/material-preview-source", () => ({
  getMaterialThumbnail: vi
    .fn()
    .mockResolvedValue({ url: "https://thumb.example/img.webp", thumbnailType: "webp" }),
  subscribeMaterialThumbnail: vi.fn(() => () => {}),
}));

vi.mock("@/components/pr/pr-comments", () => ({
  PRComments: () => <div data-testid="pr-comments" />,
}));

describe("PRLocationBreadcrumb & PRMoveTransition", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
  });

  it("renders path segments with clickable links and handles temp folders", async () => {
    await act(async () => {
      root.render(
        <PRLocationBreadcrumb
          pathSegments={[
            { name: "Licence 1", slug: "l1" },
            { name: "Mathématiques", slug: "maths" },
            { name: "New Exam Folder", isTemp: true },
          ]}
          rootLabel="Root"
        />,
      );
    });

    expect(host.textContent).toContain("Root");
    expect(host.textContent).toContain("Licence 1");
    expect(host.textContent).toContain("Mathématiques");
    expect(host.textContent).toContain("New Exam Folder");
    expect(host.textContent).toContain("New");

    // Segments with a slug are real links; the temp folder stays plain text.
    expect(host.querySelector("a[href='/browse']")?.textContent).toContain("Root");
    expect(host.querySelector("a[href='/browse/l1']")?.textContent).toContain("Licence 1");
    expect(host.querySelector("a[href='/browse/l1/maths']")?.textContent).toContain("Mathématiques");
    expect(host.querySelector("a[title='New Exam Folder']")).toBeNull();
    expect(host.querySelector("span[title='New Exam Folder']")).not.toBeNull();
  });

  it("renders PRMoveTransition with origin and destination", async () => {
    await act(async () => {
      root.render(
        <PRMoveTransition
          originPath="Root › L1 › Maths"
          originUrl="/browse/l1/maths"
          destPath="Root › L2 › Advanced Maths"
          destUrl="/browse/l2/adv-maths"
          originLabel="Origin"
          destLabel="Destination"
        />,
      );
    });

    expect(host.textContent).toContain("Origin");
    expect(host.textContent).toContain("Root › L1 › Maths");
    expect(host.textContent).toContain("Destination");
    expect(host.textContent).toContain("Root › L2 › Advanced Maths");
  });
});

describe("PROperationThumbnail", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
  });

  it("renders folder thumbnail for directories", async () => {
    await act(async () => {
      root.render(
        withQueryClient(
          <PROperationThumbnail
            isDirectory={true}
            directoryIcon="calculator"
            directoryColor="blue"
            size="md"
          />,
        ),
      );
    });

    // The configured directory icon, not just any svg.
    expect(host.querySelector("svg.lucide-calculator")).not.toBeNull();
    expect(host.querySelector("svg.lucide-external-link")).toBeNull();
  });

  it.each([
    ["external", "https://example.com", "lucide-external-link"],
    ["internal", "/browse/l1/maths", "lucide-link-2"],
  ] as const)("renders the %s link icon for links", async (_kind, targetUrl, iconClass) => {
    await act(async () => {
      root.render(
        withQueryClient(
          <PROperationThumbnail
            materialType="link"
            targetUrl={targetUrl}
            size="md"
          />,
        ),
      );
    });

    expect(host.querySelector(`svg.${iconClass}`)).not.toBeNull();
  });

  it("renders file styled badge with extension label", async () => {
    await act(async () => {
      root.render(
        withQueryClient(
          <PROperationThumbnail
            fileName="course_notes.pdf"
            mimeType="application/pdf"
            materialType="polycopie"
            size="lg"
          />,
        ),
      );
    });

    expect(host.textContent).toContain("PDF");
  });
});

describe("PRDetailPageContent with rich operations", () => {
  let host: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    host = document.createElement("div");
    document.body.appendChild(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
    vi.clearAllMocks();
  });

  it("renders PR details with create, rename, and move operations", async () => {
    vi.mocked(apiFetch).mockImplementation((url: string) => {
      if (url.includes("/pull-requests/test-pr-id")) {
        return Promise.resolve({
          id: "test-pr-id",
          type: "batch",
          status: "open",
          title: "Batch updates to wiki",
          description: "PR with creation, rename and move",
          author: { id: "user-1", display_name: "Alice" },
          created_at: new Date().toISOString(),
          updated_at: new Date().toISOString(),
          payload: [
            {
              op: "create_material",
              title: "Linear Algebra Notes",
              type: "polycopie",
              file_name: "linear_algebra.pdf",
              file_size: 2048576,
              file_mime_type: "application/pdf",
              directory_id: "dir-1",
              attachments: [
                {
                  title: "Cheatsheet",
                  type: "cheatsheet",
                  file_name: "cheatsheet.png",
                  file_size: 512000,
                },
              ],
            },
            {
              op: "edit_material",
              material_id: "mat-2",
              title: "Calculus II - Complete",
              file_name: "calculus_v2.pdf",
              file_size: 4096000,
              file_key: "uploads/user-1/calc.pdf",
            },
            {
              op: "move_item",
              target_type: "material",
              target_id: "mat-3",
              target_title: "Physics Lab 1",
              new_parent_id: "dir-2",
            },
          ],
        }) as never;
      }

      if (url === "/materials/mat-2") {
        return Promise.resolve({
          title: "Calculus II",
          type: "polycopie",
          directory_id: "dir-1",
          current_version_info: {
            file_name: "calculus_v1.pdf",
            file_size: 3000000,
            file_mime_type: "application/pdf",
          },
        }) as never;
      }

      if (url === "/directories/dir-1/path") {
        return Promise.resolve([
          { name: "Licence 1", slug: "l1" },
          { name: "Mathématiques", slug: "maths" },
        ]) as never;
      }

      if (url === "/directories/dir-2/path") {
        return Promise.resolve([
          { name: "Licence 2", slug: "l2" },
          { name: "Physique", slug: "physics" },
        ]) as never;
      }

      return Promise.resolve([]) as never;
    });

    await act(async () => {
      root.render(withQueryClient(<PRDetailPageContent />));
    });

    await act(async () => {
      await new Promise((r) => setTimeout(r, 50));
    });

    // Verify PR title rendered
    expect(host.textContent).toContain("Batch updates to wiki");

    // Verify operations rendered
    expect(host.textContent).toContain("Linear Algebra Notes");
    expect(host.textContent).toContain("PDF");

    // Verify rename diff rendering
    expect(host.textContent).toContain("Calculus II");
    expect(host.textContent).toContain("Calculus II - Complete");

    // Verify move item rendering
    expect(host.textContent).toContain("Physics Lab 1");
  });

  const contribution = (fields: Record<string, unknown>) => ({
    id: "test-pr-id",
    type: "batch",
    status: "open",
    title: "A contribution",
    author: { id: "user-1", display_name: "Alice" },
    created_at: new Date().toISOString(),
    updated_at: new Date().toISOString(),
    ...fields,
  });
  /** Answer each path from `routes`; a missing one fails as a server error. */
  const serve = (routes: Record<string, unknown>) =>
    vi.mocked(apiFetch).mockImplementation((url: string) => {
      const answer = routes[url];
      if (answer instanceof Error) return Promise.reject(answer) as never;
      return (url in routes
        ? Promise.resolve(answer)
        : Promise.reject(new ApiError(500, "down"))) as never;
    });
  const show = async () => {
    await act(async () => root.render(withQueryClient(<PRDetailPageContent />)));
    await settleQueries();
  };
  const click = async (text: string) => {
    const target = [...host.querySelectorAll("button")].find((b) => b.textContent?.includes(text))!;
    await act(async () => target.click());
    await settleQueries();
  };
  const requested = () => vi.mocked(apiFetch).mock.calls.map(([url]) => url);

  it("never shows the current file in place of the proposed one", async () => {
    serve({
      "/pull-requests/test-pr-id": contribution({
        payload: [{ op: "edit_material", material_id: "mat-2", file_key: "cas/new", file_name: "new.pdf" }],
      }),
      "/materials/mat-2": { title: "Calculus", type: "polycopie", directory_id: null },
      "/materials/mat-2/attachments": [],
      "/materials/mat-2/inline": { url: "https://files.example/current.pdf" },
    });
    await show();
    await click("PRDetails.preview");

    expect(requested()).toContain("/pull-requests/test-pr-id/preview?opIndex=0");
    expect(requested()).not.toContain("/materials/mat-2/inline");
    expect(toast.error).toHaveBeenCalledWith("PRDetails.proposedFileFailed");
  });

  it("says that a deletion's details failed to load, instead of placing it at the root", async () => {
    serve({
      "/pull-requests/test-pr-id": contribution({
        payload: [{ op: "delete_material", material_id: "mat-2" }],
      }),
    });
    await show();
    await click("PRDetails.labels.delete_material");

    expect(host.textContent).toContain("PRDetails.detailsFailed");
    expect(host.textContent).not.toContain("PRDetails.root");
    expect(host.querySelector('[role="alert"]')).not.toBeNull();
  });

  it("tells a deleted item from a failed load", async () => {
    serve({
      "/pull-requests/test-pr-id": contribution({
        payload: [{ op: "delete_directory", directory_id: "dir-1" }],
      }),
      "/directories/dir-1": new ApiError(404, "gone"),
      "/directories/dir-1/path": [],
    });
    await show();
    expect(host.textContent).toContain("PRDetails.itemMissing");
    expect(host.textContent).not.toContain("PRDetails.detailsFailed");
  });

  it("previews an approved contribution by its place in the applied list", async () => {
    const first = { op: "create_directory", temp_id: "$d", name: "Folder" };
    const second = { op: "create_material", title: "Notes", type: "document", directory_id: "$d", file_key: "cas/a" };
    serve({
      "/pull-requests/test-pr-id": contribution({
        status: "approved",
        payload: [second, first],
        applied_result: [first, second],
      }),
    });
    await show();
    await click("Notes");
    await click("PRDetails.quickPreview");
    expect(requested()).toContain("/pull-requests/test-pr-id/preview?opIndex=1&applied=true");
  });

  it("uses the expiry date of the server", async () => {
    serve({
      "/pull-requests/test-pr-id": contribution({
        payload: [],
        expires_at: new Date(Date.now() + 20 * 24 * 3600 * 1000).toISOString(),
      }),
    });
    await show();
    expect(host.textContent).toContain("PRDetails.expiresDefault [time=in 20 days]");
  });

  it("updates when another moderator has already decided", async () => {
    useAuthStore.setState({ user: { id: "mod", role: "moderator" } as never });
    const open = contribution({ payload: [] });
    serve({ "/pull-requests/test-pr-id": open });
    await show();
    serve({
      "/pull-requests/test-pr-id": { ...open, status: "rejected", rejection_reason: "Duplicate" },
      "/pull-requests/test-pr-id/approve": new ApiError(400, "This contribution is no longer open"),
    });
    await click("PRDetails.publish");

    expect(host.textContent).toContain("Duplicate");
    expect(host.textContent).not.toContain("PRDetails.publish");
    useAuthStore.setState({ user: null });
  });
});
