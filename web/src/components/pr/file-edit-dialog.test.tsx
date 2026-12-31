import { act, type ReactNode } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api-client";
import { cancelServerUpload } from "@/lib/upload-cancel";
import { uploadFile } from "@/lib/upload-client";
import { useStagingStore } from "@/lib/staging-store";
import { useConfirmDialog } from "@/components/confirm-dialog";
import { FileEditDialog } from "./file-edit-dialog";

vi.mock("next/dynamic", () => ({ default: () => () => null }));
vi.mock("next-themes", () => ({ useTheme: () => ({ resolvedTheme: "light" }) }));
vi.mock("next-intl", () => {
    const t = Object.assign((key: string) => key, { rich: (key: string) => key });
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

const TARGET = {
    type: "material" as const,
    id: "m",
    data: { title: "Doc", current_version_info: { file_mime_type: "application/pdf", file_name: "doc.pdf" } },
};
const RESULT = {
    uploadId: "server-id",
    file_key: "cas/x",
    size: 1,
    original_size: 1,
    mime_type: "application/pdf",
    content_encoding: null,
    correctedName: "new.pdf",
    wasCompressed: false,
};

describe("FileEditDialog replacement upload", () => {
    let host: HTMLDivElement;
    let root: Root;
    const onOpenChange = vi.fn();

    const render = (open: boolean) =>
        act(async () => root.render(<FileEditDialog open={open} onOpenChange={onOpenChange} target={TARGET} />));
    const pickFile = () =>
        act(async () => {
            const input = host.querySelector<HTMLInputElement>('input[type="file"]')!;
            Object.defineProperty(input, "files", { value: [new File(["x"], "new.pdf")] });
            input.dispatchEvent(new Event("change", { bubbles: true }));
        });

    beforeEach(async () => {
        vi.clearAllMocks();
        useStagingStore.setState({ operations: [] });
        host = document.createElement("div");
        document.body.appendChild(host);
        root = createRoot(host);
        await render(true);
    });

    afterEach(async () => {
        await act(async () => root.unmount());
        host.remove();
    });

    it("stops and cancels a running upload when the dialog closes", async () => {
        vi.mocked(uploadFile).mockReturnValue(new Promise(() => {}));
        await pickFile();
        const options = vi.mocked(uploadFile).mock.calls[0][1]!;
        options.onMultipartStarted!("mp-1");

        await render(false);

        expect(options.signal!.aborted).toBe(true);
        expect(cancelServerUpload).toHaveBeenCalledWith({
            uploadId: options.uploadId,
            multipartUploadId: "mp-1",
        });
    });

    it("leaves the upload to the draft once it is staged", async () => {
        vi.mocked(uploadFile).mockResolvedValue(RESULT);
        await pickFile();
        const stage = [...host.querySelectorAll("button")].find((b) => b.textContent === "addToDraft")!;
        await act(async () => stage.click());

        await render(false);

        expect(useStagingStore.getState().operations[0].operation).toMatchObject({
            file_key: "cas/x",
            upload: { id: "server-id" },
        });
        expect(cancelServerUpload).not.toHaveBeenCalled();
    });

    it("shows a translated error", async () => {
        vi.mocked(uploadFile).mockRejectedValue(new ApiError(400, "Too big", "ERR_FILE_TOO_LARGE"));
        await pickFile();
        expect(host.textContent).toContain("errors.ERR_FILE_TOO_LARGE");
        expect(host.textContent).not.toContain("Too big");
    });

    const button = (text: string) =>
        [...host.querySelectorAll("button")].find((b) => b.textContent === text)!;

    it("closes at once when nothing was changed", async () => {
        await act(async () => button("cancel").click());
        expect(onOpenChange).toHaveBeenCalledWith(false);
        expect(useConfirmDialog.getState().open).toBe(false);
    });

    it("asks before it drops what was typed", async () => {
        await act(async () => {
            const input = host.querySelector<HTMLInputElement>("#edit-replace-desc")!;
            Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "typo");
            input.dispatchEvent(new Event("input", { bubbles: true }));
        });
        await act(async () => button("cancel").click());
        expect(onOpenChange).not.toHaveBeenCalled();

        const confirm = useConfirmDialog.getState();
        expect(confirm.open).toBe(true);
        await act(async () => confirm.onConfirm!());
        expect(onOpenChange).toHaveBeenCalledWith(false);
        confirm.close();
    });
});
