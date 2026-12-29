import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import test from "node:test";
import { launchBots } from "../launcher.js";

function harness(env = {}) {
  const children = [];
  const calls = [];
  const exits = [];
  const signalSource = new EventEmitter();
  const options = {
    env: { TWITCH_TELEGRAM_BOT_TOKEN: "twitch-test-token", MODEL_CHECKER_BOT_TOKEN: "checker-test-token", ...env },
    signalSource,
    terminate: (code) => exits.push(code),
    spawnProcess: (command, args, settings) => {
      calls.push({ command, args, settings });
      const child = new EventEmitter();
      child.signals = [];
      child.kill = (signal) => { child.signals.push(signal); return true; };
      children.push(child);
      return child;
    },
  };
  return { options, children, calls, exits, signalSource };
}

function close(h, controller) {
  controller.stop();
  for (const child of h.children) child.emit("exit", 0, null);
}

test("starts Twitch and checker as separate processes", () => {
  const h = harness({ PYTHON_BIN: "custom-python" });
  const controller = launchBots(h.options);
  assert.equal(h.calls.length, 2);
  assert.equal(h.calls[0].command, process.execPath);
  assert.deepEqual(h.calls[0].args, ["index.js"]);
  assert.equal(h.calls[1].command, "custom-python");
  assert.deepEqual(h.calls[1].args, ["-u", "provider_bot.py"]);
  assert.equal(h.calls[1].settings.env, h.options.env);
  close(h, controller);
  assert.deepEqual(h.exits, [0]);
});

test("missing checker token prevents startup", () => {
  const h = harness({ MODEL_CHECKER_BOT_TOKEN: "" });
  launchBots(h.options);
  assert.equal(h.calls.length, 0);
  assert.deepEqual(h.exits, [1]);
});

test("same bot tokens are rejected after trimming", () => {
  const h = harness({ MODEL_CHECKER_BOT_TOKEN: " twitch-test-token " });
  launchBots(h.options);
  assert.equal(h.calls.length, 0);
  assert.deepEqual(h.exits, [1]);
});

test("legacy Telegram token remains supported for Twitch", () => {
  const h = harness({ TWITCH_TELEGRAM_BOT_TOKEN: "", TELEGRAM_BOT_TOKEN: "legacy-test-token" });
  const controller = launchBots(h.options);
  assert.equal(h.calls.length, 2);
  close(h, controller);
});

test("an unexpected clean child exit is still a service failure", () => {
  const h = harness();
  launchBots(h.options);
  h.children[1].emit("exit", 0, null);
  assert.deepEqual(h.children[0].signals, ["SIGTERM"]);
  h.children[0].emit("exit", 0, null);
  assert.deepEqual(h.exits, [1]);
});

test("spawn error shuts down the other child", () => {
  const h = harness();
  launchBots(h.options);
  h.children[1].emit("error", Object.assign(new Error("not found"), { code: "ENOENT" }));
  assert.deepEqual(h.children[0].signals, ["SIGTERM"]);
  h.children[0].emit("exit", null, "SIGTERM");
  assert.deepEqual(h.exits, [1]);
});

test("synchronous spawn failures exit nonzero", () => {
  const h = harness();
  h.options.spawnProcess = () => { throw new Error("spawn failed"); };
  launchBots(h.options);
  assert.deepEqual(h.exits, [1]);
  assert.equal(h.signalSource.listenerCount("SIGTERM"), 0);
});

test("SIGTERM reaches both children and cleans up signal listeners", () => {
  const h = harness();
  launchBots(h.options);
  h.signalSource.emit("SIGTERM");
  assert.deepEqual(h.children.map((child) => child.signals), [["SIGTERM"], ["SIGTERM"]]);
  assert.deepEqual(h.exits, []);
  for (const child of h.children) child.emit("exit", 0, null);
  assert.deepEqual(h.exits, [0]);
  assert.equal(h.signalSource.listenerCount("SIGTERM"), 0);
  assert.equal(h.signalSource.listenerCount("SIGINT"), 0);
});

test("unresponsive children are killed after the shutdown deadline", (context) => {
  context.mock.timers.enable({ apis: ["setTimeout"] });
  const h = harness();
  h.options.shutdownTimeoutMs = 10;
  const controller = launchBots(h.options);
  controller.stop("SIGTERM", 1);
  context.mock.timers.tick(10);
  assert.deepEqual(h.children.map((child) => child.signals), [["SIGTERM", "SIGKILL"], ["SIGTERM", "SIGKILL"]]);
  assert.deepEqual(h.exits, [1]);
});
