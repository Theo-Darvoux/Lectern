import { defineConfig } from "vitest/config";
import path from "path";

export default defineConfig({
  test: {
    environment: "jsdom",
    globals: true,
    // Cap per-process worker count: systemd-oomd killed processes when several
    // heavy suites ran at once on a 14 GiB machine (correlation, not proven
    // attribution; see docs/CONTRIBUTING.md). Vitest 4 has no minWorkers option:
    // workers spawn on demand, so the minimum is already 1.
    maxWorkers: 2,
    alias: {
      "@": path.resolve(__dirname, "./src"),
    },
  },
});
