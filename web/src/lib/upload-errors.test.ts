import { describe, expect, it } from "vitest";

import { ApiError } from "@/lib/api-client";
import {
    isMalwareUploadErrorMessage,
    localizeUploadError,
    malwareDetectionReason,
    withMalwareErrorPrefix,
} from "./upload-errors";

describe("localizeUploadError", () => {
    it("never shows the server's own text for a refusal it cannot name", () => {
        const err = new ApiError(400, "Upload intent mismatch", "ERR_INTENT_MISMATCH");
        expect(localizeUploadError(err, (key) => key)).toBe("errors.rejected");
    });
});

describe("upload malware errors", () => {
    it("preserves an explicit scanner reason while hiding the internal marker", () => {
        const message =
            'ERR_MALWARE_DETECTED: File hash matched known malware signature "Win32.Test.Malware".';

        expect(isMalwareUploadErrorMessage(message)).toBe(true);
        expect(malwareDetectionReason(message)).toBe(
            'File hash matched known malware signature "Win32.Test.Malware".',
        );
    });

    it("normalizes legacy malicious status details for upload-state classification", () => {
        expect(withMalwareErrorPrefix("PDF contains embedded executable content")).toBe(
            "ERR_MALWARE_DETECTED: PDF contains embedded executable content",
        );
    });
});
