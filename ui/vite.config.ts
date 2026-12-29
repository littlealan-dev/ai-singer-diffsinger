
function blockSoundfontsDirectoryPlugin() {
  return {
    name: "block-soundfonts-directory",
    configureServer(server: any) {
      server.middlewares.use((req: any, res: any, next: any) => {
        const rawUrl = req.url?.split("?")[0] || "";
        if (rawUrl === "/soundfonts" || rawUrl === "/soundfonts/" || rawUrl === "/soundfonts/index.html") {
          res.statusCode = 403;
          res.setHeader("Content-Type", "text/plain");
          res.end("403 Forbidden: Soundfonts directory access is not allowed.");
          return;
        }
        next();
      });
    },
  };
}
import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { execSync } from "node:child_process";
import { readdirSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

// PDF.js asks for these by name, when a PDF uses a font it doesn't hold: /pdfjs/cmaps/…, /pdfjs/standard_fonts/…
function pdfjsFontsPlugin() {
  const files = new Map<string, URL>();
  for (const folder of ["cmaps", "standard_fonts"]) {
    const from = new URL(`./node_modules/pdfjs-dist/${folder}/`, import.meta.url);
    for (const name of readdirSync(from)) files.set(`pdfjs/${folder}/${name}`, new URL(name, from));
  }
  return {
    name: "pdfjs-fonts",
    configureServer(server: any) {
      server.middlewares.use((req: any, res: any, next: any) => {
        const file = files.get((req.url?.split("?")[0] || "").slice(1));
        if (!file) return next();
        res.setHeader("Content-Type", "application/octet-stream");
        res.end(readFileSync(file));
      });
    },
    generateBundle(this: any) {
      for (const [fileName, file] of files) this.emitFile({ type: "asset", fileName, source: readFileSync(file) });
    },
  };
}

const rootDir = fileURLToPath(new URL("..", import.meta.url));
const packageJson = JSON.parse(readFileSync(new URL("./package.json", import.meta.url), "utf8"));

function resolveBuildNumber(): string {
  try {
    return execSync("git rev-parse --short=8 HEAD", { cwd: rootDir, encoding: "utf8" }).trim();
  } catch {
    return "local";
  }
}

process.env.VITE_APP_VERSION ||= String(packageJson.version || "dev");
process.env.VITE_APP_BUILD_NUMBER ||= resolveBuildNumber();

export default defineConfig({
  plugins: [react(), pdfjsFontsPlugin(), blockSoundfontsDirectoryPlugin()],
  server: {
    port: 5173,
    proxy: {
      "/__/auth/handler": {
        target: "http://127.0.0.1:9099",
        changeOrigin: true,
        rewrite: (path) => path.replace(/^\/__\/auth\/handler/, "/emulator/auth/handler"),
      },
      "/emulator/auth/handler": {
        target: "http://127.0.0.1:9099",
        changeOrigin: true,
      },
      "/emulator/auth/iframe": {
        target: "http://127.0.0.1:9099",
        changeOrigin: true,
      },
      "/identitytoolkit.googleapis.com": {
        target: "http://127.0.0.1:9099",
        changeOrigin: true,
      },
      "/securetoken.googleapis.com": {
        target: "http://127.0.0.1:9099",
        changeOrigin: true,
      },
      "/sessions": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/songs": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/sing-all": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/public": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      // A share link's page comes from the API, which adds its link preview tags to the app's
      // page (docs/specs/share-link-preview-spec.md). A regex, so /sessions and /songs don't match.
      "^/s/": {
        target: "http://127.0.0.1:8000",
        changeOrigin: false,
      },
      "/credits": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/maintenance/status": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/api/voicebanks": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/feedback": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/marketing/opt-in": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/auth": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/billing": {
        target: "http://127.0.0.1:8001",
        changeOrigin: true,
      },
      "/waitlist/subscribe": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/healthz": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
      "/readyz": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
      },
    },
  },
});
