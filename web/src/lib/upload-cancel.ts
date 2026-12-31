import { apiRequest } from "@/lib/api-client";

export interface ServerUpload {
    uploadId: string;
    tusUrl?: string;
    multipartUploadId?: string;
}

/** Give back the storage and the pending-upload slot of an upload nobody will use. */
export function cancelServerUpload({ uploadId, tusUrl, multipartUploadId }: ServerUpload): void {
    const cancel = tusUrl
        ? apiRequest(tusUrl, { method: "DELETE", headers: { "Tus-Resumable": "1.0.0" } })
        : multipartUploadId
          ? apiRequest(`/upload/presigned-multipart/${encodeURIComponent(multipartUploadId)}`, { method: "DELETE" })
          : apiRequest(`/upload/${encodeURIComponent(uploadId)}`, { method: "DELETE" });
    // Cleanup jobs reclaim anything this best-effort request does not reach.
    cancel.catch(() => { });
}
