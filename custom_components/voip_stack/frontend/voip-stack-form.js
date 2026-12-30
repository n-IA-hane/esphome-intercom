// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** Load Home Assistant's native form through its public card helpers. */
let loading = null;

export async function ensureNativeForm() {
  if (customElements.get("ha-form") || !globalThis.loadCardHelpers) return;
  if (!loading) {
    loading = (async () => {
      const helpers = await globalThis.loadCardHelpers();
      const card = helpers.createCardElement({ type: "entities", entities: [] });
      await card.constructor.getConfigElement();
    })().finally(() => { loading = null; });
  }
  await loading;
}

let picker = null;

/** Load Home Assistant's searchable list. A select field that accepts typed values brings it. */
export function ensureNativePicker(hass) {
  if (customElements.get("ha-generic-picker")) return Promise.resolve();
  picker ??= (async () => {
    await ensureNativeForm();
    const field = document.createElement("ha-selector");
    Object.assign(field, { hass, hidden: true,
      selector: { select: { options: ["-"], custom_value: true, mode: "dropdown" } } });
    document.body.append(field);
    try {
      await customElements.whenDefined("ha-generic-picker");
    } finally {
      field.remove();
    }
  })().finally(() => { picker = null; });
  return picker;
}
