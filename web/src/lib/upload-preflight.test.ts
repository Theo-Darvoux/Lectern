import { describe, expect, it, vi } from "vitest";

vi.mock("./file-utils", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./file-utils")>()),
  sniffFileType: vi.fn(async (file: File) => {
    if (file.name === "locked") throw new DOMException("permission denied");
    return null;
  }),
}));

import { prepareScannedFiles } from "./upload-preflight";

describe("prepareScannedFiles", () => {
  it("keeps readable siblings when MIME sniffing cannot read one file", async () => {
    const good = new File(["%PDF-1.4"], "good.pdf", { type: "application/pdf" });
    const locked = new File(["unknown"], "locked", { type: "application/octet-stream" });

    const result = await prepareScannedFiles([
      { file: good, relativePath: "folder/good.pdf" },
      { file: locked, relativePath: "folder/locked" },
    ]);

    expect(result.files.map((item) => item.relativePath)).toEqual(["folder/good.pdf"]);
    expect(result.unreadable).toEqual(["folder/locked"]);
  });

  // Covers the MIME_TO_EXT canonical mappings through observable behavior
  // (renaming) instead of reading the constant directly.
  it.each([
    { mime: "application/pdf", ext: "pdf" },
    { mime: "image/jpeg", ext: "jpg" },
    { mime: "text/plain", ext: "txt" },
    { mime: "text/markdown", ext: "md" },
  ])("appends the canonical extension .$ext for MIME type $mime", async ({ mime, ext }) => {
    const file = new File(["bytes"], "document", { type: mime });
    const result = await prepareScannedFiles([{ file, relativePath: "folder/document" }]);

    expect(result.unreadable).toEqual([]);
    expect(result.files).toHaveLength(1);
    expect(result.files[0].file.name).toBe(`document.${ext}`);
    expect(result.files[0].file.type).toBe(mime);
  });

  it("keeps a file with an accepted extension as-is instead of renaming it from its MIME type", async () => {
    // ".ipynb" belongs to ACCEPTED_FILE_TYPES: the early return wins over the
    // MIME-driven rename (application/json would otherwise append ".json").
    const file = new File(["{}"], "analysis.ipynb", { type: "application/json" });
    const result = await prepareScannedFiles([{ file, relativePath: "folder/analysis.ipynb" }]);

    expect(result.unreadable).toEqual([]);
    expect(result.files).toHaveLength(1);
    expect(result.files[0].file).toBe(file);
    expect(result.files[0].file.name).toBe("analysis.ipynb");
  });
});
