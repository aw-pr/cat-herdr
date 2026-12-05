import { randomUUID } from "node:crypto";
import { spawnSync } from "node:child_process";

const watched = new Set([
  "session.created", "session.deleted", "session.status", "session.idle",
  "question.asked", "question.replied", "question.rejected",
  "permission.asked", "permission.replied",
]);

export const CatHerdr = async () => {
  const sessions = new Set();
  const observer = randomUUID();
  function send(type, properties) {
    spawnSync("cat-herdr", ["hook-event", "opencode"], {
      env: { ...process.env, CAT_HERDR_OBSERVER: observer },
      input: JSON.stringify({ type, properties }),
      stdio: ["pipe", "ignore", "ignore"],
      timeout: 2500,
    });
  }
  return {
    event: async ({ event }) => {
      if (!watched.has(event.type)) return;
      const p = event.properties;
      const sessionID = p.sessionID ?? p.info?.id;
      if (!sessionID || (p.info?.id && p.sessionID && p.info.id !== p.sessionID)) return;
      if (event.type === "session.deleted") sessions.delete(sessionID);
      else sessions.add(sessionID);
      send(event.type, { sessionID, id: p.id, requestID: p.requestID,
                         status: p.status && { type: p.status.type } });
    },
    "chat.message": async ({ sessionID }) => {
      sessions.add(sessionID);
      send("chat.message", { sessionID });
    },
    dispose: async () => {
      for (const sessionID of sessions) send("adapter.dispose", { sessionID });
      sessions.clear();
    },
  };
};
