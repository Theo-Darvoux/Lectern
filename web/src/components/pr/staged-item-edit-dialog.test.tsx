import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cancelServerUpload } from "@/lib/upload-cancel";
import { uploadFile } from "@/lib/upload-client";
import { useStagingStore } from "@/lib/staging-store";
import { StagedItemEditDialog } from "./staged-item-edit-dialog";

vi.mock("next-intl", () => {
    const t = (key: string) => key;
    return { useTranslations: () => t };
});
vi.mock("@/lib/upload-cancel", () => ({ cancelServerUpload: vi.fn() }));
vi.mock("@/lib/upload-client", () => ({
    uploadFile: vi.fn(),
    logicalFileSize: (result: { size: number }) => result.size,
}));
vi.mock("@/components/ui/dialog", () => {
    const Box = ({ children }: { children: ReactNode }) => <div>{children}</div>;
    return {
        Dialog: ({ open, children }: { open: boolean; children: ReactNode }) => (open ? <div>{children}</div> : null),
        DialogContent: Box,
        DialogHeader: Box,
        DialogTitle: Box,
        DialogDescription: Box,
        DialogFooter: Box,
    };
});

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;

const RESULT = {
    uploadId: "new-id",
    file_key: "cas/new",
    size: 1,
    original_size: 1,
    mime_type: "application/pdf",
    content_encoding: null,
    correctedName: "new.pdf",
    wasCompressed: false,
};

describe("StagedItemEditDialog replacement upload", () => {
    let host: HTMLDivElement;
    let root: Root;

    const pickFile = () =>
        act(async () => {
            const input = host.querySelector<HTMLInputElement>('input[type="file"]')!;
            Object.defineProperty(input, "files", { value: [new File(["x"], "new.pdf")] });
            input.dispatchEvent(new Event("change", { bubbles: true }));
        });
    const click = (label: string) =>
        act(async () => [...host.querySelectorAll("button")].find((b) => b.textContent === label)!.click());

    beforeEach(async () => {
        vi.clearAllMocks();
        useStagingStore.setState({
            operations: [
                {
                    id: "entry",
                    stagedAt: Date.now(),
                    operation: {
                        op: "create_material",
                        directory_id: null,
                        title: "Doc",
                        type: "document",
                        file_key: "cas/old",
                        file_name: "old.pdf",
                        file_size: 1,
                        file_mime_type: "application/pdf",
                        upload: { id: "old-id", uploadedAt: Date.now() },
                    },
                },
            ],
        });
        host = document.createElement("div");
        document.body.appendChild(host);
        root = createRoot(host);
        await act(async () => root.render(<StagedItemEditDialog stagedId="entry" onClose={() => {}} />));
    });

    afterEach(async () => {
        await act(async () => root.unmount());
        host.remove();
    });

    it("stops and cancels a running upload when the user gives up", async () => {
        vi.mocked(uploadFile).mockReturnValue(new Promise(() => {}));
        await pickFile();
        const options = vi.mocked(uploadFile).mock.calls[0][1]!;
        options.onMultipartStarted!("mp-1");

        await click("cancel");

        expect(options.signal!.aborted).toBe(true);
        expect(cancelServerUpload).toHaveBeenCalledExactlyOnceWith({
            uploadId: options.uploadId,
            multipartUploadId: "mp-1",
        });
    });

    it("cancels a finished upload that is not saved", async () => {
        vi.mocked(uploadFile).mockResolvedValue(RESULT);
        await pickFile();
        const { uploadId } = vi.mocked(uploadFile).mock.calls[0][1]!;

        await click("cancel");

        expect(cancelServerUpload).toHaveBeenCalledExactlyOnceWith({ uploadId });
    });

    it("cancels only the replaced file once saved", async () => {
        vi.mocked(uploadFile).mockResolvedValue(RESULT);
        await pickFile();

        await click("save");
        await act(async () => root.render(null));

        expect(useStagingStore.getState().operations[0].operation).toMatchObject({
            file_key: "cas/new",
            upload: { id: "new-id" },
        });
        expect(cancelServerUpload).toHaveBeenCalledExactlyOnceWith({ uploadId: "old-id" });
    });
});
