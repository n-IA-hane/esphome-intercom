// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** Read-only identifiers from saved 2026.11 cards and device metadata. */
export const LEGACY_ACCOUNT_CARD_MODE = "ha_softphone";
export const LEGACY_ACCOUNT_DEVICE_MODEL = "home assistant softphone";

/** Preserve saved targets and options while emitting the current card mode. */
export function migrateSavedAccountCard(config) {
  const result = { ...config };
  if ((result.mode || result.card_mode) === LEGACY_ACCOUNT_CARD_MODE) {
    result.mode = "sip_account";
  }
  if (result.card_mode === LEGACY_ACCOUNT_CARD_MODE) delete result.card_mode;
  return result;
}
