"use strict";

const assert = require("node:assert/strict");
const path = require("node:path");
const { test } = require("node:test");

const {
  composePrompt,
  formatEditorContext,
  proposedEdit,
  resolveEditPath,
} = require("../editorContext");

test("editor context carries the file, selection and diagnostics", () => {
  const context = formatEditorContext({
    filePath: "src/a.py",
    languageId: "python",
    cursorLine: 11,
    selection: { text: "def run():\n    pass", startLine: 10, endLine: 11 },
    diagnostics: [
      { severity: "error", line: 3, message: "name 'x' is not defined" },
      { severity: "warning", line: 7, message: "unused\nimport" },
    ],
  });

  assert.ok(context.startsWith("<editor-context>"));
  assert.ok(context.endsWith("</editor-context>"));
  assert.match(context, /Active file: src\/a\.py \(python\)/);
  assert.match(context, /Cursor: line 11/);
  assert.match(context, /Selection \(lines 10-11\):/);
  assert.match(context, /def run\(\):/);
  assert.match(context, /- error \(line 3\): name 'x' is not defined/);
  assert.match(context, /- warning \(line 7\): unused import/);
});

test("a missing active file produces no context", () => {
  assert.equal(formatEditorContext({}), null);
  assert.equal(formatEditorContext({ filePath: "   " }), null);
});

test("selection is truncated and the context stays bounded", () => {
  const context = formatEditorContext(
    {
      filePath: "big.txt",
      selection: { text: "x".repeat(20_000), startLine: 1, endLine: 1 },
    },
    { maxSelectionChars: 100, maxContextChars: 400 }
  );

  assert.ok(context.length <= 400);
  assert.match(context, /\[truncated\]/);
});

test("a selection containing a fence cannot close its own block", () => {
  const context = formatEditorContext({
    filePath: "doc.md",
    languageId: "markdown",
    selection: { text: "```\ninner\n```", startLine: 2, endLine: 4 },
  });

  assert.match(context, /````markdown/);
});

test("diagnostics are capped", () => {
  const diagnostics = Array.from({ length: 25 }, (_unused, index) => ({
    severity: "error",
    line: index + 1,
    message: `problem ${index}`,
  }));
  const context = formatEditorContext(
    { filePath: "a.js", diagnostics },
    { maxDiagnostics: 3 }
  );

  assert.match(context, /problem 0/);
  assert.match(context, /problem 2/);
  assert.doesNotMatch(context, /problem 3/);
});

test("composePrompt puts context before the request", () => {
  assert.equal(composePrompt("  fix this  ", null), "fix this");
  assert.equal(
    composePrompt("fix this", "<editor-context>\n…\n</editor-context>"),
    "<editor-context>\n…\n</editor-context>\n\nfix this"
  );
});

test("a write previews the whole new content", () => {
  const edit = proposedEdit(
    "write",
    { file_path: "src/new.py", content: "print('hi')\n" },
    ""
  );

  assert.deepEqual(edit, {
    path: "src/new.py",
    before: "",
    after: "print('hi')\n",
  });
});

test("an edit previews first-only and replace-all variants", () => {
  const current = "x = 1\nx = 2\n";
  const first = proposedEdit(
    "edit",
    { file_path: "a.py", old_string: "x = ", new_string: "y = " },
    current
  );
  const all = proposedEdit(
    "edit",
    {
      file_path: "a.py",
      old_string: "x = ",
      new_string: "y = ",
      replace_all: true,
    },
    current
  );

  assert.equal(first.after, "y = 1\nx = 2\n");
  assert.equal(all.after, "y = 1\ny = 2\n");
});

test("an edit whose old text is absent gets no preview", () => {
  assert.equal(
    proposedEdit(
      "edit",
      { file_path: "a.py", old_string: "missing", new_string: "new" },
      "present\n"
    ),
    null
  );
});

test("other tools and malformed arguments get no preview", () => {
  assert.equal(proposedEdit("bash", { command: "ls" }, ""), null);
  assert.equal(proposedEdit("write", { file_path: "a" }, ""), null);
  assert.equal(proposedEdit("edit", { file_path: "a" }, ""), null);
  assert.equal(proposedEdit("write", null, ""), null);
});

test("edit paths resolve against the agent cwd", () => {
  const cwd = process.platform === "win32" ? "C:\\work" : "/work";
  assert.equal(
    resolveEditPath("src/a.py", cwd),
    path.resolve(cwd, "src/a.py")
  );
  const absolute = path.resolve(cwd, "src/a.py");
  assert.equal(resolveEditPath(absolute, cwd), absolute);
  assert.equal(resolveEditPath("", cwd), null);
});
