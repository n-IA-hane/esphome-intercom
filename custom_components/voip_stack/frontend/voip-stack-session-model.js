// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** Pure logical-phone identity rules for the page-level accountMode engine. */

export function normaliseAccountSelector(selector = {}) {
  const deviceId = String(selector?.device_id || "").trim();
  const endpointId = String(selector?.endpoint_id || "").trim();
  return { endpoint_id: endpointId, device_id: deviceId };
}

export function accountScopeKey(selector = {}) {
  const normalised = normaliseAccountSelector(selector);
  return normalised.endpoint_id
    ? `endpoint:${normalised.endpoint_id}`
    : normalised.device_id
      ? `device:${normalised.device_id}`
      : "preferred";
}

export function accountStateMatches(
  state,
  selector = {},
) {
  if (!state) return false;
  const wanted = normaliseAccountSelector(selector);
  const stateEndpoint = String(state.endpoint_id || "").trim();
  const stateDevice = String(
    state.device_id || state.endpoint_device_id || "",
  ).trim();
  if (wanted.endpoint_id) {
    return !!stateEndpoint && stateEndpoint === wanted.endpoint_id;
  }
  if (wanted.device_id) {
    return !!stateDevice && stateDevice === wanted.device_id;
  }
  // The backend resolves an empty selector to the explicitly preferred
  // browser phone before it creates this dedicated subscription. Accept the
  // resolved identity carried by that subscription instead of discarding
  // every preferred-phone update locally.
  return !!stateEndpoint && !!stateDevice;
}
