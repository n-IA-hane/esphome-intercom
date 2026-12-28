# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Entry-owned standard LDAP directory, independent of host OS services."""

import asyncio
import ssl
import logging
import uuid

from homeassistant.core import callback
from homeassistant.helpers import issue_registry as ir

from ..configuration.const import DOMAIN
from ..contacts.photo_http import phone_photo_url
from ..directory.directory_runtime import async_refresh_directory, directory_number_uri, directory_uri
from ..runtime.tasks import create_runtime_task
from .ldap_server import LdapDirectoryServer
from ..configuration.directory_service import settings, validate_settings
from .phone_auth import PhoneAccountAuthenticator
from ..runtime.entry import runtime_data, sip_registrar

_LOGGER = logging.getLogger(__name__)
def tls_context(config):
    if not (config["tls"] or config["certificate"] or config["private_key"]):
        return None
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(config["certificate"], config["private_key"])
    return context


class PhoneServices:
    """One listener coordinator sharing the existing directory and account owners."""

    def __init__(self, hass, entry):
        from .esphome_provisioning import EspHomeProvisioner

        self.hass, self.entry, self.runtime = hass, entry, entry.runtime_data
        if self.runtime.phone_provisioning is None or self.runtime.phone_provisioning._closed:
            self.runtime.phone_provisioning = EspHomeProvisioner(hass, entry)
        self.controller = self.runtime.phone_provisioning
        self.auth = PhoneAccountAuthenticator(hass, entry)
        self._lock = asyncio.Lock()
        self._revision = 0
        self._closed = False
        self._config = None
        self._failed = False
        self._directory_unsubscribe = None
        self._account_unsubscribe = None

    def _owned(self, revision=None):
        return (not self._closed and runtime_data(self.hass) is self.runtime
                and self.runtime.phone_services is self
                and (revision is None or revision == self._revision))

    def _issue(self, name, port):
        ir.async_create_issue(self.hass, DOMAIN, "phone_service_" + name, is_fixable=False,
            is_persistent=False, severity=ir.IssueSeverity.ERROR,
            translation_key="phone_service_unavailable",
            translation_placeholders={"service": name.upper(), "port": str(port)})

    async def _ldap_photo(self, viewer, reference, pid):
        """Read a single stored JPEG while its original directory link is still visible."""
        from homeassistant.config_entries import ConfigEntryState

        from ...core.utilities.ldap_codec import MAX_JPEG_BYTES
        from ..contacts.call_photo import account_photo_id
        from ..contacts.photo_http import offered_photo
        from ..contacts.photos import photo_id

        photos, contacts = self.runtime.contact_photos, self.runtime.contacts
        if photos is None or contacts is None:
            return None

        def current():
            if (not self._owned() or self.entry.state is not ConfigEntryState.LOADED
                    or photos is not self.runtime.contact_photos or contacts is not self.runtime.contacts):
                return False
            if reference[0] == "sip_account":
                return (contacts.fallback_photo(*reference) == pid
                        and account_photo_id(self.hass, self.entry, reference[1], viewer=viewer) == pid)
            book = self.runtime.directory.contact_book
            return (book is not None and book.revision == contacts.revision
                    and offered_photo(self.hass, viewer, reference) == pid)

        if not current():
            return None
        data = await photos.async_read(pid)
        if (data and len(data) <= MAX_JPEG_BYTES and data.startswith(b"\xff\xd8")
                and data.endswith(b"\xff\xd9") and photo_id(data) == pid and current()):
            return data
        return None

    def _esp_reserve_for(self, principal):
        """The static-contact reserve for a managed ESP, else None (no budget).

        A managed ESP is an ESPHome-kind endpoint, or a native SIP account
        whose physical owner is an ESPHome device (its registry kind stays
        ``sip_account``).
        """
        from ...pbx.contacts.book import DEFAULT_ESP_RESERVE
        from ..configuration.managed_phones import is_managed_esp

        if principal is None:
            return None
        endpoint_id = principal if isinstance(principal, str) else principal.endpoint_id
        endpoint = self.runtime.endpoints.get(endpoint_id)
        if endpoint is None:
            return None
        if not is_managed_esp(self.entry, endpoint):
            return None
        store = getattr(self.runtime, "contacts", None)
        return store.settings().esp_reserve if store is not None else DEFAULT_ESP_RESERVE

    @callback
    def _directory_changed(self):
        if self._owned() and self.runtime.ldap_server is not None:
            self.runtime.ldap_server.validate_records()
            self.controller.schedule()

    @callback
    def _account_changed(self, usernames):
        server = self.runtime.ldap_server
        if self._owned() and server is not None:
            for username in usernames:
                create_runtime_task(self.hass, server.async_revoke_endpoint("", username=username))

    async def async_reconcile(self, *, force=False):
        try:
            config = settings(self.entry)
            validate_settings(config)
        except (TypeError, ValueError):
            self._revision += 1
            revision = self._revision
            async with self._lock:
                if self._owned(revision):
                    self._failed = True
                    await self._close_listener()
                    if self._owned(revision):
                        self._issue("ldap", "configuration")
                        self.controller.configure_directory_service(None)
            return
        if not force and not self._failed and config == self._config and self.auth.registrar is sip_registrar(self.hass):
            return
        self._revision += 1
        revision = self._revision
        async with self._lock:
            if not self._owned(revision):
                return
            self._config = config
            self._failed = True
            if self._account_unsubscribe is not None:
                self._account_unsubscribe()
            self.auth = PhoneAccountAuthenticator(self.hass, self.entry)
            if self.auth.registrar is not None:
                self._account_unsubscribe = self.auth.registrar.subscribe_account_changes(self._account_changed)
            if not config["enabled"]:
                await self._close_listener()
                if self._owned(revision):
                    self.controller.configure_directory_service({**config, "ldap_port": config["ldap_port"] or 1389})
                    for name in ("tls", "ldap"):
                        ir.async_delete_issue(self.hass, DOMAIN, "phone_service_" + name)
                    self.controller.start()
                    self._failed = False
                return
            if await async_refresh_directory(self.hass) is None or not self._owned(revision):
                return
            if self._directory_unsubscribe is None:
                self._directory_unsubscribe = self.runtime.directory.subscribe(self._directory_changed)
            try:
                context = await self.hass.async_add_executor_job(tls_context, config)
            except (OSError, ValueError, ssl.SSLError):
                if self._owned(revision):
                    # A requested TLS configuration must not leave the previous
                    # plaintext listener serving. Native keeps its last snapshot.
                    await self._close_listener()
                if self._owned(revision):
                    self._issue("tls", config["ldap_port"])
                    self.controller.configure_directory_service(None)
                    self.controller.start()
                return
            if not self._owned(revision):
                return
            ir.async_delete_issue(self.hass, DOMAIN, "phone_service_tls")
            try:
                from ..configuration.destination_visibility import viewer_id

                from ..configuration.quick_contacts import esp_quick_items

                quick = getattr(getattr(self.runtime, "contacts", None), "quick", None)
                server = LdapDirectoryServer(self.runtime.directory, self.auth.authenticate,
                    viewer_for=lambda endpoint_id: viewer_id(self.entry, endpoint_id),
                    quick_for=lambda viewer: esp_quick_items(self.hass, viewer) if quick else None,
                    quick_revision=quick.revision if quick else None,
                    base_dn=config["base_dn"], allow_anonymous=config["allow_anonymous"],
                    authorize_callback=self.auth.valid,
                    owner_callback=self._owned,
                    fault_callback=lambda generation, faults: self._record_faults(generation, faults),
                    uri_for=lambda row: directory_uri(self.hass, row),
                    contact_book=lambda: getattr(self.runtime.directory, "contact_book", None),
                    number_uri=lambda number: directory_number_uri(self.hass, number),
                    esp_reserve_for=self._esp_reserve_for,
                    photo_read=self._ldap_photo,
                    photo_uri=lambda photo: phone_photo_url(self.hass, self.runtime, photo))
                await self._close_listener()
                if not self._owned(revision):
                    return
                await server.async_start(config["listen_host"], config["ldap_port"],
                                         ssl_context=context if config["tls"] else None,
                                         starttls_context=None if config["tls"] else context)
            except (OSError, ValueError):
                if "server" in locals():
                    await server.async_close()
                if self._owned(revision):
                    self._issue("ldap", config["ldap_port"])
                    self.controller.configure_directory_service(None)
                    self.controller.start()
                return
            if not self._owned(revision):
                await server.async_close()
                return
            self.runtime.ldap_server = server
            server.validate_records()
            ir.async_delete_issue(self.hass, DOMAIN, "phone_service_ldap")
            self.controller.configure_directory_service({**config, "ldap_port": server.port}, epoch=uuid.uuid4().hex)
            self.controller.start()
            self._failed = False

    def _record_faults(self, generation, faults):
        if self._owned():
            from ..diagnostics.storage_issues import async_sync_ldap_record_issue
            async_sync_ldap_record_issue(self.hass, self.entry, faults)

    async def _close_listener(self):
        server, self.runtime.ldap_server = self.runtime.ldap_server, None
        if server is not None:
            await server.async_close()

    async def async_close(self):
        self._closed = True
        self._revision += 1
        for unsubscribe in (self._directory_unsubscribe, self._account_unsubscribe):
            if unsubscribe is not None:
                unsubscribe()
        self._directory_unsubscribe = self._account_unsubscribe = None
        async with self._lock:
            await self._close_listener()


async def async_setup_phone_services(hass, entry):
    runtime = entry.runtime_data
    if runtime.phone_services is None:
        runtime.phone_services = PhoneServices(hass, entry)
    await runtime.phone_services.async_reconcile(force=True)


async def async_reconcile_phone_services(hass, entry):
    if entry.runtime_data.phone_services is not None:
        await entry.runtime_data.phone_services.async_reconcile()


async def async_close_phone_services(hass):
    runtime = runtime_data(hass)
    if runtime is not None and runtime.phone_services is not None:
        await runtime.phone_services.async_close()
        runtime.phone_services = None
