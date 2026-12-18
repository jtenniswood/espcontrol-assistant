"""Check saved panel bindings and prepare review links without editing the panel."""

from collections import OrderedDict
from http import HTTPStatus
import json
from urllib.parse import quote

from aiohttp import ClientError, ClientTimeout, DigestAuthMiddleware
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service
import voluptuous as vol

from .const import CONF_BACKUP_PASSWORD, CONF_BACKUP_USERNAME, CONF_DEVICE_ID, DOMAIN
from .device import mac_from_entry, webserver_url

MAX_REFERENCE_BYTES = 2 * 1024 * 1024
RECENT_RENAME_LIMIT = 1024
REPAIRABLE_FIELDS = ("entity", "sensor")


async def _read_references(hass, entry):
    runtime = entry.runtime_data
    url = f"{webserver_url(runtime.host, runtime.web_port)}/api/v1/entity-references"
    username = entry.options.get(CONF_BACKUP_USERNAME)
    password = entry.options.get(CONF_BACKUP_PASSWORD)
    middleware = (DigestAuthMiddleware(username, password),) if username and password else ()
    try:
        async with async_get_clientsession(hass).get(
            url, timeout=ClientTimeout(total=20), allow_redirects=False, middlewares=middleware,
        ) as response:
            if response.status == HTTPStatus.UNAUTHORIZED:
                raise HomeAssistantError(
                    "Enter the panel's web credentials in EspControl Assistant settings"
                )
            if response.status == HTTPStatus.NOT_FOUND:
                raise HomeAssistantError("This firmware does not support checking panel bindings")
            if response.status != HTTPStatus.OK:
                raise HomeAssistantError(f"The panel could not report bindings (HTTP {response.status})")
            content = bytearray()
            async for chunk in response.content.iter_chunked(32768):
                if len(content) + len(chunk) > MAX_REFERENCE_BYTES:
                    raise HomeAssistantError("The panel binding report is too large")
                content.extend(chunk)
        return json.loads(content)
    except (ClientError, TimeoutError, ValueError, RecursionError) as err:
        raise HomeAssistantError("The panel binding report could not be read") from err


def _reference_location(row):
    field = row.get("field")
    if field == "clock_bar":
        item = row.get("clock_item")
        if isinstance(item, str) and 0 < len(item) <= 24:
            return {"field": field, "clock_item": item}
    if field in (*REPAIRABLE_FIELDS, "action_state"):
        fields = ("page", "card", "slot")
        if all(type(row.get(key)) is int and 0 <= row[key] < 65535 for key in fields):
            return {**{key: row[key] for key in fields}, "field": field}
    raise HomeAssistantError("The panel returned an invalid binding location")


def _loaded_panel(hass, device_id):
    device = dr.async_get(hass).async_get(device_id)
    if device is not None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            if (entry.entry_id == device.config_entry_id
                    and (DOMAIN, entry.data[CONF_DEVICE_ID]) in device.identifiers):
                return entry
    raise HomeAssistantError("Choose a configured EspControl panel")


async def _binding_report(hass, entry):
    report = await _read_references(hass, entry)
    if (not isinstance(report, dict) or report.get("version") != 1
            or type(report.get("generation")) is not int
            or not 0 <= report["generation"] <= 0xFFFFFFFF
            or not isinstance(report.get("references"), list)):
        raise HomeAssistantError("The panel returned an unsupported binding report")
    references = []
    paths = report.get("page_paths")
    for row in report["references"]:
        entity_id = row.get("entity_id") if isinstance(row, dict) else None
        if not isinstance(entity_id, str) or not valid_entity_id(entity_id):
            raise HomeAssistantError("The panel returned an invalid entity reference")
        references.append(({**_reference_location(row), "entity_id": entity_id}, row.get("label")))
    return report["generation"], references, paths if isinstance(paths, dict) else {}


def _review_url(entry, generation, location, replacement):
    runtime = entry.runtime_data
    mac = mac_from_entry(entry)
    proposal = {
        "version": 1, "generation": generation, **location, "replacement": replacement,
        "mac_suffix": mac.replace(":", "")[-4:] if mac else None,
    }
    fragment = quote(json.dumps(proposal, separators=(",", ":")), safe="")
    return f"{webserver_url(runtime.host, runtime.web_port)}/#binding-repair={fragment}"


def _same_domain(old, new):
    return old.partition(".")[0] == new.partition(".")[0]


@callback
def async_register_binding_check(hass: HomeAssistant) -> None:
    """Register the report and prepare action, and track verifiable recent renames."""
    renames: OrderedDict[str, str] = OrderedDict()

    @callback
    def record_rename(event):
        data = event.data
        if (old := data.get("old_entity_id")) and (entry := er.async_get(hass).async_get(data["entity_id"])):
            renames[old] = entry.id
            renames.move_to_end(old)
            if len(renames) > RECENT_RENAME_LIMIT:
                renames.popitem(last=False)

    hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, record_rename)

    async def check(call: ServiceCall) -> dict:
        entry = _loaded_panel(hass, call.data["device_id"])
        generation, references, paths = await _binding_report(hass, entry)
        registry = er.async_get(hass)
        issues = []
        for location, label in references:
            entity_id = location["entity_id"]
            registered = registry.async_get(entity_id)
            state = hass.states.get(entity_id)
            if registered is not None and registered.disabled:
                reason = "disabled"
            elif state is None and registered is None:
                reason = "missing"
            elif state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                reason = "unavailable"
            else:
                continue
            issue = {**location, "status": reason}
            saved_label = label if isinstance(label, str) and 0 < len(label) <= 128 else None
            if saved_label:
                issue["label"] = saved_label
            if location["field"] == "clock_bar":
                issue["path"] = " → ".join(("Clock bar", saved_label or location["clock_item"]))
            else:
                folders = paths.get(str(location["page"]))
                if (
                    isinstance(folders, list) and 1 <= len(folders) <= 3
                    and folders[0] == "Home"
                    and all(isinstance(part, str) and 0 < len(part) <= 128 for part in folders)
                ):
                    issue["path"] = " → ".join([*folders, saved_label or f"Card {location['slot']}"])
            if reason == "missing" and (registry_id := renames.get(entity_id)):
                replacement = registry.async_get(registry_id)
                if replacement is not None and not replacement.disabled:
                    issue["suggested_entity_id"] = replacement.entity_id
                    if location["field"] in REPAIRABLE_FIELDS and _same_domain(entity_id, replacement.entity_id):
                        issue["review_url"] = _review_url(entry, generation, location, replacement.entity_id)
            issues.append(issue)
        return {"generation": generation, "checked": len(references), "issues": issues}

    async def prepare(call: ServiceCall) -> dict:
        data = call.data
        entry = _loaded_panel(hass, data["device_id"])
        replacement = data["replacement"]
        old = data["entity_id"]
        if old == replacement or not _same_domain(old, replacement):
            raise HomeAssistantError("Choose a different entity of the same type")
        registered = er.async_get(hass).async_get(replacement)
        if ((registered is not None and registered.disabled)
                or (registered is None and hass.states.get(replacement) is None)):
            raise HomeAssistantError("Choose an existing, enabled replacement entity")
        generation, references, _ = await _binding_report(hass, entry)
        for location, _ in references:
            if (location.get("card") == data["card"]
                    and location["field"] == data["field"] and location["entity_id"] == old):
                return {"review_url": _review_url(entry, generation, location, replacement)}
        raise HomeAssistantError("The saved binding changed. Run Check panel bindings again")

    async_register_admin_service(
        hass, DOMAIN, "check_panel_bindings", check,
        schema=vol.Schema({vol.Required("device_id"): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )
    async_register_admin_service(
        hass, DOMAIN, "prepare_panel_binding_repair", prepare,
        schema=vol.Schema({
            vol.Required("device_id"): cv.string,
            vol.Required("card"): vol.All(vol.Coerce(int), vol.Range(min=1, max=65534)),
            vol.Required("field"): vol.In(REPAIRABLE_FIELDS),
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("replacement"): cv.entity_id,
        }),
        supports_response=SupportsResponse.ONLY,
    )
