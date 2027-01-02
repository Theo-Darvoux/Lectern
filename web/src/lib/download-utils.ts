export class IncompleteDownloadError extends Error {
    constructor(message: string) {
        super(message);
        this.name = "IncompleteDownloadError";
    }
}

/** A compressed response reports the encoded length, not the decoded size. */
function isContentEncoded(res: Response): boolean {
    const enc = res.headers.get("content-encoding");
    return !!enc && enc.toLowerCase() !== "identity";
}

/** Throw if the downloaded payload is empty or shorter than its declared length. */
export function assertComplete(actualBytes: number, res: Response): void {
    if (actualBytes === 0) {
        throw new IncompleteDownloadError("Downloaded file was empty");
    }
    const declared = res.headers.get("content-length");
    if (declared && !isContentEncoded(res)) {
        const expected = Number(declared);
        if (Number.isFinite(expected) && expected > 0 && actualBytes < expected) {
            throw new IncompleteDownloadError(
                `Download truncated (${actualBytes}/${expected} bytes)`,
            );
        }
    }
}
