import { act, type ChangeEvent } from "react";
import { createRoot } from "react-dom/client";
import { expect, it, vi } from "vitest";
import { useUploadQueue } from "@/lib/upload-queue";
import { attachUploadFile, restartUpload } from "@/lib/upload-runtime";
import { useUploadEngine } from "./use-upload-engine";

vi.mock("next-intl", () => {
    const t = (key: string) => key;
    return { useTranslations: () => t };
});
vi.mock("@/hooks/use-auth", () => ({ useAuth: () => ({ user: null }) }));
vi.mock("@/lib/upload-client", () => ({ getUploadConfig: vi.fn(() => new Promise(() => {})) }));
vi.mock("@/lib/upload-runtime", () => ({
    attachUploadFile: vi.fn(),
    pauseUpload: vi.fn(),
    removeUpload: vi.fn(),
    restartUpload: vi.fn(),
    resumeProcessingAfterReload: vi.fn(),
}));

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;

it("re-attaches a file whose name was corrected, under its corrected name", async () => {
    useUploadQueue.setState({
        items: [{
            clientId: "a",
            uploadId: "u",
            sourcePath: "scan",
            fileName: "scan.pdf",
            fileSize: 3,
            fileLastModified: 1_000,
            fileMimeType: "application/pdf",
            title: "Scan",
            status: "error",
            progress: 0,
            processingStatus: "",
            targetDirPath: "",
            referenceLost: true,
        }],
    });
    let engine!: ReturnType<typeof useUploadEngine>;
    function Harness() {
        engine = useUploadEngine({ open: false, onOpenChange: () => {}, directoryId: null });
        return null;
    }
    const root = createRoot(document.createElement("div"));
    await act(async () => root.render(<Harness />));

    await act(async () => engine.setReAttachingClientId("a"));
    const picked = new File(["pdf"], "scan", { lastModified: 1_000 });
    await act(async () =>
        engine.handleReAttach({ target: { files: [picked], value: "" } } as unknown as ChangeEvent<HTMLInputElement>),
    );

    const [, attached] = vi.mocked(attachUploadFile).mock.calls[0];
    expect(attached).toMatchObject({ name: "scan.pdf", type: "application/pdf", lastModified: 1_000 });
    expect(restartUpload).toHaveBeenCalledWith("a", expect.any(Function));
    await act(async () => root.unmount());
});
