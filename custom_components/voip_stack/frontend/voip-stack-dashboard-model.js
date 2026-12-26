// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

/** Pure projections for the operator dashboard. Call state stays in HA. */
const VERSION = new URL(import.meta.url).searchParams.get("v") || "dev";
const { phoneCallPresentation, publicDialTarget, publicDisplayName, publicDisplayAddress } = await import(`./voip-stack-card-model.js?v=${encodeURIComponent(VERSION)}`);
const { AccountDirectory, dialableExtension, inPhonebook } = await import(`./voip-stack-phonebook.js?v=${encodeURIComponent(VERSION)}`);
export { AccountDirectory, inPhonebook };

const ACTIVE_STATES = new Set(["ringing", "calling", "connecting", "answering", "in_call", "held", "terminating"]);
const INTERNAL_KINDS = new Set(["browser", "sip_account", "esphome", "sip_account"]);
const SERVICE_TYPES = new Map([
  ["automation", "Automation"], ["assist_pipeline", "Assist pipeline"], ["media", "Media player"],
  ["queue", "Call queue"], ["paging", "Paging group"], ["ring", "Ring group"], ["conference", "Conference group"],
]);

export function normaliseDashboardConfig(value = {}) {
  if (value.device_id != null && typeof value.device_id !== "string") {
    throw new Error("Choose the calling phone using device_id.");
  }
  if (value.title != null && typeof value.title !== "string") throw new Error("Title must be text.");
  return { ...value, device_id: String(value.device_id || "").trim() };
}

export function dashboardRoster(value) {
  try {
    const data = typeof value === "string" ? JSON.parse(value) : value;
    const entries = Array.isArray(data) ? data : data?.contacts || data?.entries || [];
    return {rows:entries.filter(entry => entry && entry.enabled !== false),
      version:typeof data?.account_directory === "string" ? data.account_directory : null};
  } catch (_) { return {rows:[], version:null}; }
}

export function parseDashboardRoster(value) { return dashboardRoster(value).rows; }

function phoneForDevice(phones, deviceId) {
  if (!deviceId) return null;
  const rows = [...phones.values()];
  const account = rows.find((phone) => (phone.account_device_id || phone.device_id) === deviceId);
  if (account) return account;
  const hardware = rows.filter((phone) => phone.device_id === deviceId || phone.hardware_device_id === deviceId);
  return hardware.length === 1 ? hardware[0] : null;
}

export function ownerDeviceInfo(devices, phones, deviceId) {
  if (!deviceId) return null;
  const device = devices.find((entry) => entry.device_id === deviceId);
  if (!device) return null;
  const phone = phoneForDevice(phones, deviceId);
  const kind = phone?.kind || device.kind || device.endpoint_type || (device.browser_client ? "browser" : "esphome");
  if (!["browser", "sip_account", "sip_account", "esphome"].includes(kind)) return null;
  return { ...device, ...phone, device_id: device.device_id, kind, browser_client: kind !== "esphome",
    state: phone?.state || "unavailable", availability: phone?.availability || "unavailable",
    calls: phone?.calls || [] };
}

export function dashboardSections(phones, roster, ownerId, ordered = null) {
  const rosterByIdentity = new Map();
  for (const entry of roster) {
    for (const identity of [entry.metadata?.endpoint_id, entry.endpoint_id, entry.metadata?.device_id, entry.device_id, entry.id]) {
      if (identity) rosterByIdentity.set(identity, entry);
    }
  }
  const selected = phoneForDevice(phones, ownerId);
  const internals = [...phones.values()].map((phone) => {
    const match = rosterByIdentity.get(phone.endpoint_id) || rosterByIdentity.get(phone.account_device_id) || rosterByIdentity.get(phone.device_id);
    const endpoint = match?.metadata?.endpoint_id || match?.endpoint_id;
    const entry = !endpoint || endpoint === phone.endpoint_id ? match : null;
    // The independently refreshed roster may be missing or still name the
    // previous account on this hardware. The monitor owns the current login.
    const username = phone.account_username || phone.username || entry?.account_username || entry?.username;
    const name = publicDisplayAddress(publicDisplayName(phone) || publicDisplayName(entry) || username);
    return { ...phone, id: entry?.id || "", username, name, icon: phone.icon || entry?.icon,
      metadata: { ...entry?.metadata, ...phone.metadata, ...(phone.kind && {endpoint_kind: phone.kind}) },
      tile_key: `endpoint:${phone.endpoint_id}`, owner: !!selected && phone.endpoint_id === selected.endpoint_id };
  });
  const owner = internals.find((phone) => phone.owner) || null;
  const endpointIds = new Set(internals.map((phone) => phone.endpoint_id));
  const deviceIds = new Set(internals.flatMap((phone) => [phone.device_id, phone.account_device_id, phone.hardware_device_id]).filter(Boolean));
  const contactTile = entry => ({
    ...entry,
    extension: dialableExtension(entry),
    tile_key: entry.quickKey ? `quick:${entry.quickKey}` : `contact:${entry.id || publicDialTarget(entry)}`,
    name: publicDisplayAddress(publicDisplayName(entry)),
    kind: "contact", state: "unknown", availability: "unknown", calls: [],
  });
  if (ordered) {
    const live = new Map(internals.map(phone => [phone.endpoint_id, phone]));
    const contacts = [];
    for (const entry of ordered) {
      if (entry.quickPhone) {
        const peer = live.get(entry.endpoint_id);
        if (peer && !peer.owner) contacts.push({...peer, quickKey:entry.quickKey, display_address:peer.extension || ""});
      } else {
        const tile = contactTile(entry);
        tile.display_address = publicDisplayAddress(entry.quickLabel ?? (entry.extension || entry.number));
        contacts.push(tile);
      }
    }
    return {owner, internals:[], contacts};
  }
  const contacts = roster.filter((entry) => {
    const meta = entry.metadata || {};
    if (meta.quick_dial === false) return false;
    const endpointId = meta.endpoint_id || entry.endpoint_id;
    const deviceId = meta.device_id || entry.device_id;
    if (endpointIds.has(endpointId) || deviceIds.has(deviceId) ||
        endpointIds.has(entry.id) || deviceIds.has(entry.id) ||
        (ownerId && [deviceId, entry.id].includes(ownerId))) return false;
    if (INTERNAL_KINDS.has(String(meta.endpoint_kind || "").toLowerCase()) || !publicDialTarget(entry)) return false;
    return !["voicemail", "parking"].includes(String(entry.type || meta.type || "").toLowerCase());
  }).map(contactTile);
  const rows = [...internals, ...contacts];
  const names = new Map();
  for (const row of rows) {
    const name = row.name.toLowerCase();
    names.set(name, (names.get(name) || 0) + 1);
  }
  for (const row of rows) {
    row.duplicate_name = names.get(row.name.toLowerCase()) > 1;
    row.display_address = publicDisplayAddress(row.extension || row.number);
    if (row.duplicate_name && !row.display_address) {
      const address = publicDisplayAddress(publicDialTarget(row));
      if (address !== row.name) row.display_address = address;
    }
  }
  const sort = (a, b) => String(a.name || "").localeCompare(String(b.name || ""), undefined, { sensitivity: "base", numeric: true });
  const extensionSort = (a, b) => {
    const left = String(a.extension || ""); const right = String(b.extension || "");
    if (left && right && left !== right) return left.localeCompare(right, undefined, { numeric: true });
    if (!!left !== !!right) return left ? -1 : 1;
    return sort(a, b);
  };
  return { owner, internals: internals.filter((phone) => !phone.owner).sort(extensionSort), contacts: contacts.sort(sort) };
}

function serviceType(phone) {
  const meta = phone?.metadata || {};
  return SERVICE_TYPES.get(meta.virtual_endpoint || meta.group_type || phone?.type);
}

export function dashboardTypeFor(phone) {
  const service = serviceType(phone);
  if (service) return service;
  const meta = phone?.metadata || {};
  const kind = String(phone?.kind || meta.endpoint_kind || "").toLowerCase();
  if (["browser", "sip_account"].includes(kind)) return "SIP account";
  if (kind === "esphome") return "ESPHome phone";
  return "Saved contact";
}

export function dashboardIconFor(phone) {
  for (const custom of [phone?.icon, phone?.metadata?.icon]) {
    if (typeof custom === "string" && /^mdi:[a-z0-9]+(?:-[a-z0-9]+)*$/.test(custom)) return custom;
  }
  if (String(phone?.kind || phone?.metadata?.endpoint_kind || "").toLowerCase() === "browser") return "mdi:home-assistant";
  return {
    "SIP account": "mdi:phone-classic", "ESPHome phone": "mdi:deskphone",
    "SIP phone": "mdi:phone-classic", "Saved contact": "mdi:contacts",
    "Automation": "mdi:robot", "Assist pipeline": "mdi:account-voice",
    "Media player": "mdi:speaker", "Call queue": "mdi:account-clock", "Paging group": "mdi:bullhorn",
    "Ring group": "mdi:phone-ring", "Conference group": "mdi:account-group",
  }[dashboardTypeFor(phone)];
}

export function distinctCalls(phone) {
  const result = new Map();
  for (const call of phone?.calls || []) {
    const id = String(call.id || call.call_id || "");
    if (!id) continue;
    const previous = result.get(id);
    if (!previous || call.pickup_available || (previous.held && !call.held)) result.set(id, { ...call, id });
  }
  return [...result.values()];
}

export function primaryDashboardCall(phone) {
  const calls = distinctCalls(phone);
  return calls.find((call) => call.pickup_available || phoneCallPresentation(call).incoming) ||
    calls.find((call) => call.state === "confirmed" && !call.held) || calls[0] || null;
}

export function dashboardPeerName(call) {
  return String((call?.state !== "confirmed" && call?.incoming_display_name) || call?.peer_name || "").trim();
}

export function dashboardPeerDevice(call) {
  const name = dashboardPeerName(call);
  const device = String(call?.peer_device_name || "").trim();
  return call?.state === "confirmed" && name && name.toLowerCase() !== device.toLowerCase() ? device : "";
}

export function phonePresentation(phone, { contactTile = false } = {}) {
  let state = String(phone?.state || "unknown").toLowerCase();
  const unknownLabel = serviceType(phone) ? "" : "Unknown";
  const calls = distinctCalls(phone);
  const primary = primaryDashboardCall(phone);
  if (state === "ringing" && primary && phoneCallPresentation(primary).outgoing) state = "calling";
  if (contactTile && ["incoming", "connecting", "remote_ringing"].includes(state)) {
    const direction = primary?.direction || phone?.direction;
    if (state === "incoming" || primary?.pickup_available) state = "ringing";
    else if (direction === "outgoing" || (state === "remote_ringing" && !direction)) state = "calling";
  }
  const unavailable = ["offline", "unavailable"].includes(String(phone?.availability || "")) && !ACTIVE_STATES.has(state);
  const visual = state === "ringing" ? "ringing" : contactTile && state === "calling" ? "calling" :
    ACTIVE_STATES.has(state) ? "busy" : unavailable || state === "unavailable" ? "offline" : "idle";
  let label = "Available";
  if (phone?.kind === "contact") label = "";
  else if (visual === "offline") label = "Offline";
  else if (state === "ringing") label = phone?.owner ? "Incoming" : "Ringing";
  else if (state === "calling") label = "Calling";
  else if (state === "held") label = "On hold";
  else if (visual === "busy") label = "In call with";
  else if (phone?.dnd) label = "Do not disturb";
  else if (state === "unknown") label = unknownLabel;
  return {
    visual, state, label, summaryLabel: label || unknownLabel, primary, calls,
    peer: dashboardPeerName(primary),
    held: calls.filter((call) => call.held),
    incoming: calls.filter((call) => call.pickup_available || phoneCallPresentation(call).incoming),
    // Transfer intent must be explicit; two calls alone do not imply it.
    attended: phone?.attended_transfer === true || calls.some((call) => call.attended_transfer === true),
  };
}

export function dashboardCanCall(owner, target, ready = true) {
  return ready && !!owner?.device_id && owner.state === "idle" && !!publicDialTarget(target) && !target?.owner &&
    !["offline", "unavailable"].includes(owner.availability) &&
    (target?.kind === "contact" || target?.state === "idle");
}

export function dashboardPickupCandidate(owner, target, ready = true) {
  if (!ready || !owner?.device_id || owner.state !== "idle" || target?.owner || target?.state !== "ringing") return null;
  const eligible = distinctCalls(target).filter((call) => call.pickup_available);
  return eligible.length === 1 ? eligible[0] : null;
}

export function dashboardColumnCount(width) {
  return width >= 1420 ? 5 : width >= 1050 ? 4 : width >= 700 ? 3 : width >= 350 ? 2 : 1;
}

const IT = {
  "VoIP Dashboard": "Dashboard VoIP", "Extensions": "Interni", "Contacts": "Contatti",
  "Registered endpoints on your system": "Telefoni del sistema", "Saved external numbers": "Numeri esterni salvati",
  "Your phone": "Il tuo telefono", "Available": "Disponibile", "Offline": "Non in linea",
  "Ringing": "Squilla", "Incoming": "In arrivo", "Incoming call": "Chiamata in arrivo",
  "via": "tramite", "Calling": "Chiamata in corso", "In call with": "In chiamata con", "On hold": "In attesa",
  "Do not disturb": "Non disturbare", "Pick up": "Rispondi qui", "Choose call": "Scegli chiamata",
  "Answer with video": "Rispondi in video", "Answer audio only": "Rispondi solo audio",
  "Answer": "Rispondi", "Decline": "Rifiuta", "Hang up": "Riaggancia", "Call details": "Dettagli chiamata",
  "Attended transfer": "Trasferimento assistito", "Close": "Chiudi", "Unknown": "Sconosciuto", "Connected": "Connessa",
  "Select the calling phone in the card editor.": "Seleziona il telefono chiamante nell'editor della card.",
  "Waiting for phone state": "In attesa degli stati", "Reconnecting": "Riconnessione in corso",
  "No extensions available.": "Nessun interno disponibile.", "No saved contacts.": "Nessun contatto salvato.",
  "Calling phone": "Telefono chiamante", "Title (optional)": "Titolo (facoltativo)",
  "SIP account": "Account SIP", "ESPHome phone": "Telefono ESPHome",
  "SIP phone": "Telefono SIP", "Saved contact": "Contatto salvato", "Automation": "Automazione",
  "Assist pipeline": "Pipeline Assist", "Ring group": "Gruppo di squillo", "Conference group": "Gruppo conferenza",
  "Saved numbers, groups and automations": "Numeri salvati, gruppi e automazioni",
  "Choose a phone": "Scegli un telefono", "Reload phones": "Ricarica telefoni",
  "Missing phone": "Telefono non disponibile", "Call": "Chiama", "Voicemail": "Segreteria",
  "Call already active on the calling phone.": "Il telefono chiamante ha già una chiamata attiva.",
};

export function dashboardTranslate(language, text, fallback = (value) => value) {
  return String(language || "").toLowerCase().startsWith("it") ? IT[text] || fallback(text) : fallback(text);
}
