import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, rmSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

import { build } from "esbuild";

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = join(__dirname, "..");
const coreSrc = join(root, "packages", "core", "src");

function coreFile(relative) {
  const candidate = join(coreSrc, ...relative.split("/"));
  if (existsSync(`${candidate}.ts`)) return `${candidate}.ts`;
  if (existsSync(join(candidate, "index.ts"))) return join(candidate, "index.ts");
  return `${candidate}.ts`;
}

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
    build.onResolve({ filter: /^@vegamo\/deepcode-core$/ }, () => ({
      path: join(root, "packages", "hku-client", "src", "core-adapter", "index.ts"),
    }));
  },
};

const outdir = join(root, "tmp", "test-dist");
rmSync(outdir, { recursive: true, force: true });
mkdirSync(outdir, { recursive: true });

let status = 1;
try {
  await build({
    entryPoints: [
      join(root, "tests", "tui-fixes.test.ts"),
      join(root, "tests", "cold-start-child.ts"),
    ],
    outdir,
    bundle: true,
    platform: "node",
    format: "esm",
    target: "node22",
    packages: "bundle",
    external: ["sharp", "bufferutil", "utf-8-validate"],
    jsx: "automatic",
    jsxImportSource: "react",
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
    keepNames: true,
  });

  const result = spawnSync(
    process.execPath,
    ["--test", join(outdir, "tui-fixes.test.js")],
    {
      stdio: "inherit",
      env: {
        ...process.env,
        TUI_COLD_CHILD_MODULE: join(outdir, "cold-start-child.js"),
      },
    },
  );
  status = result.status ?? 1;
} finally {
  rmSync(outdir, { recursive: true, force: true });
}

process.exit(status);
