import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useConfirmDialog } from "@/components/confirm-dialog";
import { deleteQcmAutosave, readQcmAutosave, writeQcmAutosave } from "@/lib/qcm-autosave";
import { processQcmImageFile } from "@/lib/qcm-image-utils";
import type { QCMFile } from "@/lib/qcm-types";
import { useAuthStore } from "@/lib/stores";
import { QCMAutosavedEditor } from "./qcm-autosaved-editor";

vi.mock("next-intl", () => {
  const t = (key: string) => key;
  return { useTranslations: () => t, useLocale: () => "fr" };
});
vi.mock("@/components/viewers/qcm-viewer", () => ({ QCMViewer: () => null }));
vi.mock("@/lib/qcm-limits", () => ({
  useQcmLimits: () => ({
    max_answers_per_question: 10,
    max_questions_per_qcm: 100,
    max_images_per_qcm: 30,
    max_image_chars: 500_000,
  }),
}));
vi.mock("@/lib/qcm-autosave", () => ({
  readQcmAutosave: vi.fn(),
  writeQcmAutosave: vi.fn(),
  deleteQcmAutosave: vi.fn(),
}));
vi.mock("@/lib/qcm-image-utils", async (original) => ({
  ...(await original<typeof import("@/lib/qcm-image-utils")>()),
  processQcmImageFile: vi.fn(),
}));

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
  .IS_REACT_ACT_ENVIRONMENT = true;

const KEY = "u1|edit:m1";
const qcm = (text: string): QCMFile => ({
  version: 1,
  chapters: [
    {
      id: "c",
      title: "C",
      questions: [{ id: "q", text, answers: [{ id: "a", text: "", correct: true }] }],
    },
  ],
});

describe("QCMAutosavedEditor", () => {
  let host: HTMLDivElement;
  let root: Root;
  const onSubmit = vi.fn();

  const questionField = () =>
    host.querySelector<HTMLTextAreaElement>('textarea[placeholder="questionText"]')!;
  const type = (field: HTMLTextAreaElement, value: string) =>
    act(async () => {
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(field, value);
      field.dispatchEvent(new Event("input", { bubbles: true }));
    });
  const click = (label: string) =>
    act(async () => [...host.querySelectorAll("button")].find((b) => b.textContent === label)!.click());
  const render = () =>
    act(async () =>
      root.render(
        <QCMAutosavedEditor
          slot="edit:m1"
          baseVersion={2}
          initialData={qcm("saved")}
          initialMeta={{ title: "T" }}
          onSubmit={onSubmit}
          onSaveDraft={vi.fn()}
        />,
      ),
    );

  beforeEach(() => {
    vi.clearAllMocks();
    vi.useFakeTimers();
    vi.mocked(readQcmAutosave).mockResolvedValue(null);
    vi.mocked(writeQcmAutosave).mockResolvedValue(true);
    useAuthStore.setState({ user: { id: "u1" } as never });
    host = document.body.appendChild(document.createElement("div"));
    root = createRoot(host);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
    vi.useRealTimers();
  });

  it("stores edits after a delay, and nothing before the first edit", async () => {
    await render();
    await act(async () => vi.advanceTimersByTimeAsync(5000));
    expect(writeQcmAutosave).not.toHaveBeenCalled();

    await type(questionField(), "edited");
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(writeQcmAutosave).toHaveBeenCalledTimes(1);
    expect(vi.mocked(writeQcmAutosave).mock.calls[0][0]).toMatchObject({
      key: KEY,
      baseVersion: 2,
      meta: { title: "T" },
    });
  });

  it("stores the last edit when the editor closes", async () => {
    await render();
    await type(questionField(), "edited");
    await act(async () => root.render(null));
    const [edits] = vi.mocked(writeQcmAutosave).mock.calls[0];
    expect(edits.qcm.chapters[0].questions[0].text).toBe("edited");
  });

  it("warns before unloading only while edits are not stored", async () => {
    const unload = () => {
      const event = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(event);
      return event.defaultPrevented;
    };
    vi.mocked(writeQcmAutosave).mockResolvedValue(false);
    await render();
    expect(unload()).toBe(false);
    await type(questionField(), "edited");
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    expect(unload()).toBe(true);
    vi.mocked(writeQcmAutosave).mockResolvedValue(true);
    unload();
    await act(async () => {});
    expect(unload()).toBe(false);
  });

  it("restores edits with the version they started from, and can discard them", async () => {
    vi.mocked(readQcmAutosave).mockResolvedValue({
      key: KEY, savedAt: 1, qcm: qcm("restored"), meta: { title: "R", type: "qcm" }, baseVersion: 1,
    });
    await render();
    expect(questionField().value).toBe("restored");
    expect(host.textContent).toContain("outdated");
    onSubmit.mockResolvedValue(false);
    await click("submit");
    expect(onSubmit.mock.calls[0][2]).toBe(1);
    expect(deleteQcmAutosave).not.toHaveBeenCalled();

    await click("discard");
    await act(async () => useConfirmDialog.getState().onConfirm!());
    expect(deleteQcmAutosave).toHaveBeenCalledWith(KEY);
    expect(questionField().value).toBe("saved");
    onSubmit.mockResolvedValue(true);
    await click("submit");
    expect(onSubmit.mock.calls[1][2]).toBe(2);
  });

  it("forgets the edits once they are submitted", async () => {
    onSubmit.mockResolvedValue(true);
    await render();
    await type(questionField(), "edited");
    await click("submit");
    await act(async () => root.render(null));
    expect(deleteQcmAutosave).toHaveBeenCalledWith(KEY);
    expect(writeQcmAutosave).not.toHaveBeenCalled();
  });

  it("inserts every image, and keeps what is typed while they are encoded", async () => {
    const encoded: Array<(url: string) => void> = [];
    vi.mocked(processQcmImageFile).mockImplementation(
      () => new Promise((resolve) => encoded.push(resolve)),
    );
    await render();
    const input = host.querySelectorAll<HTMLInputElement>('input[accept="image/*"]')[0];
    const files = ["1", "2"].map((name) => new File(["x"], name, { type: "image/png" }));
    Object.defineProperty(input, "files", { value: files });
    await act(async () => input.dispatchEvent(new Event("change", { bubbles: true })));
    await type(questionField(), "typed");
    await act(async () => encoded[0]("data:image/png;base64,AAAA"));
    await act(async () => encoded[1]("data:image/png;base64,BBBB"));

    expect(questionField().value).toContain("typed");
    expect(questionField().value.match(/qcmimg:/g)).toHaveLength(2);
    await act(async () => vi.advanceTimersByTimeAsync(1000));
    const [edits] = vi.mocked(writeQcmAutosave).mock.lastCall!;
    expect(Object.keys(edits.qcm.images!)).toHaveLength(2);
  });
});
