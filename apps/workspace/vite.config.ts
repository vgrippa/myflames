import { createHash } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { THEME_IDS } from "./src/themes";
import { FIND_WORKER_SOURCE } from "./src/editor/find";
import { defineConfig } from "vite";

const repo = fileURLToPath(new URL("../..", import.meta.url));
const mermaidLayoutStub = fileURLToPath(new URL("./src/mermaidLayoutStub.ts", import.meta.url));

function files(relative: string, root: string): string[] {
  return readdirSync(join(root, relative), { withFileTypes: true })
    .filter((entry) => !entry.name.startsWith("."))
    .flatMap((entry) => {
      const path = relative + "/" + entry.name;
      return entry.isDirectory() ? files(path, root) : [path];
    });
}

/** Same byte-based path\0content\0 algorithm as test/test_workspace_assets.py. */
export function sourcesSha(root: string = repo): string {
  const hash = createHash("sha256");
  const paths = [...files("apps/workspace/src", root),
    "apps/workspace/index.html", "apps/workspace/vite.config.ts",
    "apps/workspace/tsconfig.json", "apps/workspace/package-lock.json",
    "docs/brand/myflames-app-logo.png"];
  // UTF-8 byte order agrees with Python even for supplementary Unicode names.
  paths.sort((a, b) => Buffer.compare(Buffer.from(a, "utf8"), Buffer.from(b, "utf8")));
  for (const path of paths) {
    const bytes = readFileSync(join(root, path));
    hash.update(path, "utf8").update("\0");
    // Drop only CR bytes immediately before LF; never decode binary inputs.
    let start = 0;
    for (let i = 0; i + 1 < bytes.length; i++) {
      if (bytes[i] === 13 && bytes[i + 1] === 10) {
        hash.update(bytes.subarray(start, i));
        start = i + 1;
      }
    }
    hash.update(bytes.subarray(start)).update("\0");
  }
  return hash.digest("hex");
}

export function validateThemeIds(ids: readonly string[]): void {
  if (ids.some(id => !/^[a-z]+(-[a-z]+)*$/.test(id))) {
    throw new Error("Theme ids must contain lowercase words separated by hyphens.");
  }
}
export default defineConfig({
  base: "/",
  resolve: {
    // The Database diagram pins Mermaid to the dagre layout (src/mermaid-config.json
    // lists layout in `secure`), so the ELK layout never runs. Replace elkjs (a
    // 1.5 MB chunk, EPL-2.0 OR GPL-3.0-or-later) and Mermaid's ELK layout adapter,
    // which only Mermaid's own lazy chunks import, with a stub that throws.
    alias: [
      { find: /^elkjs\/lib\/elk\.bundled\.js$/, replacement: mermaidLayoutStub },
      { find: /^\.\/elk-[A-Z0-9]+\.mjs$/, replacement: mermaidLayoutStub,
        customResolver: (_source: string, importer: string | undefined) =>
          importer && /[\\/]node_modules[\\/]mermaid[\\/]dist[\\/]/.test(importer) ? mermaidLayoutStub : null },
    ],
  },
  plugins: [{
    name: "myflames-theme-ids",
    generateBundle() {
      validateThemeIds(THEME_IDS);
      // External theme boot script and regex find worker keep the workspace
      // page free of inline scripts and blob: workers under script-src 'self'.
      const themeBoot = `try{var t=localStorage.getItem("myflames.theme");if(${JSON.stringify(THEME_IDS)}.includes(t)&&t!=="system")document.documentElement.dataset.theme=t;}catch(e){}\n`;
      this.emitFile({ type: "asset", fileName: "assets/theme-boot.js", source: themeBoot });
      this.emitFile({ type: "asset", fileName: "assets/find-worker.js", source: FIND_WORKER_SOURCE + "\n" });
    },
    transformIndexHtml(html) {
      validateThemeIds(THEME_IDS);
      return {
        html,
        tags: [
          { tag: "script", attrs: { src: "/assets/theme-boot.js" }, injectTo: "head" },
          { tag: "meta", attrs: { name: "myflames-sources-sha256", content: sourcesSha() }, injectTo: "head" },
        ],
      };
    },
  }],
  build: {
    outDir: "../../myflames/ui_assets",
    emptyOutDir: true,
    target: "es2020",
    rollupOptions: {
      output: {
        // These pure display helpers are shared by the shell and lazy views.
        // Keep their growth outside the shell's tightly bounded entry chunk.
        manualChunks: (id) => /\/src\/(serverIdentity|planDisplay)\.ts$/.test(id) ? "planDisplay" : undefined,
        // Keep the logo address valid for tabs left open during a rebuild.
        assetFileNames: (asset) =>
          asset.name === "myflames-app-logo.png"
            ? "assets/myflames-logo[extname]"
            : "assets/[name]-[hash][extname]",
      },
    },
  },
});
