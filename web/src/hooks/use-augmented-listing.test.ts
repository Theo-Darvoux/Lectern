import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { describe, expect, it } from "vitest";
import {
  applyStagedEdits,
  indexStagedOps,
  useAugmentedListing,
  type AugmentedOp,
} from "./use-augmented-listing";
import { useStagingStore, type Operation } from "@/lib/staging-store";
import { useAuthStore } from "@/lib/stores";

const local = (op: Operation, idx = 0): AugmentedOp =>
  ({ ...op, isExternal: false, _previewIdx: undefined, _stagedId: String(idx) }) as AugmentedOp;

describe("indexStagedOps", () => {
  it("keeps a moved item's edits so it stays editable and shows the new title", () => {
    const { mats } = indexStagedOps([
      local({ op: "move_item", target_type: "material", target_id: "m1", new_parent_id: "d2" }),
      local({ op: "edit_material", material_id: "m1", title: "Renamed" }, 1),
    ]);
    const info = mats.get("m1");
    expect(info?.staged).toBe("moved");
    expect(applyStagedEdits({ id: "m1", title: "Old" }, info?.edits)).toMatchObject({
      title: "Renamed",
    });
  });

  it("ranks deletion above move and edit regardless of order", () => {
    const { dirs } = indexStagedOps([
      local({ op: "edit_directory", directory_id: "d1", name: "X" }),
      local({ op: "delete_directory", directory_id: "d1" }, 1),
      local({ op: "move_item", target_type: "directory", target_id: "d1", new_parent_id: null }, 2),
    ]);
    expect(dirs.get("d1")?.staged).toBe("deleted");
  });

  it("returns the same object when there is nothing to overlay", () => {
    const data = { id: "m1", title: "T" };
    expect(applyStagedEdits(data, undefined)).toBe(data);
  });
});

describe("useAugmentedListing draft folders", () => {
  it("leaves a draft folder once submitting the draft removes it", () => {
    useStagingStore.setState({
      operations: [
        {
          id: "s1",
          operation: { op: "create_directory", temp_id: "$dir-1", name: "Draft", parent_id: "d1" },
          stagedAt: 0,
        },
      ],
    });
    const result: { current: ReturnType<typeof useAugmentedListing> | null } = { current: null };
    function TestComponent() {
      result.current = useAugmentedListing({
        directory: { id: "d1", name: "Parent" },
        directories: [],
        materials: [],
        previewOperations: [],
      });
      return null;
    }
    const container = document.createElement("div");
    const root = createRoot(container);
    act(() => root.render(React.createElement(TestComponent)));

    act(() => result.current?.enterGhostDir("$dir-1", "Draft"));
    expect(result.current?.dirId).toBe("$dir-1");

    act(() => useStagingStore.setState({ operations: [] }));
    expect(result.current?.activeGhostDir).toBeNull();
    expect(result.current?.dirId).toBe("d1");
    act(() => root.unmount());
  });

  it("does not show a guest the draft of the last account", () => {
    useStagingStore.setState({
      operations: [
        {
          id: "s1",
          operation: { op: "create_directory", temp_id: "$dir-1", name: "Draft", parent_id: "d1" },
          stagedAt: 0,
        },
      ],
    });
    const guest = { id: "g", email: "", display_name: null, avatar_url: null, role: "guest", onboarded: true, auto_approve: false };
    act(() => useAuthStore.setState({ user: guest }));
    let shown = -1;
    function TestComponent() {
      const listing = useAugmentedListing({
        directory: { id: "d1", name: "Parent" },
        directories: [],
        materials: [],
        previewOperations: [],
      });
      shown = listing.allOps.length;
      return null;
    }
    const root = createRoot(document.createElement("div"));
    act(() => root.render(React.createElement(TestComponent)));
    expect(shown).toBe(0);

    act(() => useAuthStore.setState({ user: { ...guest, role: "student" } }));
    expect(shown).toBe(1);
    act(() => {
      root.unmount();
      useStagingStore.setState({ operations: [] });
      useAuthStore.setState({ user: null });
    });
  });
});
