// OpenClaw's /stop aborts the live run and clears its own lanes, but knows nothing of the items the
// service holds, so a held or retried message would still be answered later. Expire them all.
const STOP = /^\/?stop[\s.!]*$/i;
const LIVE = ["queued", "waiting", "running"];

/** A native slash command runs in its own session (discord:slash:<user>); its chat is in conversationId. */
export const inChat = (itemKey, sessionKey, ctx) => {
  if (itemKey === sessionKey) return true;
  const [, , channel, , id] = itemKey.split(":");
  const target = ctx.conversationId?.split(":").at(-1);
  return Boolean(target) && channel === ctx.channelId && id === target;
};

export const onStop = (call, log, now = () => new Date()) => async (event, ctx = {}) => {
  if (!STOP.test((event.content ?? "").trim())) return;
  const sessionKey = event.sessionKey ?? ctx.sessionKey;
  try {
    const expires_at = now().toISOString();
    const items = (await Promise.all(LIVE.map((s) => call("GET", `/items?status=${s}`)))).flat();
    const mine = items.filter((i) => inChat(i.session_key, sessionKey, ctx));
    // Running ones too: clearing the lane fails a replay that hadn't started, which puts it back in line
    await Promise.all(mine.map((i) => call("PATCH", `/items/${i.id}`, { expires_at })));
    log.info(`[leo-queue] stop cleared items=${mine.map((i) => i.id).join(",") || "none"} chat=${ctx.conversationId ?? sessionKey}`);
  } catch (err) {
    log.warn(`[leo-queue] stop failed to clear the queue: ${err}`);
  }
};
