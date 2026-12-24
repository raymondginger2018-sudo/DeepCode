"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");

const { AcpClient } = require("../acpClient");

const repoRoot = path.resolve(__dirname, "..", "..", "..");

function pythonPath() {
  if (process.env.DEEPCODE_PYTHON) {
    return process.env.DEEPCODE_PYTHON;
  }
  const windows = process.platform === "win32";
  const candidate = path.join(
    repoRoot,
    ".venv",
    windows ? "Scripts" : "bin",
    windows ? "python.exe" : "python"
  );
  if (fs.existsSync(candidate)) {
    return candidate;
  }
  return windows ? "python" : "python3";
}

test("ACP echo handshake streams an answer and ends the turn", { timeout: 60_000 }, async (t) => {
  const client = new AcpClient(
    [pythonPath(), "-m", "app_server.acp_agent", "--echo"],
    { cwd: repoRoot }
  );
  t.after(() => client.dispose());

  const initialized = await client.start();
  assert.equal(initialized.agentInfo.name, "deepcode");
  assert.equal(initialized.protocolVersion, 1);

  const sessionId = await client.newSession(repoRoot);
  assert.match(sessionId, /^deepcode_/);

  const chunks = [];
  client.on("update", (params) => {
    const update = params.update || {};
    if (update.sessionUpdate === "agent_message_chunk") {
      chunks.push(update.content.text);
    }
  });

  const response = await client.prompt("hello");
  assert.equal(response.stopReason, "end_turn");
  assert.match(chunks.join(""), /echo received 5 characters/);
});

test("session modes, options and listing use the standard ACP methods", { timeout: 60_000 }, async (t) => {
  const client = new AcpClient(
    [pythonPath(), "-m", "app_server.acp_agent", "--echo"],
    { cwd: repoRoot }
  );
  t.after(() => client.dispose());

  await client.start();
  const sessionId = await client.newSession(repoRoot);
  const modes = client.sessionResult.modes;
  assert.deepEqual(
    modes.availableModes.map((mode) => mode.id),
    ["default", "accept_edits", "plan"]
  );

  await client.setSessionMode("plan");
  assert.equal((await client.sessionStatus()).status, "open");

  const options = await client.sessionOptions(repoRoot, sessionId);
  assert.equal(options.modes.currentModeId, "plan");
  assert.equal(options.configOptions[0].id, "model");

  const listed = await client.listSessions();
  assert.deepEqual(listed.sessions, []);

  const response = await client.prompt([
    { type: "text", text: "two words" },
    { type: "image", mimeType: "image/png", data: "aGk=" },
  ]);
  assert.equal(response.stopReason, "end_turn");
});

test("permission requests are answered with the editor's chosen option", async () => {
  const client = new AcpClient(["unused"], {
    requestPermission: async () => "allow_once",
  });
  const written = [];
  client.process = {
    stdin: {
      writable: true,
      write: (line) => written.push(line),
    },
  };

  await client._onRequest({
    id: 7,
    method: "session/request_permission",
    params: {
      sessionId: "deepcode_test",
      toolCall: { title: "bash", toolCallId: "approval_1" },
      options: [
        { optionId: "allow_once", name: "Allow once", kind: "allow_once" },
        { optionId: "reject", name: "Reject", kind: "reject_once" },
      ],
    },
  });

  assert.equal(written.length, 1);
  const reply = JSON.parse(written[0]);
  assert.equal(reply.id, 7);
  assert.deepEqual(reply.result, {
    outcome: { outcome: "selected", optionId: "allow_once" },
  });
});
