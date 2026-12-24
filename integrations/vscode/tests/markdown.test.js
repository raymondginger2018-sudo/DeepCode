"use strict";

const assert = require("node:assert/strict");
const { test } = require("node:test");

const { escapeHtml, renderInline, renderMarkdown } = require("../webview/markdown");

test("raw HTML in an answer is rendered as text, never as markup", () => {
  const html = renderMarkdown('<img src=x onerror="alert(1)"> <script>alert(1)</script>');

  assert.doesNotMatch(html, /<img|<script/);
  assert.match(html, /&lt;img src=x onerror=&quot;alert\(1\)&quot;&gt;/);
  assert.match(html, /&lt;script&gt;/);
});

test("inline formatting covers code, emphasis, links and strikethrough", () => {
  const html = renderInline(
    "**bold** *italic* ~~gone~~ [docs](https://example.com) and `<b>`"
  );

  assert.match(html, /<strong>bold<\/strong>/);
  assert.match(html, /<em>italic<\/em>/);
  assert.match(html, /<del>gone<\/del>/);
  assert.match(html, /<a href="https:\/\/example.com">docs<\/a>/);
  assert.match(html, /<code>&lt;b&gt;<\/code>/);
});

test("code spans are protected from emphasis and escaping rules", () => {
  assert.equal(renderInline("`a * b * c`"), "<code>a * b * c</code>");
});

test("unsafe link schemes stay plain text", () => {
  const html = renderInline("[click](javascript:alert(1))");

  assert.doesNotMatch(html, /href=/);
  assert.match(html, /\[click\]/);
});

test("fenced code keeps its language and escapes the body", () => {
  const html = renderMarkdown("```python\nprint('<hi>')\n```");

  assert.match(html, /<pre><code class="language-python">/);
  assert.match(html, /print\(&#39;&lt;hi&gt;&#39;\)/);
});

test("headings, lists, quotes and rules become blocks", () => {
  const html = renderMarkdown(
    "# Title\n\n- one\n- two\n\n1. first\n2. second\n\n> quoted\n\n---\n"
  );

  assert.match(html, /<h1>Title<\/h1>/);
  assert.match(html, /<ul><li>one<\/li><li>two<\/li><\/ul>/);
  assert.match(html, /<ol><li>first<\/li><li>second<\/li><\/ol>/);
  assert.match(html, /<blockquote><p>quoted<\/p><\/blockquote>/);
  assert.match(html, /<hr>/);
});

test("paragraphs keep line breaks and inline formatting", () => {
  const html = renderMarkdown("line **one**\nline two\n\nnext");

  assert.match(html, /<p>line <strong>one<\/strong><br>line two<\/p>/);
  assert.match(html, /<p>next<\/p>/);
});

test("task list items render checkboxes", () => {
  const html = renderMarkdown("- [x] done\n- [ ] todo");

  assert.match(html, /☑<\/span> done/);
  assert.match(html, /☐<\/span> todo/);
});

test("unterminated fences do not swallow the rest of the answer", () => {
  const html = renderMarkdown("before\n\n```js\nconst a = 1;");

  assert.match(html, /before/);
  assert.match(html, /const a = 1;/);
});

test("escapeHtml handles the full HTML metacharacter set", () => {
  assert.equal(
    escapeHtml(`&<>"'`),
    "&amp;&lt;&gt;&quot;&#39;"
  );
});
