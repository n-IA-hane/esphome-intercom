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
