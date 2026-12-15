import fs from "node:fs";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);
const repoRoot = path.resolve(__dirname, "..");
const outHtmlPath = path.join(repoRoot, "mcp_app_shell.html");

// Optional: point MCP_APP_SDK_DIR at a directory with node_modules/@modelcontextprotocol/ext-apps + esbuild
const sdkDir = process.env.MCP_APP_SDK_DIR || __dirname;
const requireFromSdk = createRequire(path.join(sdkDir, "package.json"));
const esbuild = requireFromSdk("esbuild");

const trimUnusedZodLocales = {
  name: "trim-unused-zod-locales",
  setup(build) {
    build.onResolve({ filter: /^\.\.\/locales\/index\.js$/ }, (args) => {
      if (args.importer.includes(`${path.sep}zod${path.sep}v4`) || args.importer.includes("/zod/v4")) {
        return { path: "zod-locales-en", namespace: "virtual" };
      }
      return undefined;
    });
    build.onLoad({ filter: /^zod-locales-en$/, namespace: "virtual" }, () => ({
      contents: 'export { default as en } from "./node_modules/zod/v4/locales/en.js";',
      loader: "js",
      resolveDir: sdkDir,
    }));
  },
};

const result = await esbuild.build({
  entryPoints: [path.join(__dirname, "shell.ts")],
  absWorkingDir: repoRoot,
  nodePaths: [path.join(sdkDir, "node_modules")],
  bundle: true,
  format: "iife",
  minify: true,
  write: false,
  target: ["es2020"],
  platform: "browser",
  plugins: [trimUnusedZodLocales],
});

const bundledJs = result.outputFiles[0]?.text;
if (!bundledJs) throw new Error("esbuild produced empty output");

const safeJs = bundledJs.replace(/<\/script/gi, "<\\/script");

const html = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Paper Booth</title>
  <style>
    *, *::before, *::after { box-sizing: border-box; }
    html, body {
      margin: 0; padding: 0; width: 100%; height: 100%;
      overflow: hidden; background: #000000; color: #F8FAFC;
      font-family: "Avenir Next", system-ui, -apple-system, sans-serif;
    }
    #booth-frame {
      position: fixed; inset: 0; width: 100%; height: 100%;
      border: 0; display: block; background: #000000;
    }
    #offline-overlay {
      position: fixed; inset: 0; display: grid; place-items: center;
      background: #000000; z-index: 10; padding: 24px;
    }
    #offline-overlay[hidden] { display: none; }
    .card {
      max-width: 420px; width: 100%; padding: 20px 22px;
      background: #0D0F14; border: 1px solid #232836; border-radius: 14px;
      box-shadow: 0 20px 40px rgba(0,0,0,0.65);
    }
    .card h2 { margin: 0 0 8px; font-size: 18px; color: #F8FAFC; }
    .card p { margin: 0 0 14px; font-size: 13.5px; line-height: 1.45; color: #94A3B8; }
    #retry-btn {
      background: #34D399; color: #000000; border: 0; border-radius: 8px;
      padding: 8px 16px; font-weight: 700; font-size: 13px; cursor: pointer;
    }
  </style>
</head>
<body>
  <iframe
    id="booth-frame"
    src="http://127.0.0.1:8765/"
    allow="camera; microphone; autoplay; clipboard-write"
    title="Paper Booth"
  ></iframe>
  <div id="offline-overlay" hidden>
    <div class="card">
      <h2>Paper Booth</h2>
      <p id="offline-status">Connecting to local Paper Booth server…</p>
      <button id="retry-btn" type="button">Retry connection</button>
    </div>
  </div>
  <script>${safeJs}</script>
</body>
</html>
`;

fs.writeFileSync(outHtmlPath, html, "utf-8");
console.log(`Built ${outHtmlPath} (${(Buffer.byteLength(html) / 1024).toFixed(1)} KB)`);
