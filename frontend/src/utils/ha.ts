/**
 * Shared Home Assistant card helpers (error normalization & entity matching).
 */

/**
 * Extract a human-readable error message from standard Errors or Home Assistant
 * WebSocket plain-object error payloads ({ code, message }).
 */
export function extractErrorMessage(err: unknown, fallback: string): string {
  if (err instanceof Error && err.message) {
    return err.message;
  }
  if (err && typeof err === 'object') {
    const msg = (err as { message?: unknown }).message;
    if (typeof msg === 'string' && msg.trim()) {
      return msg;
    }
  }
  return fallback;
}

/**
 * Return true if the given entity is an HVAC Butler status/summary sensor.
 */
export function isButlerSensorEntity(
  entityId: string,
  attrs?: Record<string, unknown>
): boolean {
  if (!entityId.startsWith('sensor.') || !attrs) {
    return false;
  }
  return (
    attrs.butler_schedules !== undefined ||
    attrs.space_summaries !== undefined ||
    attrs.space_explanations !== undefined
  );
}
