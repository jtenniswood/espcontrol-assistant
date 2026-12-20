"""Save the panel's native, importable export once per Home Assistant local day."""

import asyncio
import base64
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from io import BytesIO
import json
import logging
import re
from pathlib import Path
from threading import Lock
from weakref import WeakValueDictionary

from aiohttp import ClientError, ClientTimeout, DigestAuthMiddleware
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError, write_utf8_file_atomic
from homeassistant.util.hass_dict import HassKey

from .const import CONF_BACKUP_PASSWORD, CONF_BACKUP_USERNAME
from .device import mac_from_entry, webserver_url
from .native_backup_document import validate_native_backup

_LOGGER = logging.getLogger(__name__)
MAX_EXPORT_BYTES = 8 * 1024 * 1024
KEEP_EXPORTS = 7
DATED_EXPORT_PATTERN = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].json"
CHECKSUM_PATTERN = re.compile(r"[0-9a-f]{64}")
_ARCHIVE_LOCKS: HassKey[WeakValueDictionary[str, Lock]] = HassKey("espcontrol_backup_archive_locks")
_SNAPSHOT_SLOTS: HassKey[asyncio.Semaphore] = HassKey("espcontrol_backup_slots")


class ExportError(ValueError):
    """An export failure safe to describe in the HA log."""


def _integrity_path(path: Path) -> Path:
    return path.parent / "integrity" / path.name


def _read_integrity(path: Path) -> dict[str, int | None] | None:
    try:
        with _integrity_path(path).open("rb") as stream:
            raw = stream.read(1025)
    except FileNotFoundError:
        return None
    try:
        data = json.loads(raw) if len(raw) <= 1024 else None
        checksums = data.get("checksums") if isinstance(data, dict) and data.get("version") == 1 else None
        if isinstance(checksums, dict) and 1 <= len(checksums) <= 2 and all(
            CHECKSUM_PATTERN.fullmatch(digest) and (
                version is None or (type(version) is int and version in (2, 3))
            )
            for digest, version in checksums.items()
        ):
            return checksums
    except (ValueError, RecursionError):
        pass
    raise ExportError("Saved backup checksum record is invalid")


def _backup_digest(path: Path) -> str | None:
    digest = sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(64 * 1024):
            size += len(chunk)
            if size > MAX_EXPORT_BYTES:
                return None
            digest.update(chunk)
    return digest.hexdigest()


def _stage_integrity(path: Path, digest: str, version: int) -> None:
    previous = {}
    try:
        recorded = _read_integrity(path)
    except ExportError:
        recorded = {}
    try:
        old_digest = _backup_digest(path)
    except FileNotFoundError:
        old_digest = None
    if old_digest and old_digest != digest and (recorded is None or old_digest in recorded):
        previous[old_digest] = recorded[old_digest] if recorded is not None else None

    # Keep the current and proposed hashes in an atomically written record so
    # an interrupted replacement can still verify whichever backup reached disk.
    target = _integrity_path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    checksums = {**previous, digest: version}
    write_utf8_file_atomic(
        str(target), json.dumps({"version": 1, "checksums": checksums}), private=True,
    )


def _verify_export(path: Path) -> dict:
    try:
        digest = _backup_digest(path)
    except FileNotFoundError:
        raise ExportError("No saved panel backup for that date") from None
    checksums = _read_integrity(path)
    if checksums is None or (digest in checksums and checksums[digest] is None):
        return {"file": path.name, "status": "unrecorded"}
    if digest not in checksums:
        return {"file": path.name, "status": "mismatch"}
    version = checksums[digest]
    return {
        "file": path.name, "status": "verified", "sha256": digest,
        "format_version": version, "document_version": version - 1,
    }


def _validate_export(content: bytes, mac: str | None) -> int:
    """Check the complete export and release parsed data before writing to disk."""
    data = json.loads(content)
    if not isinstance(data, dict) or data.get("format") != "espcontrol.backup":
        raise ExportError("Unexpected export format")
    version = data.get("version")
    native = data.get("native_config")
    if (
        type(version) is not int or version not in (2, 3)
        or not isinstance(native, dict)
        or not isinstance(data.get("buttons"), list)
        or not isinstance(data.get("settings"), dict)
        or not isinstance(data.get("screen"), dict)
        or not isinstance(data.get("device"), str)
        or not data["device"]
        or native.get("device_profile") != data["device"]
        or native.get("document_version") != version - 1
        or not isinstance(native.get("payload"), str)
    ):
        raise ExportError("Unsupported or incomplete export")
    try:
        payload = base64.b64decode(native["payload"], validate=True)
        validate_native_backup(payload, version - 1, data["device"])
    except ValueError:
        raise ExportError("Invalid native layout document") from None
    identity = data.get("identity")
    if mac and isinstance(identity, dict) and "mac_suffix" in identity:
        if str(identity["mac_suffix"]).lower() != mac.replace(":", "")[-4:].lower():
            raise ExportError("Export belongs to a different panel")
    return version


def _save_export(path: Path, content: bytes, mac: str | None) -> dict:
    """Publish the original bytes only after validating the export."""
    version = _validate_export(content, mac)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = sha256(content).hexdigest()
    _stage_integrity(path, digest, version)
    write_utf8_file_atomic(str(path), content, private=True, mode="wb")
    dated = sorted(path.parent.glob(DATED_EXPORT_PATTERN))
    for old in dated[:-KEEP_EXPORTS]:
        old.unlink(missing_ok=True)
    retained = {entry.name for entry in dated[-KEEP_EXPORTS:]}
    for sidecar in _integrity_path(path).parent.glob(DATED_EXPORT_PATTERN):
        if sidecar.name not in retained:
            sidecar.unlink(missing_ok=True)
    return {"file": path.name, "format_version": version, "sha256": digest}


class PanelBackup:
    """Own the lock, saved snapshots and update signal for one panel."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, host: str, port: int) -> None:
        self.hass = hass
        self.entry = entry
        self.directory = Path(hass.config.path("espcontrol_backups", entry.entry_id))
        self.url = f"{webserver_url(host, port)}/api/v1/backup"
        self.signal = f"espcontrol_backup_{entry.entry_id}"
        self.last_backup: datetime | None = None
        self._lock = asyncio.Lock()
        # Many panels can start a daily backup together after Home Assistant starts.
        self._snapshot_slots = hass.data.setdefault(_SNAPSHOT_SLOTS, asyncio.Semaphore(2))
        # A canceled HA task can leave its executor write running during an entry reload.
        # Keep writes and verification serialized across both runtime instances.
        locks = hass.data.setdefault(_ARCHIVE_LOCKS, WeakValueDictionary())
        self._archive_lock = locks.setdefault(entry.entry_id, Lock())

    def _latest_timestamp(self) -> datetime | None:
        dated = sorted(self.directory.glob(DATED_EXPORT_PATTERN))
        for path in reversed(dated):
            try:
                return datetime.fromtimestamp(path.stat().st_mtime, UTC).replace(microsecond=0)
            except FileNotFoundError:
                continue
        return None

    async def async_refresh(self) -> None:
        """Read recorded time from the most recent successful file on disk."""
        async with self._lock:
            await self._async_refresh()

    async def _async_refresh(self) -> None:
        self.last_backup = await self.hass.async_add_executor_job(self._latest_timestamp)
        async_dispatcher_send(self.hass, self.signal)

    async def async_verify(self, day: date | None = None) -> dict:
        """Compare a saved backup with the checksum recorded at the time of export."""
        async with self._lock:
            return await self.hass.async_add_executor_job(self._verify, day)

    def _verify(self, day: date | None) -> dict:
        with self._archive_lock:
            if day is not None:
                return _verify_export(self.directory / f"{day.isoformat()}.json")
            path = max(self.directory.glob(DATED_EXPORT_PATTERN), default=None)
            if path is None:
                raise ExportError("There are no saved panel backups")
            return _verify_export(path)

    def _publish(self, path: Path, content: bytes) -> dict:
        with self._archive_lock:
            return _save_export(path, content, mac_from_entry(self.entry))

    async def async_snapshot(self, *, force: bool = False) -> dict | None:
        """Download and validate a snapshot before atomically replacing today's file."""
        async with self._lock:
            path = self.directory / f"{dt_util.now().date().isoformat()}.json"
            if not force and await self.hass.async_add_executor_job(path.is_file):
                return None
            async with self._snapshot_slots:
                saved = await self._async_export(path)
            await self._async_refresh()
            return saved

    async def _async_export(self, path: Path) -> dict:
        """Keep the download and its validation within one host-wide slot."""
        username = self.entry.options.get(CONF_BACKUP_USERNAME)
        password = self.entry.options.get(CONF_BACKUP_PASSWORD)
        middleware = (DigestAuthMiddleware(username, password),) if username and password else ()
        async with async_get_clientsession(self.hass).get(
            self.url, timeout=ClientTimeout(total=30), allow_redirects=False,
            middlewares=middleware,
        ) as response:
            if response.status != 200:
                raise ExportError(f"Panel returned HTTP {response.status}")
            with BytesIO() as buffer:
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if buffer.tell() + len(chunk) > MAX_EXPORT_BYTES:
                        raise ExportError("Panel export exceeds size limit")
                    buffer.write(chunk)
                content = buffer.getvalue()
        return await self.hass.async_add_executor_job(self._publish, path, content)

    @callback
    def async_schedule_daily(self) -> None:
        """Try now and hourly until today's snapshot exists."""
        task: asyncio.Task | None = None

        async def run() -> None:
            try:
                await self.async_snapshot()
            except BACKUP_ERRORS as err:
                _LOGGER.warning(
                    "Daily backup for %s failed (%s). Will retry in an hour",
                    self.entry.title, backup_error_reason(err),
                )

        @callback
        def schedule(_now: datetime | None = None) -> None:
            nonlocal task
            if task is None or task.done():
                task = self.entry.async_create_background_task(
                    self.hass, run(), "EspControl daily backup",
                )

        self.entry.async_on_unload(async_track_time_interval(self.hass, schedule, timedelta(hours=1)))
        schedule()


BACKUP_ERRORS = (ClientError, TimeoutError, OSError, ValueError, RecursionError, WriteError)


def backup_error_reason(err: Exception) -> str:
    """Keep raw request and configuration text out of error messages."""
    return str(err) if isinstance(err, ExportError) else type(err).__name__
