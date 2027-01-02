import React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const viewerProps = vi.hoisted(() => ({
    markdown: null as Record<string, unknown> | null,
    image: null as Record<string, unknown> | null,
    html: null as Record<string, unknown> | null,
    qcm: null as Record<string, unknown> | null,
}));
const fetchStagedQcm = vi.hoisted(() => vi.fn());
const apiFetch = vi.hoisted(() => vi.fn(() => Promise.resolve({})));

vi.mock("next/navigation", () => ({
    useSearchParams: () => new URLSearchParams(),
    usePathname: () => "/browse/dir-1/mat-1",
}));

// Résout les import() des viewers de façon asynchrone, comme next/dynamic.
vi.mock("next/dynamic", () => ({
    default: (load: () => Promise<React.ComponentType<Record<string, unknown>>>) => {
        return function DynamicViewer(props: Record<string, unknown>) {
            const [Comp, setComp] = React.useState<React.ComponentType<
                Record<string, unknown>
            > | null>(null);
            React.useEffect(() => {
                let mounted = true;
                void load().then((c) => {
                    if (mounted) setComp(() => c);
                });
                return () => {
                    mounted = false;
                };
            }, []);
            return Comp ? <Comp {...props} /> : null;
        };
    },
}));

vi.mock("next-intl", () => ({
    useTranslations: () => {
        const t = (key: string) => key;
        t.rich = (key: string) => key;
        t.has = () => true;
        return t;
    },
}));

// Viewers feuilles stubbés : on observe les props que MaterialViewer leur passe.
vi.mock("@/components/viewers/markdown-viewer", () => ({
    MarkdownViewer: (props: Record<string, unknown>) => {
        viewerProps.markdown = props;
        return <div data-testid="markdown-viewer" />;
    },
}));
vi.mock("@/components/viewers/image-viewer", () => ({
    ImageViewer: (props: Record<string, unknown>) => {
        viewerProps.image = props;
        return <div data-testid="image-viewer" />;
    },
}));
vi.mock("@/components/viewers/html-viewer", () => ({
    HtmlViewer: (props: Record<string, unknown>) => {
        viewerProps.html = props;
        return <div data-testid="html-viewer" />;
    },
}));
vi.mock("@/components/viewers/qcm-viewer", () => ({
    QCMViewer: (props: Record<string, unknown>) => {
        viewerProps.qcm = props;
        return <div data-testid="qcm-viewer" />;
    },
}));

vi.mock("@/lib/qcm-draft", () => ({ fetchStagedQcm }));

vi.mock("@/lib/api-client", async (importOriginal) => {
    const actual = await importOriginal<typeof import("@/lib/api-client")>();
    return {
        ...actual,
        apiFetch,
        apiRequest: vi.fn(() => Promise.resolve(new Response("{}"))),
    };
});

vi.mock("@/components/content-status-badge", () => ({
    ContentStatusBadge: () => null,
    compareMaterialStatus: () => 0,
}));
vi.mock("@/hooks/use-media-query", () => ({ useIsMobile: () => false }));
vi.mock("@/lib/browse-prefetch", () => ({ refreshBrowse: vi.fn() }));
vi.mock("@/lib/material-preview-source", () => ({
    recalculateMaterialThumbnail: vi.fn(),
}));
vi.mock("sonner", () => ({
    toast: { loading: vi.fn(), success: vi.fn(), error: vi.fn() },
}));
vi.mock("@/components/sidebar/shared-sidebar", () => ({ SharedSidebar: () => null }));
vi.mock("@/components/browse/viewer-fab", () => ({ ViewerFab: () => null }));
vi.mock("@/components/browse/breadcrumbs", () => ({
    Breadcrumbs: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
}));
vi.mock("@/components/browse/browse-link", () => ({ navigateBrowse: vi.fn() }));
vi.mock("@/components/annotations/annotation-selection-tooltip", () => ({
    AnnotationSelectionTooltip: () => null,
}));
vi.mock("@/hooks/use-annotations", async () => {
    const React = await import("react");
    return {
        useAnnotations: () => ({ createAnnotation: vi.fn(), threads: [] }),
        AnnotationsContext: React.createContext(null),
    };
});
vi.mock("@/components/browse/item-actions-menu", () => ({
    ItemActionsMenu: ({ children }: { children?: React.ReactNode }) => (
        <div>{children}</div>
    ),
    ItemActionsDropdownTrigger: () => null,
}));
vi.mock("@/hooks/use-download", () => ({
    useDownload: () => ({
        downloadMaterial: vi.fn(),
        downloadQcmAsXml: vi.fn(),
        downloadQcmAsPdf: vi.fn(),
        isDownloading: false,
    }),
}));
vi.mock("@/hooks/use-print", () => ({
    usePrint: () => ({
        print: vi.fn(),
        downloadPdf: vi.fn(),
        isPrinting: false,
        canPrint: false,
    }),
}));

import type { UserBrief } from "@/lib/guest";
import { MIME_QCM } from "@/lib/file-utils";
import { useStagingStore, type EditMaterialOp } from "@/lib/staging-store";
import { useAuthStore } from "@/lib/stores";
import { MaterialViewer } from "./material-viewer";

(globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;

const memberUser: UserBrief = {
    id: "user-1",
    email: "user@example.fr",
    display_name: "User",
    avatar_url: null,
    role: "member",
    onboarded: true,
    auto_approve: false,
};

const liveMarkdown = {
    id: "mat-1",
    directory_id: "dir-1",
    type: "document",
    title: "Live title",
    current_version_info: {
        file_name: "live.md",
        file_size: 100,
        file_mime_type: "text/markdown",
        file_key: "live-key",
    },
};

function stageEdit(op: EditMaterialOp) {
    useStagingStore.setState({
        operations: [{ id: "staged-1", operation: op, stagedAt: Date.now() }],
    });
}

describe("MaterialViewer — source draft pour les viewers non-QCM", () => {
    let host: HTMLDivElement;
    let root: Root;

    beforeEach(() => {
        host = document.createElement("div");
        document.body.appendChild(host);
        root = createRoot(host);
        viewerProps.markdown = null;
        viewerProps.image = null;
        viewerProps.html = null;
        viewerProps.qcm = null;
        fetchStagedQcm.mockReset();
        apiFetch.mockClear();
        useAuthStore.getState().setUser(memberUser);
        useStagingStore.setState({ operations: [] });
    });

    afterEach(async () => {
        await act(async () => root.unmount());
        host.remove();
        useStagingStore.setState({ operations: [] });
        useAuthStore.getState().logout();
        vi.restoreAllMocks();
    });

    async function renderViewer(material: Record<string, unknown>) {
        await act(async () => {
            root.render(<MaterialViewer material={material} breadcrumbs={[]} />);
        });
        // Laisse les import() dynamiques (next/dynamic mocké) et les chargements
        // de draft se résoudre.
        await act(async () => {});
        await act(async () => {});
        await act(async () => {});
    }

    it("Markdown : passe le fileKey et les métadonnées du brouillon au viewer", async () => {
        stageEdit({
            op: "edit_material",
            material_id: "mat-1",
            title: "Draft title",
            file_key: "draft-key",
            file_name: "draft.md",
            file_size: 222,
            file_mime_type: "text/markdown",
        });
        await renderViewer(liveMarkdown);

        expect(viewerProps.markdown).not.toBeNull();
        expect(viewerProps.markdown?.fileKey).toBe("draft-key");
        const materialProp = viewerProps.markdown?.material as Record<string, unknown>;
        expect(materialProp?.title).toBe("Draft title");
    });

    it("mode live sans brouillon : le viewer reçoit la clé et le titre live", async () => {
        await renderViewer(liveMarkdown);

        expect(viewerProps.markdown?.fileKey).toBe("live-key");
        const materialProp = viewerProps.markdown?.material as Record<string, unknown>;
        expect(materialProp?.title).toBe("Live title");
    });

    it("édition sans fichier : clé live conservée, titre du brouillon affiché", async () => {
        stageEdit({
            op: "edit_material",
            material_id: "mat-1",
            title: "Draft title",
        });
        await renderViewer(liveMarkdown);

        expect(viewerProps.markdown?.fileKey).toBe("live-key");
        const materialProp = viewerProps.markdown?.material as Record<string, unknown>;
        expect(materialProp?.title).toBe("Draft title");
    });

    it("viewer binaire (image) : reçoit le fileKey et le nom du brouillon", async () => {
        const liveImage = {
            ...liveMarkdown,
            current_version_info: {
                file_name: "live.png",
                file_size: 100,
                file_mime_type: "image/png",
                file_key: "live-png-key",
            },
        };
        stageEdit({
            op: "edit_material",
            material_id: "mat-1",
            file_key: "draft-png-key",
            file_name: "draft.png",
            file_size: 50,
            file_mime_type: "image/png",
        });
        await renderViewer(liveImage);

        expect(viewerProps.image).not.toBeNull();
        expect(viewerProps.image?.fileKey).toBe("draft-png-key");
        expect(viewerProps.image?.fileName).toBe("draft.png");
    });

    it("HTML racine publié : autorise l’exécution à la demande", async () => {
        await renderViewer({
            ...liveMarkdown,
            current_version_info: {
                file_name: "live.html",
                file_size: 100,
                file_mime_type: "text/html",
                file_key: "live-html-key",
            },
        });

        expect(viewerProps.html?.fileKey).toBe("live-html-key");
        expect(viewerProps.html?.allowExecution).toBe(true);
    });

    it("HTML remplacé dans un brouillon : transmet le fichier mais interdit l’exécution", async () => {
        const liveHtml = {
            ...liveMarkdown,
            current_version_info: {
                file_name: "live.html",
                file_size: 100,
                file_mime_type: "text/html",
                file_key: "live-html-key",
            },
        };
        stageEdit({
            op: "edit_material",
            material_id: "mat-1",
            file_key: "draft-html-key",
            file_name: "draft.html",
            file_size: 50,
            file_mime_type: "text/html",
        });
        await renderViewer(liveHtml);

        expect(viewerProps.html?.fileKey).toBe("draft-html-key");
        expect(viewerProps.html?.fileName).toBe("draft.html");
        expect(viewerProps.html?.materialId).toBe("mat-1");
        expect(viewerProps.html?.allowExecution).toBe(false);
    });

    it("HTML restreint : conserve le viewer mais interdit l’exécution", async () => {
        await renderViewer({
            ...liveMarkdown,
            id: "$draft-html",
            current_version_info: {
                file_name: "draft.html",
                file_size: 100,
                file_mime_type: "text/html",
                file_key: "draft-html-key",
            },
        });

        expect(viewerProps.html?.allowExecution).toBe(false);
    });

    it("HTML en pièce jointe : interdit l’exécution", async () => {
        await renderViewer({
            ...liveMarkdown,
            parent_material_id: "parent-1",
            current_version_info: {
                file_name: "attachment.html",
                file_size: 100,
                file_mime_type: "text/html",
                file_key: "attachment-html-key",
            },
        });

        expect(viewerProps.html?.allowExecution).toBe(false);
    });

    it("QCM : traitement spécial inchangé (clé live + initialData du brouillon)", async () => {
        const fakeQcm = { title: "Draft QCM", questions: [] };
        fetchStagedQcm.mockResolvedValue(fakeQcm);
        const liveQcm = {
            ...liveMarkdown,
            current_version_info: {
                file_name: "live.qcm",
                file_size: 100,
                file_mime_type: MIME_QCM,
                file_key: "live-qcm-key",
            },
        };
        stageEdit({
            op: "edit_material",
            material_id: "mat-1",
            file_key: "draft-qcm-key",
            file_name: "draft.qcm",
            file_mime_type: MIME_QCM,
        });
        await renderViewer(liveQcm);

        // Le brouillon QCM est chargé par le chemin dédié…
        expect(fetchStagedQcm).toHaveBeenCalledWith("draft-qcm-key");
        // …et le viewer QCM garde la clé live + reçoit initialData.
        expect(viewerProps.qcm).not.toBeNull();
        expect(viewerProps.qcm?.fileKey).toBe("live-qcm-key");
        expect(viewerProps.qcm?.initialData).toBe(fakeQcm);
    });
});
