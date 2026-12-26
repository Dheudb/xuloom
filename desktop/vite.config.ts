import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import path from "node:path";
const core = process.env.VITE_XULOOM_EDITION === "core";
const excluded = ["AnyDiveControl", "VoiceControl", "ScalingWorkbench", "MediaSettings", "RemoteSettings", "MaintenanceSettings", "ComputerUseSettings", "TaskReadiness", "PipelineTree", "SchedulePanel", "GoalEditor", "GoalStrip"];
export default defineConfig({
  resolve: { alias: core ? excluded.map(name => ({ find: new RegExp("^\\./" + name + "$"), replacement: path.resolve(import.meta.dirname, "src/core-unavailable.tsx") })) : [] },
  build: {
    outDir: core ? "dist-core" : "dist",
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            { name: "vendor-katex", test: /node_modules[\\/]katex/ },
            { name: "vendor-markdown", test: /node_modules[\\/](react-markdown|remark-|unified|micromark|mdast-|hast-|unist-|vfile)/ },
            { name: "vendor-icons", test: /node_modules[\\/]lucide-react/ },
            { name: "vendor-react", test: /node_modules[\\/](react|react-dom|scheduler)[\\/]/ },
            { name: "ui-dialogs", test: /src[\\/](Dialogs|McpDialog|ScalingWorkbench|FilePreview|DocumentPreview|ExtensionSettings|CostSettings|MediaSettings|RemoteSettings|MaintenanceSettings|ComputerUseSettings)\.tsx$/ },
          ],
        },
      },
    },
  },
  plugins: [
    react(),
    { name: "edition-module-manifest", generateBundle(_options, bundle) {
      if (!core) return;
      const modules = [...new Set(Object.values(bundle).flatMap(item => item.type === "chunk" ? Object.keys(item.modules) : []))]
        .filter(name => name.includes("/src/")).map(name => name.slice(name.indexOf("/src/") + 1)).sort();
      this.emitFile({ type: "asset", fileName: "edition-build.json", source: JSON.stringify({ edition: "core", modules }, null, 2) });
    } },
    {
      name: "development-refresh-csp",
      apply: "serve",
      transformIndexHtml(html) {
        return html.replace(
          "script-src 'self'",
          "script-src 'self' 'unsafe-inline'",
        );
      },
    },
  ],
  base: "./",
  server: { host: "127.0.0.1", strictPort: true, port: 5178 },
});
