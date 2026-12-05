import { spawnSync } from "node:child_process";
import type { ExtensionAPI, ExtensionContext } from "@mariozechner/pi-coding-agent";

export default function catHerdr(pi: ExtensionAPI) {
  function observe(event: { type: string; reason?: string }, ctx: ExtensionContext) {
    if (!ctx.hasUI) return;
    spawnSync("cat-herdr", ["hook-event", "pi"], {
      env: { ...process.env, CAT_HERDR_HOOK_PID: String(process.pid) },
      input: JSON.stringify({ type: event.type, reason: event.type === "session_start" ? event.reason : undefined,
                               session_id: ctx.sessionManager.getSessionId() }),
      stdio: ["pipe", "ignore", "ignore"],
      timeout: 2500,
    });
  }
  pi.on("session_start", observe);
  pi.on("agent_start", observe);
  pi.on("agent_end", observe);
  pi.on("session_shutdown", observe);
}
