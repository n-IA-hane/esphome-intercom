// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

// Contacts only owns the link. HA's native phone subentry flow supplies the
// fields, labels, validation, account creation and device assignments.
const version = new URL(import.meta.url).searchParams.get("v") || "dev";
const { ensureNativeForm } = await import(`./voip-stack-form.js?v=${encodeURIComponent(version)}`);
const FLOW = "config/config_entries/subentries/flow";
const PREFIX = "component.voip_stack.config_subentries.phone.";

function accountError(localize, step, code) {
  return localize(PREFIX + "error." + code, step.description_placeholders) || code;
}

function initialValues(schema) {
  const data = {};
  for (const field of schema) {
    const value = field.description?.suggested_value ?? field.default;
    if (value !== undefined) data[field.name] = value;
    else if (field.type === "expandable") data[field.name] = initialValues(field.schema);
  }
  return data;
}

// A direct link can open Contacts before Lovelace registers ha-form. In
// that case show only the native creation step's text selectors. Existing
// settings stay in their HA editor and are never copied into a partial form.
function accountTextFields(localize, step, data, t) {
  const form = document.createElement("fieldset");
  // The pending contact can suggest a person even before HA loads its
  // entity selector. Keep that specific link when posting the creation step.
  form.data = data.person ? {person: data.person} : {};
  const prefix = PREFIX + "step." + step.step_id + ".data.";
  for (const field of step.data_schema) {
    if (!field.selector?.text) continue;
    const label = document.createElement("label");
    label.className = "field";
    label.textContent = localize(prefix + field.name, step.description_placeholders) || field.name;
    const control = document.createElement("input");
    const credential = field.selector.text.type === "password";
    control.type = credential ? "password" : "text";
    control.autocomplete = credential ? "new-password" : "off";
    control.value = form.data[field.name] = data[field.name] ?? "";
    control.oninput = () => { form.data[field.name] = control.value; };
    label.append(control);
    form.append(label);
    if (credential) {
      const show = document.createElement("label");
      show.className = "choice";
      const check = document.createElement("input");
      check.type = "checkbox";
      check.onchange = () => { control.type = check.checked ? "text" : "password"; };
      show.append(check, t("Show password"));
      form.append(show);
    }
    if (step.errors?.[field.name]) {
      const error = document.createElement("span");
      error.className = "error";
      error.textContent = accountError(localize, step, step.errors[field.name]);
      form.append(error);
    }
  }
  if (!("password" in form.data)) throw Error("Missing account credentials field");
  return form;
}

function nativeForm(hass, step, data, localize, selector) {
  const form = document.createElement("ha-form");
  const prefix = PREFIX + "step." + step.step_id + ".";
  const translate = key => localize(key, step.description_placeholders);
  const fieldKey = (field, options, helper) => {
    if (field.type === "expandable") return prefix + "sections." + field.name + (helper ? ".description" : ".name");
    const section = options?.path?.[0];
    return prefix + (section ? "sections." + section + "." : "") + (helper ? "data_description." : "data.") + field.name;
  };
  form.hass = hass;
  form.context = { handler: step.handler, domain: "voip_stack" };
  form.narrow = true;
  form.computeLabel = (field, _, options) => translate(fieldKey(field, options, false)) || field.name;
  form.computeHelper = (field, options) => {
    const help = translate(fieldKey(field, options, true)) || "";
    if (!help || !customElements.get("ha-markdown")) return help;
    const markdown = document.createElement("ha-markdown");
    markdown.content = help;
    return markdown;
  };
  form.computeError = code => accountError(localize, step, code);
  form.localizeValue = (key, values) => selector("component.voip_stack.selector." + key, values);
  form.error = step.errors;
  form.schema = step.data_schema;
  form.data = data;
  form.addEventListener("value-changed", event => { form.data = event.detail.value; });
  return form;
}

/** Present exactly one HA-owned flow and release it on cancellation or navigation. */
export async function editAccount(panel, { entryId, subentryId, flowId, settingsUrl, accountLabel }) {
  const hass = panel.hass;
  const t = text => panel.translate(text);
  const headers = { "HA-Frontend-Base": location.origin };
  const dialog = document.createElement("dialog");
  dialog.className = "dialog account-dialog";
  const title = [t("SIP account"), accountLabel].filter(Boolean).join(" · ");
  dialog.setAttribute("aria-label", title);
  const heading = document.createElement("h2");
  heading.textContent = title;
  const status = document.createElement("p");
  status.setAttribute("role", "status");
  status.textContent = t("Loading...");
  const controls = document.createElement("div");
  controls.className = "buttons";
  const cancel = document.createElement("button");
  cancel.textContent = t("Cancel");
  cancel.type = "button";
  const submit = document.createElement("button");
  submit.type = "button";
  submit.className = "primary";
  submit.textContent = t("Save");
  submit.disabled = true;
  controls.append(cancel, submit);
  dialog.append(heading, status, controls);
  panel.shadowRoot.append(dialog);
  let current = flowId;
  let form, finished = false, saving = false;
  const live = () => panel.isConnected && panel.hass.connection === hass.connection && dialog.open;
  const closeFlow = () => {
    const id = current;
    current = undefined;
    if (id) void hass.callApi("DELETE", FLOW + "/" + id).catch(() => {});
  };
  const done = new Promise(resolve => {
    dialog.onclose = () => {
      if (!saving) closeFlow();
      form?.remove();
      dialog.remove();
      if (panel.accountDialog === dialog) panel.accountDialog = null;
      resolve(finished);
    };
  });
  const showError = message => {
    status.setAttribute("role", "alert");
    status.className = "error";
    status.textContent = message;
    status.scrollIntoView({block: "nearest"});
  };
  // HA replaces hass as translations load. The initial snapshot still owns
  // the flow connection, but its localize function lacks the new catalogs.
  let labels, selectors;
  const localize = (key, values) => labels?.(key, values) || panel.hass.localize?.(key, values);
  const selector = (key, values) => selectors?.(key, values) || panel.hass.localize?.(key, values);
  const render = step => {
    if (step.type === "create_entry" || (step.type === "abort" && step.reason === "reconfigure_successful")) {
      current = undefined;
      finished = true;
      dialog.close();
      return;
    }
    if (step.type !== "form") {
      current = undefined;
      // An aborted flow may still be showing a previous SIP password.
      form?.remove();
      form = undefined;
      submit.disabled = true;
      showError(localize(PREFIX + "abort." + step.reason, step.description_placeholders) || t("The account could not be saved."));
      return;
    }
    current = step.flow_id;
    // HA supplies the masked password selector and its suggestion. A retry
    // keeps the user's input, including a deliberately cleared password.
    const values = form?.data ?? initialValues(step.data_schema);
    form?.remove();
    form = customElements.get("ha-form")
      ? nativeForm(panel.hass, step, values, localize, selector)
      : accountTextFields(localize, step, values, t);
    controls.before(form);
    status.textContent = "";
    submit.disabled = false;
    if (step.errors?.base) showError(accountError(localize, step, step.errors.base));
  };
  dialog.oncancel = event => { if (saving) event.preventDefault(); };
  cancel.onclick = () => dialog.close();
  submit.onclick = async () => {
    if (saving || !current || !form) return;
    saving = submit.disabled = cancel.disabled = form.disabled = true;
    try {
      const step = await hass.callApi("POST", FLOW + "/" + current, form.data, headers);
      if (live()) render(step);
    } catch {
      if (live()) {
        submit.disabled = false;
        showError(t("The account could not be saved."));
      }
    } finally {
      saving = cancel.disabled = false;
      if (form) form.disabled = false;
      if (!live()) closeFlow();
    }
  };
  panel.accountDialog = dialog;
  dialog.showModal();
  try {
    [labels, selectors] = await Promise.all([
      hass.loadBackendTranslation?.("config_subentries", "voip_stack"),
      hass.loadBackendTranslation?.("selector", "voip_stack"),
      ensureNativeForm().catch(() => {}),
    ]);
    if (!live()) return done;
    if (!customElements.get("ha-form") && subentryId) {
      const link = document.createElement("a");
      link.className = "button";
      link.href = settingsUrl;
      link.textContent = t("Edit in VoIP Stack");
      status.replaceChildren(link);
      submit.hidden = true;
      return done;
    }
    const step = current
      ? await hass.callApi("GET", FLOW + "/" + current, undefined, headers)
      : await hass.callApi("POST", FLOW, { handler: [entryId, "phone"], subentry_id: subentryId }, headers);
    current = step.flow_id;
    if (live()) render(step);
    else closeFlow();
  } catch {
    closeFlow();
    if (live()) showError(t("The account editor could not be opened."));
  }
  return done;
}
