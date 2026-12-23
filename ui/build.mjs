// Builds the bundle into the Python package, so an installed core can serve it
// without Node. The Obsidian plugin bundles the same entry point.
import { build } from "esbuild";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";

const here = dirname(fileURLToPath(import.meta.url));
const out = join(here, "..", "src", "resource_librarian", "ui");
mkdirSync(out, { recursive: true });
await build({
  entryPoints: [join(here, "src", "main.ts")],
  bundle: true, format: "iife", globalName: "Librarian",
  target: "es2020", outfile: join(out, "app.js"),
  minify: false, legalComments: "none",
});
for (const [source, target] of [
  [join(here, "src", "style.css"), join(out, "app.css")],
  [join(here, "src", "index.html"), join(out, "index.html")],
]) {
  const text = readFileSync(source, "utf8").replace(/\r\n?/g, "\n");
  writeFileSync(target, text, "utf8");
}
console.log("built", out);
