// A /model pin outlives its model: once Ollama drops it, every message in that chat fails with a
// 404, and a pin turns the gateway's own fallbacks off.
// `models` is the gateway's list, kept in step with Ollama. Without one, leave the pin alone.
export const pinGone = (ctx, models) =>
  ctx.modelProviderId === "ollama" && Boolean(ctx.modelId) && models?.length > 0 &&
  !models.some(({ id }) => id === ctx.modelId || id === `${ctx.modelId}:latest`);
