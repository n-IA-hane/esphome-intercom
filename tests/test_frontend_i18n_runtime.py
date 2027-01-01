"""Runtime contracts for the custom-card locale boundary."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "custom_components/voip_stack/frontend/voip-stack-i18n.js"
CARD_MODEL = ROOT / "custom_components/voip_stack/frontend/voip-stack-card-model.js"


def test_frontend_translates_supported_languages_and_falls_back_to_english() -> None:
    script = f"""
import {{ voipStackTranslate }} from {MODULE.as_uri()!r};
const checks = [
  [{{ language: "pt-BR" }}, "Answer", "Atender"],
  [{{ language: "pt" }}, "Extension:", "Extensão:"],
  [{{ language: "de-DE" }}, "Answer", "Annehmen"],
  [{{ language: "de" }}, "Extension:", "Nebenstelle:"],
  [{{ language: "it" }}, "Answer", "Rispondi"],
  [{{ language: "it-IT" }}, "Call", "Chiama"],
  [{{ language: "it" }}, "Decline", "Rifiuta"],
  [{{ language: "it" }}, "Hangup", "Riaggancia"],
  [{{ language: "it" }}, "Options", "Opzioni"],
  [{{ language: "it" }}, "Audio codec", "Codec audio"],
  [{{ language: "de" }}, "Audio codec", "Audiocodec"],
  [{{ language: "pt-BR" }}, "Audio codec", "Codec de áudio"],
  [{{ language: "fr" }}, "Audio codec", "Codec audio"],
  [{{ language: "cs" }}, "Audio codec", "Zvukový kodek"],
  [{{ language: "ar" }}, "Audio codec", "ترميز الصوت"],
  [{{ language: "it-IT" }}, "Call popups", "Popup chiamate"],
  [{{ language: "it" }}, "Save", "Salva"],
  [{{ language: "it" }}, "Incoming: Casa", "In arrivo: Casa"],
  [{{ language: "it" }}, "Calling Answer...", "Chiamata a Answer..."],
  [{{ language: "it-IT" }}, "In Call: Reception@Hotel", "In chiamata con Reception@Hotel"],
  [{{ language: "it" }}, "Call with *42 $& {{name}} ended.", "Chiamata con *42 $& {{name}} terminata."],
  [{{ language: "en" }}, "Call popups", "Call popups"],
  [{{ language: "pt-BR" }}, "Incoming: Sala", "Recebendo: Sala"],
  [{{ language: "de-DE" }}, "Calling Büro...", "Büro wird angerufen..."],
  [{{ language: "pt-BR" }}, "Call with Sala ended.", "Chamada com Sala encerrada."],
  [{{ language: "de-DE" }}, "Call with Büro ended.", "Gespräch mit Büro beendet."],
  [{{ language: "it" }}, "Record call", "Registra chiamata"],
  [{{ language: "it" }}, "Reason: Busy", "Motivo: Occupato"],
  [{{ language: "it" }}, "Video unavailable: Timeout", "Video non disponibile: Tempo scaduto"],
  [{{ language: "de-DE" }}, "Call popups", "Anruf-Popups"],
  [{{ language: "de" }}, "Minimize call", "Anruf minimieren"],
  [{{ language: "pt-PT" }}, "Call popups", "Pop-ups de chamadas"],
  [{{ language: "pt-BR" }}, "Reopen call", "Reabrir chamada"],
  [{{ language: "cs-CZ" }}, "Answer", "Přijmout"],
  [{{ language: "cs" }}, "Call popups", "Vyskakovací okna hovorů"],
  [{{ language: "cs" }}, "SIP account", "Účet SIP"],
  [{{ language: "cs" }}, "No messages", "Žádné zprávy"],
  [{{ language: "cs" }}, "Calling Answer...", "Volání Answer..."],
  [{{ language: "cs" }}, "Reason: Busy", "Důvod: Obsazeno"],
  [{{ language: "cs" }}, "Call with *42 $& {{name}} ended.", "Hovor s *42 $& {{name}} skončil."],
  [{{ language: "de" }}, "Call with *42 $& {{name}} ended.", "Gespräch mit *42 $& {{name}} beendet."],
  [{{ language: "pt" }}, "Call with *42 $& {{name}} ended.", "Chamada com *42 $& {{name}} encerrada."],
  [{{ language: "ar" }}, "Answer", "ردّ"],
  [{{ language: "ar-LB" }}, "Call popups", "نوافذ المكالمات المنبثقة"],
  [{{ language: "ar" }}, "No messages", "لا توجد رسائل"],
  [{{ language: "ar" }}, "Calling Answer...", "جارٍ الاتصال بـ Answer..."],
  [{{ language: "ar" }}, "Call with *42 $& {{name}} ended.", "انتهت المكالمة مع *42 $& {{name}}."],
  [{{ language: "ar" }}, "Reason: Busy", "السبب: مشغول"],
  [{{ language: "fr" }}, "Call popups", "Fenêtres d'appel"],
  [{{ language: "fi" }}, "Call popups", "Call popups"],
  [{{ language: "cs" }}, "Unknown provider response", "Unknown provider response"],
];
for (const [hass, source, expected] of checks) {{
  const actual = voipStackTranslate(hass, source);
  if (actual !== expected) throw new Error(`${{source}}: ${{actual}} !== ${{expected}}`);
}}
"""
    subprocess.run(["node", "--input-type=module", "--eval", script], check=True)


def test_contacts_panel_translates_filters_exports_and_import_previews() -> None:
    script = r"""
import assert from "node:assert/strict";
const { voipStackTranslate } = await import(process.argv[1]);
const labels = ["Contact type", "Edit in VoIP Stack", "Export", "Download"];
const locales = {
  "cs-CZ": ["Typ kontaktu", "Upravit ve VoIP Stack", "Exportovat", "Stáhnout"],
  "pt-BR": ["Tipo de contato", "Editar no VoIP Stack", "Exportar", "Baixar"],
  "de-DE": ["Kontakttyp", "In VoIP Stack bearbeiten", "Exportieren", "Herunterladen"],
  "fr-FR": ["Type de contact", "Modifier dans VoIP Stack", "Exporter", "Télécharger"],
  "it-IT": ["Tipo di contatto", "Modifica in VoIP Stack", "Esporta", "Scarica"],
  "ar-LB": ["نوع جهة الاتصال", "تعديل في VoIP Stack", "تصدير", "تنزيل"],
};
const messages = [
  "Before removing a recipient, check that no automations use it.",
  "Contact files can include email addresses. Importing them does not change voicemail delivery.",
  "Only email delivery stops. Voicemail stays on and keeps your messages.",
  "Voicemail settings are unavailable. You can still edit the contact.",
  "Set up phones and forwarding in the SIP account. Unlinking keeps the account.",
  "Hide this number from Phonebook and exports",
  "Hidden numbers stay out of Phonebook and exports. Caller ID and call forwarding still work.",
  "All numbers are hidden. To share a number, clear its checkbox and choose who can find it in Phonebook.",
  "Email address",
  "Changing this private address updates email delivery for all checked mailboxes. Clearing it stops email delivery.",
  "Send recordings by email",
  "Enter a valid email address.",
  "Transcribe new messages",
  "Home Assistant person", "Automatic (from {name})", "Automatic (from the photo folder)",
  "Automatic (no photo)", "Custom", "Change file", "Remove the uploaded photo when you save?",
  "Use {name} for all linked SIP accounts? This replaces their previous person assignments.",
  "Services", "Labels (comma separated)", "Favorites", "Call destinations",
  "SIP accounts",
  "Address book only",
  "Use an existing SIP account",
  "Create a new SIP account",
  "Extension number",
  "Enter the number people will dial to call this person, for example 418.",
  "Dial {number} to call this person.",
  "The next step shows the username and password for the phone. You can edit both before saving.",
  "Review phone login",
  "Save the contact without creating a phone account.",
  "Choose an existing SIP account",
  "Current recipient: {email}",
  "Unavailable recipient",
  "Add the contact's email address above to use it for voicemail.",
  "Set up SMTP in Home Assistant",
  "Refresh senders",
  "Choose a sender",
  "SMTP sender",
  "Disable voicemail",
  "Disable voicemail for {accounts}? This permanently deletes all messages, settings and PINs for these mailboxes.",
  "Also remove {email} from SMTP",
  "SMTP recipients no longer used by voicemail",
  "Remove from SMTP",
  "Remove {email} from SMTP? Check that no automations use this recipient.",
  "Contact saved. The previous recipient was kept in SMTP.",
  "Contact saved. Voicemail changes for {account} are incomplete.",
  "The SMTP sender is unavailable. Check SMTP in Home Assistant.",
  "Set up speech recognition and a language in VoIP Stack before enabling transcription.",
  "Check voicemail settings in VoIP Stack and try again.",
  "1 contact", "Exported 1 contact.", "Import without 1 conflicting contact", "Skipped 1 conflicting contact",
  "Search by name, extension, number, email or label", "All types", "Address book contact",
  "Call destination", "Paging group", "Call queue", "Assist", "Service", "Group",
  "Internal destinations", "Read-only", "Synced",
  "ESP phones show the first {budget} favorites of their account.",
  "{reserve} more slots are kept for contacts written in the phone's own configuration.",
  "{name} has {total} favorites. Its ESP phones leave out the last ones.",
  "Favorite for", "All accounts", "Number in favorites",
  "Each account keeps its own order. Change it in the SIP account or on its card.",
  "A hidden entry is in nobody's favorites. Its stars return when you show it again.",
  "A new contact starts as a favorite of every account. Change its stars in the list.",
  "Export format", "Export all pages matching your filters. Only shared contacts are included by default.",
  "Include contacts that are not shared", "No contacts match these export settings.", "Exported {count} contacts.",
  "Choose a vCard (.vcf), CSV or VoIP Stack JSON file. Embedded vCard photos are resized. Logos, sounds and keys are removed.",
  "New {new} · Matches {matches} · Conflicts {conflicts} · Errors {errors}",
  "New {new} · Updates {updates} · Duplicates {duplicates} · Conflicts {conflicts} · Errors {errors}",
  "Update", "Update if changed", "Some contacts cannot be imported. Replace still removes every existing manual contact.",
  "Managed destinations", "Matched", "Changed", "Missing", "Matched {matched} · Changed {changed} · Missing {missing}",
  "Import only changes manual contacts. VoIP Stack JSON can also restore missing media and automation destinations separately.",
  "Create {name} in VoIP Stack? This adds the call destination only. Set up any Home Assistant automation separately.",
  "Call destination added.", "Timeout {seconds} s", "Fallback destination {destination}",
  "Contacts changed. Review the new preview before importing.",
  "Choose a VoIP Stack JSON export from Contacts.",
  "No contacts can be imported. Existing contacts were kept.",
  "This export is too large. Narrow the filters and try again.",
  "Some saved contacts cannot be read.",
  "This call destination cannot be added. Check its settings in VoIP Stack.",
  "The file contains too many contacts. Split it into smaller files.",
];
const placeholders = text => (text.match(/\{\w+\}/g) || []).sort();
for (const [language, expected] of Object.entries(locales)) {
  const translate = text => voipStackTranslate({ language }, text);
  assert.deepEqual(labels.map(translate), expected);
  for (const source of messages) {
    const translated = translate(source);
    // These labels have identical spelling in French and English.
    if (language === "fr-FR" && ["1 contact", "Assist", "Service", "Services"].includes(source)) {
      assert.equal(translated, source);
    } else {
      assert.notEqual(translated, source, language + " " + source);
    }
    assert.deepEqual(placeholders(translated), placeholders(source), language + " " + source);
  }
}
"""
    subprocess.run(["node", "--input-type=module", "--eval", script, MODULE.as_uri()], check=True)


def test_frontend_translates_end_reasons_and_wrapped_errors() -> None:
    script = f"""
import {{ voipStackTranslate }} from {MODULE.as_uri()!r};
import {{ formatEndReason }} from {CARD_MODEL.as_uri()!r};
const check = (language, source, expected) => {{
  const actual = voipStackTranslate({{ language }}, source);
  if (actual !== expected) throw new Error(`${{language}} ${{source}}: ${{actual}} !== ${{expected}}`);
}};
// SIP text from the peer must survive translation untouched.
const detail = "Busy Here $& {{name}}";

const endReasons = [
  ["declined", "self", "", "Recusa local"],
  ["declined", "self", detail, `Recusa local: "${{detail}}"`],
  ["declined", "dest", detail, `O destinatário recusou: "${{detail}}"`],
  ["declined", "", detail, `Recusada: "${{detail}}"`],
  ["error", "self", "486", "Erro local (código 486)"],
  ["error", "self", detail, `Erro local: "${{detail}}"`],
  ["error", "remote", detail, `Erro no outro lado: "${{detail}}"`],
  ["error", "source", "", "Erro no chamador"],
  ["error", "", "500", "Erro (código 500)"],
  ["idle", "remote", "remote_hangup", "Desligamento remoto"],
];
for (const [kind, origin, reason, expected] of endReasons) {{
  check("pt-BR", `Reason: ${{formatEndReason({{ kind, origin, reason }})}}`, `Motivo: ${{expected}}`);
}}

check("pt-BR", "Auto Answer was not enabled: Browser camera access was not granted.",
  "O atendimento automático não foi ativado: O acesso à câmera no navegador não foi permitido.");
check("pt-BR", `Audio media update failed: ${{detail}}`, `Falha ao atualizar a mídia de áudio: ${{detail}}`);
check("pt-BR", "Video unavailable: SIP video negotiation timed out",
  "Vídeo indisponível: Tempo esgotado na negociação do vídeo SIP");
check("pt-BR", "Browser cannot encode negotiated SIP video H264",
  "O navegador não consegue codificar o vídeo SIP negociado H264");
check("pt-BR", "Camera 2", "Câmera 2");
check("pt-BR", "Speaker (Realtek Audio)", "Speaker (Realtek Audio)");

check("it", "Video unavailable: SIP video negotiation timed out",
  "Video non disponibile: Tempo scaduto per l'accordo sul formato video");
check("de", "Camera 2", "Kamera 2");
check("fr", "Browser cannot encode negotiated SIP video H264", "Le navigateur ne peut pas envoyer de vidéo H264");
check("cs", "The call has already ended.", "Hovor už skončil.");

// English and languages without a table return the source unchanged.
for (const language of ["en", "nl"]) {{
  for (const source of [
    `Local decline: "${{detail}}"`,
    "Error (code 500)",
    `Auto Answer was not enabled: ${{detail}}`,
    `Audio media update failed: ${{detail}}`,
    "Browser cannot encode negotiated SIP video H264",
    "Camera 2",
    "Phone media error",
  ]) check(language, source, source);
}}
// A head that a language already has is now translated; the detail stays literal.
for (const language of ["de", "it", "cs", "fr"]) {{
  const head = voipStackTranslate({{ language }}, "Local error");
  if (head === "Local error") throw new Error(`${{language}}: missing "Local error"`);
  check(language, `Local error: "${{detail}}"`, `${{head}}: "${{detail}}"`);
}}
"""
    subprocess.run(["node", "--input-type=module", "--eval", script], check=True)


def test_every_card_language_covers_the_same_messages() -> None:
    script = f"""
import {{ readFileSync }} from "node:fs";
const source = readFileSync({str(MODULE)!r}, "utf8");
const tables = new Function(source.slice(0, source.indexOf("const DYNAMIC_MESSAGES"))
  + ";return {{CS, PT_BR, DE, FR, IT, AR}}")();
const messages = new Set(Object.values(tables).flatMap(table => Object.keys(table)));
for (const [language, table] of Object.entries(tables)) {{
  const missing = [...messages].filter(message => !(message in table));
  if (missing.length) throw new Error(`${{language}} lacks ${{JSON.stringify(missing.slice(0, 5))}}`);
}}
"""
    subprocess.run(["node", "--input-type=module", "-e", script], check=True, text=True, capture_output=True)


def test_contact_editor_errors_have_a_translation() -> None:
    """Everything the contact commands refuse in the editor is shown in the administrator's language."""
    source = (MODULE.parents[1] / "ha/contacts/websocket.py").read_text(encoding="utf-8")
    refusals = set(re.findall(r'_(?:Invalid|Changed)\("([A-Z][^"]+)"\)', source))
    # Imported files are developer input, never typed into the editor.
    refusals.discard("Account links and local number settings cannot be imported.")
    assert {"Enter a name.", "Enter a valid SIP address."} <= refusals
    script = f"""
import {{ readFileSync }} from "node:fs";
const source = readFileSync({str(MODULE)!r}, "utf8");
const table = new Function(source.slice(0, source.indexOf("const DYNAMIC_MESSAGES")) + ";return IT")();
const missing = {json.dumps(sorted(refusals))}.filter(message => !(message in table));
if (missing.length) throw new Error(JSON.stringify(missing));
"""
    done = subprocess.run(["node", "--input-type=module", "-e", script], text=True, capture_output=True)
    assert not done.returncode, done.stderr
