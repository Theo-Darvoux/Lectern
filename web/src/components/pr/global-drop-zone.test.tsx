import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const collectDroppedItems = vi.hoisted(() => vi.fn());

vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("next/navigation", () => ({ usePathname: () => "/browse" }));
vi.mock("@/lib/drop-utils", () => ({ collectDroppedItems }));
vi.mock("@/components/pr/upload-drawer", () => ({ UploadDrawer: () => null }));

import { GlobalDropZone } from "./global-drop-zone";

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;

async function dropOn(target: Element) {
    const event = new Event("drop", { bubbles: true, cancelable: true });
    Object.defineProperty(event, "dataTransfer", { value: { items: [{}] } });
    await act(async () => {
        target.dispatchEvent(event);
    });
}

describe("GlobalDropZone", () => {
    let host: HTMLDivElement;
    let root: Root;

    beforeEach(async () => {
        collectDroppedItems.mockReset();
        collectDroppedItems.mockResolvedValue({ files: [], folders: [], inaccessible: [] });
        host = document.createElement("div");
        document.body.appendChild(host);
        root = createRoot(host);
        await act(async () =>
            root.render(
                <>
                    <div data-testid="replace" onDrop={(e) => e.preventDefault()} />
                    <GlobalDropZone />
                </>,
            ),
        );
    });

    afterEach(async () => {
        await act(async () => root.unmount());
        host.remove();
    });

    it("takes a file dropped anywhere on the page", async () => {
        await dropOn(document.body);
        expect(collectDroppedItems).toHaveBeenCalledOnce();
    });

    it("leaves a file that another drop zone already took", async () => {
        await dropOn(host.querySelector('[data-testid="replace"]')!);
        expect(collectDroppedItems).not.toHaveBeenCalled();
    });
});
