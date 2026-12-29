import { spawn } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const projectDir = dirname(fileURLToPath(import.meta.url));

// A failed child takes the whole service down so Render can restart both bots.
export function launchBots({
  env = process.env,
  spawnProcess = spawn,
  signalSource = process,
  terminate = (code) => process.exit(code),
  shutdownTimeoutMs = 10000,
} = {}) {
  const twitchToken = (env.TWITCH_TELEGRAM_BOT_TOKEN || env.TELEGRAM_BOT_TOKEN || "").trim();
  const checkerToken = (env.MODEL_CHECKER_BOT_TOKEN || "").trim();
  if (!twitchToken || !checkerToken) {
    console.error("Set TWITCH_TELEGRAM_BOT_TOKEN and MODEL_CHECKER_BOT_TOKEN (two different Telegram bots).");
    terminate(1);
    return;
  }
  if (twitchToken === checkerToken) {
    console.error("TWITCH_TELEGRAM_BOT_TOKEN and MODEL_CHECKER_BOT_TOKEN must be different to avoid polling conflicts.");
    terminate(1);
    return;
  }

  const children = new Set();
  let stopping = false;
  let finished = false;
  let exitCode = 0;
  let shutdownTimer;
  const onSigint = () => stop("SIGINT", 0);
  const onSigterm = () => stop("SIGTERM", 0);

  function finish() {
    if (finished) return;
    finished = true;
    clearTimeout(shutdownTimer);
    signalSource.removeListener("SIGINT", onSigint);
    signalSource.removeListener("SIGTERM", onSigterm);
    terminate(exitCode);
  }

  function stop(signal = "SIGTERM", code = 0) {
    if (stopping) return;
    stopping = true;
    exitCode = code;
    if (children.size === 0) return finish();
    // Set the timer first: test doubles or already-exited children can exit immediately.
    shutdownTimer = setTimeout(() => {
      for (const child of children) child.kill("SIGKILL");
      finish();
    }, shutdownTimeoutMs);
    shutdownTimer.unref();
    for (const child of children) child.kill(signal);
  }

  signalSource.once("SIGINT", onSigint);
  signalSource.once("SIGTERM", onSigterm);
  const python = env.PYTHON_BIN || (process.platform === "win32" ? "python" : "python3");
  const commands = [
    ["Twitch bot", process.execPath, ["index.js"]],
    ["Provider checker", python, ["-u", "provider_bot.py"]],
  ];
  for (const [name, command, args] of commands) {
    if (stopping) break;
    try {
      const child = spawnProcess(command, args, { cwd: projectDir, env, stdio: "inherit", windowsHide: true });
      children.add(child);
      child.once("error", (error) => {
        console.error(`[launcher] ${name} failed to start: ${error.code || error.name}`);
        children.delete(child);
        stop("SIGTERM", 1);
        if (stopping && children.size === 0) finish();
      });
      child.once("exit", (code, signal) => {
        children.delete(child);
        if (!stopping) {
          console.error(`[launcher] ${name} exited unexpectedly (${signal || code}).`);
          stop("SIGTERM", 1);
        }
        if (stopping && children.size === 0) finish();
      });
    } catch (error) {
      console.error(`[launcher] ${name} failed to start: ${error.code || error.name}`);
      stop("SIGTERM", 1);
    }
  }
  return { stop };
}

if (process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url) {
  launchBots();
}
