"""Exercise panel exports through HA options, timers and a real HTTP client."""

import asyncio
from base64 import b64decode, b64encode
from datetime import timedelta
from hashlib import md5, sha256
import json
from struct import pack_into, unpack_from
from threading import Event
from urllib.request import parse_http_list, parse_keqv_list

from aiohttp import web
import pytest
from homeassistant.util import dt as dt_util
from tests.ha_helpers import async_fire_time_changed
from test_lifecycle import panel_entry

from custom_components.espcontrol import backup

# Same saved layout encoded with the firmware editor's flat and graph encoders.
PAYLOADS = {
    2: "RVBDRgEAEAA4AAAAAwAAAAELAGVzcDMyLXA0LTg2AhYAAWxpZ2h0LmtpdGNoZW47S2l0Y2hlbgQOAAxidXR0b25fb3JkZXIx",
    3: "RVBDRgIAEACJAAAACgAAAAELAGVzcDMyLXA0LTg2AgMAAQAxAg8AAgBsaWdodC5raXRjaGVuAgkAAwBLaXRjaGVuAhcABABsaWdodC5raXRjaGVuO0tpdGNoZW4CDgAFAGJ1dHRvbl9vcmRlcgMEAAEAAgAECQAAAP////8BAAAFDwABAAAAAQADAAEBAAMABAAHBAAFAAEA",
}


def export(version):
    return json.dumps({
        "format": "espcontrol.backup", "version": version, "device": "esp32-p4-86",
        "identity": {"mac_suffix": "eeff"}, "settings": {}, "screen": {},
        "buttons": [{"entity": "light.kitchen", "label": "Kitchen"}], "subpages": {},
        "native_config": {"device_profile": "esp32-p4-86", "document_version": version - 1,
                          "payload": PAYLOADS[version]},
    }).encode()


@pytest.mark.parametrize("version", [2, 3])
def test_native_export_keeps_exact_bytes_and_rotates_only_this_panel(tmp_path, version):
    directory = tmp_path / "panel"
    raw = export(version)
    for day in range(1, 10):
        backup._save_export(directory / f"2026-12-{day:02}.json", raw, None)
    paths = sorted(directory.glob("*.json"))
    assert [path.name for path in paths] == [f"2026-12-{day:02}.json" for day in range(3, 10)]
    assert paths[-1].read_bytes() == raw
    assert paths[-1].stat().st_mode & 0o077 == 0
    sidecars = sorted((directory / "integrity").iterdir())
    assert [path.name for path in sidecars] == [path.name for path in paths]
    assert sidecars[-1].stat().st_mode & 0o077 == 0
    assert backup._verify_export(paths[-1]) == {
        "file": paths[-1].name, "status": "verified", "sha256": sha256(raw).hexdigest(),
        "format_version": version, "document_version": version - 1,
    }
    for bad in (b"{}", raw[:-10], raw.replace(b"RVBD", b"AAAA"), raw.replace(b"eeff", b"dead")):
        with pytest.raises(ValueError):
            backup._save_export(paths[-1], bad, "aa:bb:cc:dd:ee:ff")
        assert paths[-1].read_bytes() == raw


@pytest.mark.parametrize(("version", "fault"), [
    (2, "profile"), (3, "profile"), (2, "record_count"), (3, "record_count"),
    (2, "record_length"), (3, "record_length"), (2, "utf8"), (3, "utf8"),
    (2, "duplicate_slot"), (3, "dangling_reference"), (3, "wrong_root"),
])
def test_complete_but_invalid_native_document_preserves_last_good_copy(tmp_path, version, fault):
    path = tmp_path / "2026-12-01.json"
    original = export(version)
    backup._save_export(path, original, None)
    record = json.loads(original)
    native = record["native_config"]
    payload = bytearray(b64decode(native["payload"]))
    offset = 16
    if fault == "profile":
        payload[offset + 3] = ord("x")
    elif fault == "utf8":
        payload[offset + 3] = 0xFF
    elif fault == "record_count":
        pack_into("<H", payload, 12, unpack_from("<H", payload, 12)[0] + 1)
    elif fault == "record_length":
        pack_into("<H", payload, offset + 1, len(payload))
    elif fault == "duplicate_slot":
        offset += 3 + unpack_from("<H", payload, offset + 1)[0]
        end = offset + 3 + unpack_from("<H", payload, offset + 1)[0]
        payload.extend(payload[offset:end])
        pack_into("<I", payload, 8, len(payload) - 16)
        pack_into("<H", payload, 12, unpack_from("<H", payload, 12)[0] + 1)
    else:
        target_kind = 3 if fault == "dangling_reference" else 4
        while payload[offset] != target_kind:
            offset += 3 + unpack_from("<H", payload, offset + 1)[0]
        pack_into("<H", payload, offset + 5, 0xFFFE if fault == "dangling_reference" else 0)
    native["payload"] = b64encode(payload).decode()
    damaged = json.dumps(record).encode()

    with pytest.raises(backup.ExportError, match="Invalid native layout document"):
        backup._save_export(path, damaged, None)
    assert path.read_bytes() == original
    assert backup._verify_export(path)["sha256"] == sha256(original).hexdigest()


def test_checksum_survives_interrupted_same_day_replacement(tmp_path, monkeypatch):
    path = tmp_path / "2026-12-01.json"
    original, replacement = export(2), export(3)
    path.write_bytes(original)
    assert backup._verify_export(path) == {"file": path.name, "status": "unrecorded"}

    backup._save_export(path, original, None)
    write = backup.write_utf8_file_atomic

    def interrupted(filename, content, **kwargs):
        if filename == str(path):
            raise backup.WriteError("Simulated disk full after checksum staging")
        write(filename, content, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(backup, "write_utf8_file_atomic", interrupted)
        with pytest.raises(backup.WriteError):
            backup._save_export(path, replacement, None)
    assert path.read_bytes() == original
    assert backup._verify_export(path)["sha256"] == sha256(original).hexdigest()
    backup._save_export(path, replacement, None)
    assert backup._verify_export(path)["document_version"] == 2
    path.write_bytes(replacement + b" ")
    assert backup._verify_export(path) == {"file": path.name, "status": "mismatch"}


async def test_reloaded_backup_waits_for_cancelled_executors_archive_write(
    hass, tmp_path, monkeypatch,
):
    hass.config.config_dir = str(tmp_path)
    entry = panel_entry(hass)
    original = backup.PanelBackup(hass, entry, "192.0.2.10", 80)
    reloaded = backup.PanelBackup(hass, entry, "192.0.2.10", 80)
    path = original.directory / "2026-12-01.json"
    old, new = export(2), export(3)
    staged = asyncio.Event()
    ready = Event()
    writes = []
    loop = asyncio.get_running_loop()
    write = backup.write_utf8_file_atomic

    def interrupted(filename, content, **kwargs):
        if filename == str(path):
            if content == old:
                loop.call_soon_threadsafe(staged.set)
                assert ready.wait(5)
            writes.append(content)
        write(filename, content, **kwargs)

    monkeypatch.setattr(backup, "write_utf8_file_atomic", interrupted)

    async def publish_old():
        await hass.async_add_executor_job(original._publish, path, old)

    previous = asyncio.create_task(publish_old())
    try:
        await asyncio.wait_for(staged.wait(), 5)
        previous.cancel()
        with pytest.raises(asyncio.CancelledError):
            await previous
        # The original disk write is still paused after staging the checksum.
        assert not reloaded._archive_lock.acquire(blocking=False)
        replacement = hass.async_add_executor_job(reloaded._publish, path, new)
    finally:
        ready.set()
    await replacement
    assert writes == [old, new]
    assert path.read_bytes() == new
    assert (await reloaded.async_verify())["sha256"] == sha256(new).hexdigest()


async def test_backup_concurrency_is_shared_across_panels(hass, tmp_path, monkeypatch):
    hass.config.config_dir = str(tmp_path)
    panels = [
        backup.PanelBackup(hass, panel_entry(hass), f"192.0.2.{i}", 80)
        for i in range(1, 5)
    ]
    started = []
    both_running = asyncio.Event()
    resume = asyncio.Event()

    async def export_panel(self, path):
        started.append(self.url)
        if len(started) == 2:
            both_running.set()
        await resume.wait()
        return {"file": path.name}

    monkeypatch.setattr(backup.PanelBackup, "_async_export", export_panel)
    tasks = [asyncio.create_task(panel.async_snapshot(force=True)) for panel in panels]
    try:
        await asyncio.wait_for(both_running.wait(), timeout=5)
        assert len(started) == 2
    finally:
        resume.set()
        await asyncio.gather(*tasks)
    assert len(set(started)) == len(panels)


async def test_schedule_recovery_restart_and_disable(hass, tmp_path, freezer, socket_enabled, aiohttp_server):
    calls = []
    raw = export(3)
    status = 503

    async def respond(request):
        calls.append(request)
        return web.Response(body=raw if status == 200 else b"", status=status)

    app = web.Application()
    app.router.add_get("/api/v1/backup", respond)
    server = await aiohttp_server(app)
    hass.config.config_dir = str(tmp_path)
    entry = panel_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert not calls
    freezer.move_to("2026-12-01 12:00:00+00:00")
    options = {"host": "127.0.0.1", "web_port": server.port, "daily_backups": True}
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], options)
    await hass.async_block_till_done(wait_background_tasks=True)
    directory = tmp_path / "espcontrol_backups" / entry.entry_id
    assert len(calls) == 1 and not directory.exists()

    async def advance(hours):
        freezer.tick(timedelta(hours=hours))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)

    status = 200
    await advance(1)
    assert (directory / "2026-12-01.json").read_bytes() == raw
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await advance(1)
    assert len(calls) == 2
    await advance(24)
    assert (directory / "2026-12-02.json").read_bytes() == raw
    options["daily_backups"] = False
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(flow["flow_id"], options)
    await hass.async_block_till_done()
    await advance(24)
    assert len(calls) == 3


async def test_digest_backup_and_credentials_flow(hass, tmp_path, socket_enabled, aiohttp_server):
    headers = []
    async def protected(request):
        auth = request.headers.get("Authorization", "")
        headers.append(auth)
        if not auth:
            return web.Response(status=401, headers={"WWW-Authenticate":
                'Digest realm="panel", nonce="abcd", algorithm=MD5, qop="auth", opaque="ef"'})
        assert auth.startswith("Digest ")
        fields = parse_keqv_list(parse_http_list(auth.removeprefix("Digest ")))
        def digest(text):
            return md5(text.encode(), usedforsecurity=False).hexdigest()
        ha1 = digest("owner:panel:secret")
        ha2 = digest("GET:/api/v1/backup")
        expected = digest(f"{ha1}:abcd:{fields['nc']}:{fields['cnonce']}:auth:{ha2}")
        if fields["username"] != "owner" or fields["response"] != expected:
            return web.Response(status=401)
        return web.Response(body=export(2))

    app = web.Application()
    app.router.add_get("/api/v1/backup", protected)
    server = await aiohttp_server(app)
    hass.config.config_dir = str(tmp_path)
    entry = panel_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    values = {"host": "127.0.0.1", "web_port": server.port,
              "daily_backups": True, "backup_username": "owner"}
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], values)
    assert result["errors"] == {"backup_password": "missing_password"}
    await hass.config_entries.options.async_configure(result["flow_id"], {**values, "backup_password": "secret"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(headers) == 2
    files = list((tmp_path / "espcontrol_backups" / entry.entry_id).glob("*.json"))
    assert len(files) == 1 and files[0].read_bytes() == export(2)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert "secret" not in str(flow["data_schema"].schema)
    await hass.config_entries.options.async_configure(flow["flow_id"], values)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options["backup_password"] == "secret"


@pytest.mark.parametrize("failure", ["redirect", "oversized", "incomplete", "disconnect"])
async def test_failed_fetch_preserves_prior_backup(
    hass, tmp_path, socket_enabled, aiohttp_server, monkeypatch, failure
):
    requests = []
    raw = export(2)

    async def respond(request):
        requests.append(request.path)
        if failure == "redirect":
            raise web.HTTPFound("/elsewhere")
        if failure == "oversized":
            return web.Response(body=raw + b" ")
        if failure == "disconnect":
            response = web.StreamResponse(headers={"Content-Length": str(len(raw))})
            await response.prepare(request)
            await response.write(raw[:-1])
            request.transport.close()
            return response
        return web.Response(body=raw[:-1])

    app = web.Application()
    app.router.add_get("/{path:.*}", respond)
    server = await aiohttp_server(app)
    monkeypatch.setattr(backup, "MAX_EXPORT_BYTES", len(raw))
    hass.config.config_dir = str(tmp_path)
    entry = panel_entry(hass, options={"daily_backups": True, "host": "127.0.0.1", "web_port": server.port})
    directory = tmp_path / "espcontrol_backups" / entry.entry_id
    directory.mkdir(parents=True)
    previous = directory / "2020-01-01.json"
    previous.write_bytes(raw)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert requests == ["/api/v1/backup"]
    assert list(directory.iterdir()) == [previous]
    assert previous.read_bytes() == raw
