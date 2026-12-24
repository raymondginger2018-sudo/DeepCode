import { build } from "esbuild";
import { existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = join(__dirname, "..");

const clientRoot = join(root, "packages", "hku-client");
const coreSrc = join(root, "packages", "core", "src");
const entry = join(clientRoot, "src", "cli.tsx");
const adapter = join(clientRoot, "src", "core-adapter", "index.ts");

/** Resolve a core subpath to its .ts file (direct file or a directory index). */
function coreFile(relative) {
  const candidate = join(coreSrc, ...relative.split("/"));
  if (existsSync(`${candidate}.ts`)) return `${candidate}.ts`;
  if (existsSync(join(candidate, "index.ts"))) return join(candidate, "index.ts");
  return `${candidate}.ts`;
}

/**
 * `@vegamo/deepcode-core` is the UI's seam.  Subpaths stay on the real core
 * (pure helpers: slash commands, plan persistence, diff preview); the bare
 * specifier becomes our HKUDS adapter.
 */
const hkuCoreAlias = {
  name: "hku-core-alias",
  setup(build) {
    build.onResolve({ filter: /^@vegamo\/deepcode-core\/common\/plan-implementation$/ }, () => ({
      path: coreFile("common/plan-implementation"),
    }));
    build.onResolve({ filter: /^@vegamo\/deepcode-core\/common\/slash-commands$/ }, () => ({
      path: coreFile("common/slash-commands"),
    }));
    build.onResolve({ filter: /^@vegamo\/deepcode-core\// }, (args) => ({
      path: coreFile(args.path.slice("@vegamo/deepcode-core/".length)),
    }));
    build.onResolve({ filter: /^@deepcode-core-real\// }, (args) => ({
      path: coreFile(args.path.slice("@deepcode-core-real/".length)),
    }));
    build.onResolve({ filter: /^@vegamo\/deepcode-core$/ }, () => ({ path: adapter }));
  },
};

await build({
  entryPoints: [entry],
  bundle: true,
  outfile: join(clientRoot, "dist", "cli.js"),
  platform: "node",
  format: "esm",
  target: "node22",
  banner: { js: "#!/usr/bin/env node" },
  jsx: "automatic",
  jsxImportSource: "react",
  packages: "bundle",
  // `ws` pulls in optional native accelerators; keep them out of the bundle.
  external: ["sharp", "bufferutil", "utf-8-validate"],
  inject: [join(__dirname, "esbuild-shims.js")],
  alias: {
    "react-devtools-core": join(__dirname, "empty-shim.js"),
  },
  define: {
    "process.env.NODE_ENV": JSON.stringify("production"),
  },
  plugins: [hkuCoreAlias],
  logOverride: {
    "empty-import-meta": "silent",
  },
  metafile: true,
  write: true,
  keepNames: true,
});

console.log(`\n✅  ${join(clientRoot, "dist", "cli.js")}  built successfully\n\n`);
