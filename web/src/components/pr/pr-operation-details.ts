import { ApiError, apiFetch } from "@/lib/api-client";
import type { PathSegment } from "./pr-location-breadcrumb";

type RawOperation = Record<string, unknown>;

/** A folder of the tree, or the root when it has no segments. */
export interface OperationLocation {
    segments: PathSegment[];
    url: string;
    isTemp: boolean;
}

interface VersionInfo {
    file_mime_type?: string;
    file_name?: string;
    file_size?: number;
}

/**
 * What a contribution's operation points at, as the server knows it.
 * A location is `null` when the folder no longer exists.
 */
export interface OperationDetails {
    /** The edited, deleted or moved item no longer exists. */
    itemMissing?: boolean;
    itemName?: string;
    itemType?: string;
    materialId?: string;
    fileName?: string;
    fileSize?: number;
    mimeType?: string;
    tags?: string[];
    description?: string;
    metadata?: Record<string, unknown>;
    attachmentCount?: number;
    attachments?: Array<{
        title: string;
        type: string;
        file_name?: string | null;
        file_size?: number | null;
        file_mime_type?: string | null;
        material_id?: string;
    }>;
    source?: OperationLocation | null;
    destination?: OperationLocation | null;
}

const ROOT: OperationLocation = { segments: [], url: "/browse", isTemp: false };

export function locationLabel(location: OperationLocation, rootLabel: string): string {
    return location.segments.map((segment) => segment.name).join(" › ") || rootLabel;
}

/** Fetch an item that may be gone. Any other failure is thrown: it must not look like an answer. */
async function fetchExisting<T>(path: string, signal?: AbortSignal): Promise<T | null> {
    try {
        return await apiFetch<T>(path, { signal });
    } catch (error) {
        if (error instanceof ApiError && error.status === 404) return null;
        throw error;
    }
}

function locationOf(path: { name: string; slug: string }[]): OperationLocation {
    if (path.length === 0) return ROOT;
    return {
        segments: path.map(({ name, slug }) => ({ name, slug })),
        url: `/browse/${path.map(({ slug }) => slug).join("/")}`,
        isTemp: false,
    };
}

/** Find a folder in the tree, or among those the contribution creates (`$` ids). */
export async function resolveLocation(
    directoryId: unknown,
    operations: RawOperation[],
    signal?: AbortSignal,
): Promise<OperationLocation | null> {
    const newFolders: PathSegment[] = [];
    const seen = new Set<string>();
    let id = directoryId ? String(directoryId) : null;
    while (id?.startsWith("$")) {
        const tempId = id;
        const creation = operations.find(
            (op) => op.op === "create_directory" && op.temp_id === tempId,
        );
        if (!creation || seen.has(tempId)) return null;
        seen.add(tempId);
        newFolders.unshift({ name: String(creation.name ?? ""), isTemp: true });
        id = creation.parent_id ? String(creation.parent_id) : null;
    }

    let parent = ROOT;
    if (id) {
        const path = await apiFetch<{ name: string; slug: string }[]>(`/directories/${id}/path`, {
            signal,
        });
        // The server answers an empty path for a deleted folder.
        if (path.length === 0) return null;
        parent = locationOf(path);
    }
    if (newFolders.length === 0) return parent;
    return { segments: [...parent.segments, ...newFolders], url: parent.url, isTemp: true };
}

async function resolveMaterial(
    id: string,
    operations: RawOperation[],
    signal?: AbortSignal,
): Promise<OperationDetails> {
    const [material, attachments] = await Promise.all([
        fetchExisting<{
            title: string;
            type: string;
            directory_id: string | null;
            description: string | null;
            tags: string[];
            metadata: Record<string, unknown>;
            attachment_count?: number;
            current_version_info?: VersionInfo | null;
        }>(`/materials/${id}`, signal),
        fetchExisting<
            Array<{
                id: string;
                title: string;
                type: string;
                current_version_info?: VersionInfo | null;
            }>
        >(`/materials/${id}/attachments`, signal),
    ]);
    if (!material) return { itemMissing: true };

    const version = material.current_version_info;
    return {
        itemName: material.title,
        itemType: material.type,
        materialId: id,
        fileName: version?.file_name ?? undefined,
        fileSize: version?.file_size ?? undefined,
        mimeType: version?.file_mime_type ?? undefined,
        tags: material.tags,
        description: material.description ?? undefined,
        metadata: material.metadata,
        attachmentCount: material.attachment_count || (attachments?.length ?? 0),
        attachments: attachments?.map((attachment) => ({
            title: attachment.title,
            type: attachment.type,
            file_name: attachment.current_version_info?.file_name,
            file_size: attachment.current_version_info?.file_size,
            file_mime_type: attachment.current_version_info?.file_mime_type,
            material_id: attachment.id,
        })),
        source: await resolveLocation(material.directory_id, operations, signal),
    };
}

async function resolveDirectory(id: string, signal?: AbortSignal): Promise<OperationDetails> {
    const [directory, path] = await Promise.all([
        fetchExisting<{
            name: string;
            type: string;
            description: string | null;
            metadata?: Record<string, unknown>;
        }>(`/directories/${id}`, signal),
        apiFetch<{ name: string; slug: string }[]>(`/directories/${id}/path`, { signal }),
    ]);
    if (!directory || path.length === 0) return { itemMissing: true };
    return {
        itemName: directory.name,
        itemType: directory.type || "folder",
        description: directory.description ?? undefined,
        metadata: directory.metadata,
        source: locationOf(path.slice(0, -1)),
    };
}

/** The item an operation changes, which the same contribution may create (`$` ids). */
async function resolveItem(
    kind: "material" | "directory",
    id: string,
    operations: RawOperation[],
    signal?: AbortSignal,
): Promise<OperationDetails> {
    if (id.startsWith("$")) {
        const creation = operations.find((op) => op.temp_id === id);
        if (!creation) return { itemMissing: true };
        return {
            itemName: String(creation.title ?? creation.name ?? ""),
            itemType: String(creation.type ?? (kind === "directory" ? "folder" : "document")),
            source: await resolveLocation(
                creation.directory_id ?? creation.parent_id,
                operations,
                signal,
            ),
        };
    }
    return kind === "directory"
        ? resolveDirectory(id, signal)
        : resolveMaterial(id, operations, signal);
}

/** Load what a reviewer needs to judge an operation. Throws if any part could not be loaded. */
export async function resolveOperationDetails(
    op: RawOperation,
    operations: RawOperation[],
    signal?: AbortSignal,
): Promise<OperationDetails> {
    switch (op.op ?? op.pr_type) {
        case "create_material":
            // A new attachment goes into the folder of its document.
            if (op.parent_material_id && !op.directory_id) {
                const parent = await resolveItem(
                    "material",
                    String(op.parent_material_id),
                    operations,
                    signal,
                );
                return { destination: parent.source ?? null };
            }
        // falls through
        case "create_directory":
            return {
                destination: await resolveLocation(
                    op.directory_id ?? op.parent_id,
                    operations,
                    signal,
                ),
            };
        case "edit_material":
        case "delete_material":
            return resolveItem("material", String(op.material_id), operations, signal);
        case "edit_directory":
        case "delete_directory":
            return resolveItem("directory", String(op.directory_id), operations, signal);
        case "move_item": {
            const kind = op.target_type === "directory" ? "directory" : "material";
            const [item, destination] = await Promise.all([
                resolveItem(kind, String(op.target_id), operations, signal),
                resolveLocation(op.new_parent_id, operations, signal),
            ]);
            return { ...item, destination };
        }
        default:
            return {};
    }
}
