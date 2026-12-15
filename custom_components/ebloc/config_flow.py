"""
ConfigFlow și OptionsFlow pentru integrarea E-bloc România.

Utilizatorul introduce email + parolă. Dacă e-bloc.ro cere autentificarea în doi pași, urmează
formularul pentru codul trimis pe email. Apoi se descoperă automat asociațiile și apartamentele.

  - adăugare:         user → (two_factor) → intrarea nouă
  - reautentificare:  reauth_confirm → (two_factor) → sesiunea nouă, aceeași intrare
  - reconfigurare:    reconfigure (OptionsFlow) → (two_factor) → datele noi, aceeași intrare

OptionsFlow permite și activarea licenței.
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers import selector

from .api import CREDENTIAL_FAILURES, EblocApiClient, describe_result
from .const import (
    CONF_CODE,
    CONF_EMAIL,
    CONF_LICENSE_KEY,
    CONF_PASSWORD,
    CONF_RESEND,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    LICENSE_DATA_KEY,
    LICENSE_PURCHASE_URL,
    MAX_UPDATE_INTERVAL,
    MIN_UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)


_INTERVAL = vol.All(int, vol.Range(min=MIN_UPDATE_INTERVAL, max=MAX_UPDATE_INTERVAL))


def _async_update_entry(
    hass: HomeAssistant, entry: ConfigEntry, data: dict[str, Any], title: str, unique_id: str
) -> None:
    """Salvează datele noi ale contului și reîncarcă intrarea o singură dată.

    Listener-ul intrării reîncarcă integrarea doar dacă rulează și dacă s-a schimbat altceva
    decât sesiunea (vezi _config_signature); în celelalte cazuri reîncărcarea se cere aici.
    """
    from . import _config_signature

    inainte = _config_signature(entry)
    hass.config_entries.async_update_entry(entry, data=data, title=title, unique_id=unique_id)
    if entry.state is not ConfigEntryState.LOADED or _config_signature(entry) == inainte:
        hass.config_entries.async_schedule_reload(entry.entry_id)


# ------------------------------------------------------------------
# Autentificarea, comună tuturor fluxurilor
# ------------------------------------------------------------------


class _LoginFlow:
    """Email + parolă → (codul trimis pe email) → asociații și apartamente.

    Fiecare flux pornește cu _async_login() și încheie în _async_finish().
    """

    hass: HomeAssistant
    _api: EblocApiClient
    _email: str = ""
    _password: str = ""
    _update_interval: int = DEFAULT_UPDATE_INTERVAL
    # ID-ul contului deja configurat: identificatorii entităților depind de el
    _id_user: int | None = None

    async def _async_finish(self) -> ConfigFlowResult:
        """Contul a fost citit: creează sau actualizează intrarea."""
        raise NotImplementedError

    async def _async_login(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Autentificare. None = a eșuat, iar motivul e în `errors`."""
        self._api = EblocApiClient(async_get_clientsession(self.hass), self._email, self._password)
        self._api.inject_session({"id_user": self._id_user})
        if await self._api.async_login():
            return await self._async_discover(errors)
        if self._api.login_result == "ok_2fa":
            return await self.async_step_two_factor()
        errors["base"] = "auth_failed" if self._api.login_result in CREDENTIAL_FAILURES else "cannot_connect"
        _LOGGER.warning("%s.", self._api.last_error)
        return None

    async def _async_discover(self, errors: dict[str, str]) -> ConfigFlowResult | None:
        """Asociațiile și apartamentele contului autentificat."""
        if not await self._api.async_autodiscover():
            # Motivul e deja în log (api.async_autodiscover)
            errors["base"] = "autodiscover_failed"
            return None
        if not self._api.get_all_apartments():
            errors["base"] = "no_apartments"
            _LOGGER.warning("Autentificarea a reușit, dar contul nu are niciun apartament disponibil.")
            return None
        return await self._async_finish()

    async def async_step_two_factor(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Codul de verificare trimis de e-bloc.ro pe email."""
        errors: dict[str, str] = {}

        if user_input is not None:
            code = "".join(user_input.get(CONF_CODE, "").split())
            if self._api.is_authenticated:
                # Codul a fost deja acceptat; a eșuat doar citirea contului
                if result := await self._async_discover(errors):
                    return result
            elif user_input.get(CONF_RESEND):
                # e-bloc.ro trimite un cod nou la fiecare autentificare
                if await self._api.async_login():
                    if result := await self._async_discover(errors):
                        return result
                elif self._api.login_result != "ok_2fa":
                    errors["base"] = "cannot_connect"
                    _LOGGER.warning("Codul nu a fost retrimis: %s.", self._api.last_error)
            elif not code:
                errors[CONF_CODE] = "code_empty"
            else:
                raspuns = await self._api.async_verify_code(code)
                if raspuns.get("result") == "ok":
                    if result := await self._async_discover(errors):
                        return result
                elif raspuns.get("result") in ("nok", "nologin"):
                    errors[CONF_CODE] = "code_invalid"
                else:
                    errors["base"] = "cannot_connect"
                    _LOGGER.warning("Codul nu a putut fi verificat: %s.", describe_result(raspuns))

        return self.async_show_form(
            step_id="two_factor",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_CODE): selector.TextSelector(
                        selector.TextSelectorConfig(autocomplete="one-time-code")
                    ),
                    vol.Optional(CONF_RESEND, default=False): selector.BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={"email": self._email},
        )

    def _entry_data(self) -> dict[str, Any]:
        """Datele intrării: contul, sesiunea și ce s-a descoperit."""
        return {
            CONF_EMAIL: self._email,
            CONF_PASSWORD: self._password,
            CONF_UPDATE_INTERVAL: self._update_interval,
            "session_data": self._api.export_session(),
            "associations": [
                {"id": a.get("id"), "nume": a.get("nume", "")} for a in self._api.associations
            ],
            "apartments": {str(k): v for k, v in self._api.apartments.items()},
            "access_rights": self._api.access_rights,
            "home_ap_data": {str(k): v for k, v in self._api.home_ap_data.items()},
        }


# ------------------------------------------------------------------
# ConfigFlow
# ------------------------------------------------------------------


class EblocConfigFlow(_LoginFlow, config_entries.ConfigFlow, domain=DOMAIN):
    """Adăugarea contului și reautentificarea."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pasul 1: Autentificare (email + parolă)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._email = user_input[CONF_EMAIL]
            self._password = user_input[CONF_PASSWORD]
            self._update_interval = user_input.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)

            await self.async_set_unique_id(self._email.lower())
            self._abort_if_unique_id_configured()

            if result := await self._async_login(errors):
                return result

        schema = vol.Schema(
            {
                vol.Required(CONF_EMAIL): str,
                vol.Required(CONF_PASSWORD): str,
                vol.Optional(CONF_UPDATE_INTERVAL, default=DEFAULT_UPDATE_INTERVAL): _INTERVAL,
            }
        )

        return self.async_show_form(
            step_id="user", data_schema=schema, errors=errors
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Sesiunea a expirat sau e-bloc.ro a respins parola."""
        self._email = entry_data[CONF_EMAIL]
        self._update_interval = entry_data.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        self._id_user = (entry_data.get("session_data") or {}).get("id_user")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Autentificare nouă la același cont. Parola se completează doar dacă s-a schimbat."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._password = user_input.get(CONF_PASSWORD) or self._get_reauth_entry().data[CONF_PASSWORD]
            if result := await self._async_login(errors):
                return result

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD, autocomplete="current-password"
                        )
                    )
                }
            ),
            errors=errors,
            description_placeholders={"email": self._email},
        )

    async def _async_finish(self) -> ConfigFlowResult:
        if self.source != config_entries.SOURCE_REAUTH:
            return self.async_create_entry(title=f"E-bloc ({self._email})", data=self._entry_data())
        entry = self._get_reauth_entry()
        _async_update_entry(
            self.hass, entry, {**entry.data, **self._entry_data()}, entry.title, entry.unique_id
        )
        return self.async_abort(reason="reauth_successful")

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> EblocOptionsFlow:
        """Returnează options flow-ul."""
        return EblocOptionsFlow()


# ------------------------------------------------------------------
# OptionsFlow
# ------------------------------------------------------------------


# ── Textele licenței: aceleași în toate integrările hubinteligent (standardizate pe 12.11.2026) ──

_TIP_LICENTA = {
    # Tipurile emise de WebAPI (LICENSE_DURATION)
    "perpetual": ("permanentă", "permanent"),
    "annual": ("anuală", "annual"),
    "semi_annual": ("semestrială", "semi-annual"),
    "monthly": ("lunară", "monthly"),
}


def _tip_licenta(tip: str | None, is_ro: bool) -> str:
    """Eticheta tipului de licență primit de la server."""
    if not tip:
        return "necunoscut" if is_ro else "unknown"
    ro, en = _TIP_LICENTA.get(tip, (tip, tip))
    return ro if is_ro else en


def _zile_ramase(zile: int, is_ro: bool) -> str:
    """„o zi rămasă”, „5 zile rămase”, „20 de zile rămase” — „1 day left”, „5 days left”."""
    if zile <= 0:
        return "ultima zi" if is_ro else "last day"
    if not is_ro:
        return "1 day left" if zile == 1 else f"{zile} days left"
    if zile == 1:
        return "o zi rămasă"
    return f"{zile} {'de ' if zile % 100 >= 20 or zile % 100 == 0 else ''}zile rămase"


def _status_licenta(mgr, is_ro: bool) -> str:
    """Starea licenței, afișată la pasul „Licență”, deasupra câmpului „Cheie de licență”."""
    from homeassistant.util import dt as dt_util

    def data(moment: float) -> str:
        return dt_util.as_local(dt_util.utc_from_timestamp(moment)).strftime("%d.%m.%Y")

    obtine = f"🛒 {'Obține o licență' if is_ro else 'Get a license'}: {LICENSE_PURCHASE_URL}"
    if mgr.status == "licensed":
        linii = [f"✅ {'Licență activă' if is_ro else 'Active license'} ({_tip_licenta(mgr.license_type, is_ro)})"]
        if mgr.license_key_masked:
            linii[0] += f" — {mgr.license_key_masked}"
        if mgr.activated_at:
            linii.append(f"{'Activată la' if is_ro else 'Activated on'}: {data(mgr.activated_at)}")
        if mgr.license_expires_at:
            linii.append(f"📅 {'Expiră la' if is_ro else 'Expires on'}: {data(mgr.license_expires_at)}")
        else:
            linii.append("Valabilitate: nelimitată" if is_ro else "Validity: unlimited")
        return "\n".join(linii)
    if mgr.status == "trial":
        perioada = "Perioadă de test" if is_ro else "Free trial"
        return "\n".join([f"⏳ {perioada}: {_zile_ramase(mgr.trial_days_remaining, is_ro)}", "", obtine])
    if mgr.status == "expired" and mgr.has_license:
        linii = ["❌ Licență expirată" if is_ro else "❌ License expired"]
        if mgr.license_expires_at:
            linii.append(f"{'Expirată la' if is_ro else 'Expired on'}: {data(mgr.license_expires_at)}")
        return "\n".join([*linii, "", obtine])
    if mgr.status == "expired":
        return "\n".join(["❌ Perioada de test s-a încheiat" if is_ro else "❌ The free trial has ended", "", obtine])
    stare = "❌ Fără licență: senzorii nu se actualizează." if is_ro else "❌ No license: sensors do not update."
    return "\n".join([stare, "", obtine])


class EblocOptionsFlow(_LoginFlow, config_entries.OptionsFlow):
    """OptionsFlow — licență + reconfigurare."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Meniu principal."""
        return self.async_show_menu(
            step_id="init",
            menu_options=["reconfigure", "licenta"],
        )

    async def async_step_licenta(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Formular activare licență."""
        from .license import LicenseManager

        errors: dict[str, str] = {}
        description_placeholders: dict[str, str] = {}
        is_ro = self.hass.config.language == "ro"

        mgr: LicenseManager | None = self.hass.data.get(DOMAIN, {}).get(
            LICENSE_DATA_KEY
        )
        if mgr is None:
            mgr = LicenseManager(self.hass)
            await mgr.async_load()

        description_placeholders["license_status"] = _status_licenta(mgr, is_ro)

        if user_input is not None:
            cheie = user_input.get(CONF_LICENSE_KEY, "").strip()

            if not cheie:
                errors["base"] = "license_key_empty"
            elif len(cheie) < 10:
                errors["base"] = "license_key_invalid"
            else:
                result = await mgr.async_activate(cheie)

                if result.get("success"):
                    from homeassistant.components import persistent_notification

                    persistent_notification.async_create(
                        self.hass,
                        f"Licența E-bloc România este activă ({_tip_licenta(mgr.license_type, True)}).",
                        title="Licență activată",
                        notification_id="ebloc_license_activated",
                    )
                    return self.async_create_entry(
                        data=self.config_entry.options
                    )

                api_error = result.get("error", "unknown_error")
                # Codurile WebAPI /activate + erorile locale ale clientului
                error_map = {
                    "invalid_key": "license_key_invalid",
                    "already_used": "license_already_used",
                    "expired_key": "license_key_expired",
                    "fingerprint_mismatch": "license_fingerprint_mismatch",
                    "network_error": "license_network_error",
                    "http_502": "license_network_error",
                    "http_503": "license_network_error",
                    "http_504": "license_network_error",
                }
                errors["base"] = error_map.get(api_error, "license_server_error")

        schema = vol.Schema(
            {
                vol.Optional(CONF_LICENSE_KEY): selector.TextSelector(
                    selector.TextSelectorConfig(
                        type=selector.TextSelectorType.TEXT,
                        suffix="EBLC-XXXX-XXXX-XXXX-XXXX",
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="licenta",
            data_schema=schema,
            errors=errors,
            description_placeholders=description_placeholders,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reconfigurare credențiale."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._email = user_input[CONF_EMAIL]
            self._password = user_input[CONF_PASSWORD]
            self._update_interval = user_input.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)

            current = self.config_entry.data
            same_account = self._email.lower() == current.get(CONF_EMAIL, "").lower()
            self._id_user = (current.get("session_data") or {}).get("id_user") if same_account else None

            conflict = any(
                e.entry_id != self.config_entry.entry_id and e.unique_id == self._email.lower()
                for e in self.hass.config_entries.async_entries(DOMAIN)
            )
            if conflict:
                errors["base"] = "already_configured"
            elif result := await self._async_login(errors):
                return result

        current = self.config_entry.data

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_EMAIL, default=current.get(CONF_EMAIL, "")
                ): str,
                vol.Required(
                    CONF_PASSWORD, default=current.get(CONF_PASSWORD, "")
                ): str,
                vol.Optional(
                    CONF_UPDATE_INTERVAL,
                    default=current.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
                ): _INTERVAL,
            }
        )

        return self.async_show_form(
            step_id="reconfigure", data_schema=schema, errors=errors
        )

    async def _async_finish(self) -> ConfigFlowResult:
        _async_update_entry(
            self.hass,
            self.config_entry,
            {**self.config_entry.data, **self._entry_data()},
            f"E-bloc ({self._email})",
            self._email.lower(),
        )
        return self.async_create_entry(data=dict(self.config_entry.options))
