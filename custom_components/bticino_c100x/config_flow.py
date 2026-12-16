"""Config, reauth and options flows (spec 05 §1-§2)."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers import selector as sel
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import auth
from .api import ApiError, LegrandApi, Topology, build_topology, plant_labels
from .const import DOMAIN
from .const import AUDIO_GAIN_MAX, AUDIO_GAIN_MIN, DEFAULT_AUDIO_GAIN_DB, CONF_AUDIO_GAIN_DB
from .const import CONF_ACCESS_TOKEN, CONF_REFRESH_TOKEN, CONF_TOKEN_EXPIRES_AT
from .const import CONF_GATEWAY_ID, CONF_HOME_ID, CONF_LOCK_IDS
from .const import CONF_TURN_API_TOKEN, CONF_TURN_KEY_ID

_LOGGER = logging.getLogger(__name__)

_SECRET = sel.TextSelector(sel.TextSelectorConfig(type=sel.TextSelectorType.PASSWORD))


def _lock_choices(topology: Topology) -> list[sel.SelectOptionDict]:
    return [
        sel.SelectOptionDict(value=m.module_id, label=m.name or f"Door release {i}")
        for i, m in enumerate(topology.locks, start=1)
    ]


def _multi(options: list[sel.SelectOptionDict]) -> sel.SelectSelector:
    return sel.SelectSelector(sel.SelectSelectorConfig(options=options, multiple=True))


def _turn_pair(data: Mapping[str, Any]) -> tuple[str, str]:
    return (
        str(data.get(CONF_TURN_KEY_ID) or "").strip(),
        str(data.get(CONF_TURN_API_TOKEN) or "").strip(),
    )


def _token_fields(tokens: auth.TokenSet) -> dict[str, Any]:
    return {
        CONF_ACCESS_TOKEN: tokens.access_token,
        CONF_REFRESH_TOKEN: tokens.refresh_token,
        CONF_TOKEN_EXPIRES_AT: tokens.expires_at,
    }


class C100xConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._username = ""
        self._password = ""
        self._tokens: auth.TokenSet | None = None
        self._plants: list[dict[str, Any]] = []
        self._home_id = ""
        self._home_name = ""
        self._topology: Topology | None = None
        self._lock_ids: list[str] = []

    def _api(self) -> LegrandApi:
        tokens = self._tokens

        async def _token() -> str:
            assert tokens is not None
            return tokens.access_token

        return LegrandApi(async_get_clientsession(self.hass), _token)

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._username = user_input[CONF_USERNAME].strip()
            self._password = user_input[CONF_PASSWORD]
            await self.async_set_unique_id(self._username.lower())
            self._abort_if_unique_id_configured()
            try:
                self._tokens = await auth.login(self._username, self._password)
                self._plants = await self._api().plants()
            except auth.AuthError as err:
                _LOGGER.warning("Sign-in failed during setup: %s", err.reason_code)
                errors["base"] = "invalid_auth" if err.is_invalid_credentials else "cannot_connect"
            except ApiError as err:
                _LOGGER.warning("Could not list installations: %s", err.reason)
                errors["base"] = "cannot_connect"
            else:
                if not self._plants:
                    return self.async_abort(reason="no_homes")
                if len(self._plants) == 1:
                    return await self._select_home(str(self._plants[0].get("id")))
                return await self.async_step_home()
        schema = vol.Schema(
            {
                vol.Required(CONF_USERNAME, default=self._username): str,
                vol.Required(CONF_PASSWORD): _SECRET,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def _select_home(self, home_id: str) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders: dict[str, str] = {}
        try:
            topology = build_topology(await self._api().modules(home_id))
        except ApiError as err:
            errors["base"] = "installation_data_invalid"
            placeholders = {
                "http_status": str(err.status if err.status is not None else "-"),
                "reason_code": err.reason,
                "body_kind": err.body_kind,
            }
        else:
            if not topology.usable:
                errors["base"] = "unsupported_installation"
            else:
                self._home_id = home_id
                self._home_name = next(
                    (str(p.get("name") or "") for p in self._plants if str(p.get("id")) == home_id),
                    "",
                ) or "BTicino C100X"
                self._topology = topology
                return await self.async_step_locks()
        return self._home_form(errors, placeholders)

    def _home_form(
        self, errors: dict[str, str], placeholders: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        labels = plant_labels(self._plants)
        options = [sel.SelectOptionDict(value=pid, label=label) for pid, label in labels.items()]
        schema = vol.Schema(
            {vol.Required(CONF_HOME_ID): sel.SelectSelector(sel.SelectSelectorConfig(options=options))}
        )
        return self.async_show_form(
            step_id="home",
            data_schema=schema,
            errors=errors,
            description_placeholders=placeholders
            or {"http_status": "", "reason_code": "", "body_kind": ""},
        )

    async def async_step_home(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return await self._select_home(user_input[CONF_HOME_ID])
        return self._home_form({})

    async def async_step_locks(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        assert self._topology is not None
        errors: dict[str, str] = {}
        choices = _lock_choices(self._topology)
        if user_input is not None:
            picked = [lock for lock in user_input.get(CONF_LOCK_IDS) or []
                      if lock in {c["value"] for c in choices}]
            if not picked:
                errors["base"] = "select_lock"
            else:
                self._lock_ids = picked
                return await self.async_step_turn()
        schema = vol.Schema(
            {
                vol.Optional(CONF_LOCK_IDS, default=[c["value"] for c in choices]): _multi(choices),
            }
        )
        return self.async_show_form(step_id="locks", data_schema=schema, errors=errors)

    async def async_step_turn(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            key_id, token = _turn_pair(user_input)
            if bool(key_id) != bool(token):
                errors["base"] = "incomplete_turn"
            else:
                assert self._topology is not None and self._tokens is not None
                options: dict[str, Any] = {}
                if key_id:
                    options = {CONF_TURN_KEY_ID: key_id, CONF_TURN_API_TOKEN: token}
                return self.async_create_entry(
                    title=self._home_name,
                    data={
                        CONF_USERNAME: self._username,
                        CONF_PASSWORD: self._password,
                        CONF_HOME_ID: self._home_id,
                        CONF_GATEWAY_ID: self._topology.gateway_id,
                        CONF_LOCK_IDS: self._lock_ids,
                        **_token_fields(self._tokens),
                    },
                    options=options,
                )
        schema = vol.Schema(
            {
                vol.Optional(CONF_TURN_KEY_ID): str,
                vol.Optional(CONF_TURN_API_TOKEN): _SECRET,
            }
        )
        return self.async_show_form(step_id="turn", data_schema=schema, errors=errors)

    # ------------------------------------------------------------- reauth --
    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        self._username = str(entry_data.get(CONF_USERNAME) or "")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            entry = self._get_reauth_entry()
            try:
                tokens = await auth.login(entry.data[CONF_USERNAME], user_input[CONF_PASSWORD])
            except auth.AuthError as err:
                errors["base"] = "invalid_auth" if err.is_invalid_credentials else "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_PASSWORD: user_input[CONF_PASSWORD], **_token_fields(tokens)},
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): _SECRET}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return C100xOptionsFlow()


class C100xOptionsFlow(OptionsFlow):
    """Lock selection, audio gain and TURN keys; saving reloads the entry."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        hub = getattr(entry, "runtime_data", None)
        topology: Topology | None = None
        try:
            if hub is not None and hub.api is not None:
                topology = build_topology(await hub.api.modules(entry.data[CONF_HOME_ID]))
        except (ApiError, auth.AuthError):
            topology = None
        if topology is None:
            return self.async_abort(reason="cannot_connect")
        choices = _lock_choices(topology)
        valid = {c["value"] for c in choices}
        errors: dict[str, str] = {}
        current = entry.options
        if user_input is not None:
            picked = [lock for lock in user_input.get(CONF_LOCK_IDS) or [] if lock in valid]
            key_id, token = _turn_pair(user_input)
            stored_key, stored_token = _turn_pair(current)
            if key_id and not token:
                token = stored_token  # blank token keeps the stored one
            if not picked:
                errors["base"] = "select_lock"
            elif bool(key_id) != bool(token):
                errors["base"] = "incomplete_turn"
            else:
                options: dict[str, Any] = {
                    CONF_LOCK_IDS: picked,
                    CONF_AUDIO_GAIN_DB: int(user_input.get(CONF_AUDIO_GAIN_DB, DEFAULT_AUDIO_GAIN_DB)),
                }
                if key_id:
                    options[CONF_TURN_KEY_ID] = key_id
                    options[CONF_TURN_API_TOKEN] = token
                return self.async_create_entry(data=options)
        selected = [lock for lock in current.get(CONF_LOCK_IDS, entry.data.get(CONF_LOCK_IDS, []))
                    if lock in valid] or [c["value"] for c in choices]
        schema = vol.Schema(
            {
                vol.Optional(CONF_LOCK_IDS, default=selected): _multi(choices),
                vol.Required(
                    CONF_AUDIO_GAIN_DB,
                    default=current.get(CONF_AUDIO_GAIN_DB, DEFAULT_AUDIO_GAIN_DB),
                ): sel.NumberSelector(
                        sel.NumberSelectorConfig(
                            min=AUDIO_GAIN_MIN, max=AUDIO_GAIN_MAX, step=1,
                            mode=sel.NumberSelectorMode.SLIDER, unit_of_measurement="dB",
                        )
                ),
                vol.Optional(
                    CONF_TURN_KEY_ID,
                    description={"suggested_value": current.get(CONF_TURN_KEY_ID, "")},
                ): str,
                vol.Optional(CONF_TURN_API_TOKEN): _SECRET,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
