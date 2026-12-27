"""File tools: folder upload, recursive search, safe replacement, content comparison, output limits."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from flipper_zero_mcp.device import FlipperDevice
from flipper_zero_mcp.errors import FlipperDisconnected, FlipperTimeout, RpcError
from flipper_zero_mcp.hostfiles import MAX_OUTPUT_CHARS, clip_text, local_name_problem, remote_name_problem, walk_local
from flipper_zero_mcp.server import create_server
from tests.fake_flipper import FakeFlipper
from tests.test_server import Factory, call_ok, json_of, text_of


@pytest.fixture
def server(fake: FakeFlipper) -> Any:
    return create_server(device_factory=Factory(fake))


def _put(fake: FakeFlipper, path: str, data: bytes) -> None:
    """A file on the fake Flipper, with its folders."""
    fake._mkdirs(path.rpartition("/")[0])
    fake.fs[path] = data


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return root


def test_clip_text_keeps_both_ends() -> None:
    assert clip_text("short") == "short"
    text = "HEAD" + "x" * 100_000 + "TAIL"
    clipped = clip_text(text)
    assert clipped.startswith("HEAD") and clipped.endswith("TAIL") and "characters left out" in clipped
    assert len(clipped) < MAX_OUTPUT_CHARS + 100


def test_names_are_checked_for_both_sides() -> None:
    assert local_name_problem("a.sub", windows=True) is None
    for name in ("..", "../x", "a/b", "a\\b", ""):
        assert local_name_problem(name, windows=False)
    for name in ("NUL", "com1.txt", "a:b", "dot."):
        assert local_name_problem(name, windows=True) and local_name_problem(name, windows=False) is None
    assert remote_name_problem("Türe.sub") and remote_name_problem("a?b") and remote_name_problem("ok (1).ir") is None


def test_walk_local_leaves_out_hidden_files_and_links(tmp_path: Path) -> None:
    _tree(tmp_path / "in", {"a.ir": b"1", "sub/b.IR": b"22", ".git/x.ir": b"3", "ü.ir": b"4", "c.txt": b"5"})
    _tree(tmp_path / "out", {"secret.ir": b"s"})
    (tmp_path / "in" / "link.ir").symlink_to(tmp_path / "out" / "secret.ir")
    items, problems = walk_local(tmp_path / "in", glob="*.ir")
    assert [(i.rel, i.size) for i in items] == [("a.ir", 1), ("sub/b.IR", 2)]
    assert {p[0] for p in problems} == {"link.ir", "ü.ir"}


@pytest.mark.anyio
async def test_upload_a_folder(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    src = _tree(tmp_path, {"hifi.ir": b"tv", "rooms/den/amp.ir": b"amp", "same.ir": b"same", "changed.ir": b"new!"})
    _put(fake, "/ext/infrared/same.ir", b"same")
    fake.fs["/ext/infrared/changed.ir"] = b"old!"  # same size, other content
    args = {"local_path": str(src), "remote_path": "/ext/infrared"}
    async with Client(server) as client:
        first = json_of(await call_ok(client, "storage_upload", args))
        assert (first["uploaded"], first["skipped_identical"], first["conflicts"], first["remaining"]) == (2, 1, 1, 0)
        assert fake.fs["/ext/infrared/rooms/den/amp.ir"] == b"amp" and fake.fs["/ext/infrared/hifi.ir"] == b"tv"
        assert fake.fs["/ext/infrared/changed.ir"] == b"old!"
        again = json_of(await call_ok(client, "storage_upload", {**args, "overwrite": True}))
        assert (again["uploaded"], again["skipped_identical"], again["conflicts"]) == (1, 3, 0)
        assert fake.fs["/ext/infrared/changed.ir"] == b"new!"
    assert not [p for p in fake.fs if p.endswith(".mcp-tmp")]


@pytest.mark.anyio
async def test_upload_a_folder_in_steps(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    src = _tree(tmp_path, {f"f{i}.txt": bytes([65 + i]) for i in range(5)})
    args = {"local_path": str(src), "remote_path": "/ext/new/deep", "max_files": 2}
    async with Client(server) as client:
        left = [json_of(await call_ok(client, "storage_upload", args))["remaining"] for _ in range(3)]
    assert left == [3, 1, 0]
    assert sorted(p for p in fake.fs if p.startswith("/ext/new/deep/")) == [f"/ext/new/deep/f{i}.txt" for i in range(5)]


@pytest.mark.anyio
async def test_a_file_sent_to_a_folder_keeps_its_name(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    src = _tree(tmp_path, {"hifi.ir": b"tv"}) / "hifi.ir"
    async with Client(server) as client:
        result = json_of(await call_ok(client, "storage_upload", {"local_path": str(src), "remote_path": "/ext/infrared"}))
        assert result["remote_path"] == "/ext/infrared/hifi.ir" and fake.fs["/ext/infrared/hifi.ir"] == b"tv"
        await call_ok(client, "storage_upload", {"local_path": str(src), "remote_path": "/ext/x/y/z.ir"})
        assert fake.fs["/ext/x/y/z.ir"] == b"tv"


@pytest.mark.anyio
async def test_a_failed_overwrite_leaves_the_old_file(
    server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, "/ext/a.txt", b"old content")
    write = FlipperDevice.storage_write

    def dies(self: FlipperDevice, path: str, data: bytes, **kw: Any) -> None:
        write(self, path, data[: len(data) // 2], **kw)
        raise FlipperDisconnected("cable pulled")

    monkeypatch.setattr(FlipperDevice, "storage_write", dies)
    async with Client(server) as client:
        result = await client.call_tool("storage_write", {"path": "/ext/a.txt", "content": "n" * 900, "overwrite": True})
        assert result.is_error
    assert fake.fs["/ext/a.txt"] == b"old content"


@pytest.mark.anyio
async def test_download_dir_notices_changed_content_of_the_same_size(
    server: Any, fake: FakeFlipper, tmp_path: Path
) -> None:
    """A rolling-code key file changes without changing its size."""
    _put(fake, "/ext/subghz/gate.sub", b"Key: 01")
    args = {"remote_dir": "/ext/subghz", "local_dir": str(tmp_path / "b"), "glob": "gate.sub"}
    async with Client(server) as client:
        assert json_of(await call_ok(client, "storage_download_dir", args))["downloaded"] == 1
        _put(fake, "/ext/subghz/gate.sub", b"Key: 02")
        assert json_of(await call_ok(client, "storage_download_dir", args))["conflicts"] == 1
        assert json_of(await call_ok(client, "storage_download_dir", {**args, "overwrite": True}))["downloaded"] == 1
        assert json_of(await call_ok(client, "storage_download_dir", args))["skipped_same_size"] == 1
    assert (tmp_path / "b" / "gate.sub").read_bytes() == b"Key: 02"


@pytest.mark.anyio
async def test_download_dir_never_leaves_the_chosen_folder(
    server: Any, fake: FakeFlipper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def evil(self: FlipperDevice, path: str, **kw: Any) -> list[dict[str, Any]]:
        return [{"name": "../../escaped.txt", "type": "file", "size": 1}, {"name": "ok.txt", "type": "file", "size": 2}]

    _put(fake, "/ext/evil/ok.txt", b"ok")
    monkeypatch.setattr(FlipperDevice, "storage_list", evil)
    dst = tmp_path / "a" / "b" / "c"
    async with Client(server) as client:
        result = json_of(await call_ok(client, "storage_download_dir", {"remote_dir": "/ext/evil", "local_dir": str(dst)}))
    assert result["downloaded"] == 1 and result["errors"] == 1
    assert [p.name for p in tmp_path.rglob("*") if p.is_file()] == ["ok.txt"]


@pytest.mark.anyio
async def test_find_files_in_all_folders(server: Any, fake: FakeFlipper) -> None:
    _put(fake, "/ext/subghz/Garage.sub", b"1")
    _put(fake, "/ext/subghz/old/garage_2.sub", b"22")
    _put(fake, "/ext/infrared/tv.ir", b"3")
    async with Client(server) as client:
        for root, prefix in (("/ext", ""), ("/", "ext/")):
            found = json_of(await call_ok(client, "storage_list", {"path": root, "recursive": True, "glob": "*garage*"}))
            assert {e["name"] for e in found["entries"]} == {f"{prefix}subghz/Garage.sub", f"{prefix}subghz/old/garage_2.sub"}


@pytest.mark.anyio
async def test_a_search_that_stops_early_says_so(server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flipper_zero_mcp.server._WALK_MAX_ENTRIES", 20)
    _put(fake, "/ext/subghz/assets/last.settings", b"1")
    for i in range(30):
        _put(fake, f"/ext/subghz/zz/deep/capture_{i}.sub", b"")
    _put(fake, "/ext/subghz/zz/deep/deeper/hidden.settings", b"1")
    async with Client(server) as client:
        args = {"path": "/ext/subghz", "recursive": True, "glob": "*.settings"}
        found = json_of(await call_ok(client, "storage_list", args))
        assert [e["name"] for e in found["entries"]] == ["assets/last.settings"]  # near the top: found
        assert found["truncated"] is True and "incomplete" in found["note"] and "next_offset" not in found


@pytest.mark.anyio
async def test_mkdir_says_what_it_did(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        for word in ("Created", "exists already"):
            assert word in text_of(await call_ok(client, "storage_mkdir", {"path": "/ext/new/folder"}))


@pytest.mark.anyio
async def test_long_listings_stay_readable_for_the_model(server: Any, fake: FakeFlipper) -> None:
    for i in range(900):
        _put(fake, f"/ext/many/a_rather_long_file_name_for_a_capture_{i:04d}.sub", b"")
    seen: list[str] = []
    async with Client(server) as client:
        offset = 0
        while True:
            result = await call_ok(client, "storage_list", {"path": "/ext/many", "limit": 1000, "offset": offset})
            assert len(text_of(result)) < 50_000
            page = json_of(result)
            seen += [e["name"] for e in page["entries"]]
            if not page["truncated"]:
                break
            offset = page["next_offset"]
    assert len(seen) == len(set(seen)) == 900


@pytest.mark.anyio
async def test_delete_and_clock_report_what_really_happened(server: Any, fake: FakeFlipper) -> None:
    _put(fake, "/ext/a.txt", b"abc")
    async with Client(server) as client:
        text = text_of(await call_ok(client, "storage_delete", {"path": "/ext/typo.txt", "confirm": True}))
        assert "does not exist; nothing was deleted" in text
        text = text_of(await call_ok(client, "storage_delete", {"path": "/ext/a.txt", "confirm": True}))
        assert text == "Deleted /ext/a.txt (file, 3 bytes)." and "/ext/a.txt" not in fake.fs
        text = text_of(await call_ok(client, "set_datetime", {"iso": "2026-11-20T14:30:00+05:00", "confirm": True}))
        clock = json_of(await call_ok(client, "get_datetime"))["datetime"]
        assert clock[:16] in text and "+05:00" not in text


@pytest.mark.anyio
async def test_a_key_down_time_makes_a_press_a_hold(server: Any, fake: FakeFlipper) -> None:
    async with Client(server) as client:
        text = text_of(await call_ok(client, "press_button", {"key": "up", "hold_ms": 700, "ascii": False}))
        assert "hold 700 ms" in text
        wrong = await client.call_tool("press_button", {"key": "up", "kind": "long", "hold_ms": 700})
        assert wrong.is_error and "kind='hold'" in text_of(wrong)


IR = """Filetype: IR signals file
Version: 1
#
name: Power
type: parsed
protocol: NEC
address: 04 00 00 00
command: 08 00 00 00
#
name: Mute
type: raw
frequency: 38000
duty_cycle: 0.330000
data: %s
#
name: Vol_up
type: parsed
protocol: Samsung32
address: 07 00 00 00
command: 02 00 00 00
""" % " ".join(["560"] * 200)


@pytest.mark.anyio
async def test_remote_buttons_keep_their_own_values(server: Any, fake: FakeFlipper) -> None:
    _put(fake, "/ext/infrared/tv.ir", IR.encode())
    async with Client(server) as client:
        result = json_of(await call_ok(client, "flipper_format_read", {"path": "/ext/infrared/tv.ir"}))
    assert "values" not in result
    power, mute, volume = result["signals"]
    assert (power["name"], power["command"], power["line"]) == ("Power", "08 00 00 00", 4)
    assert mute["frequency"] == "38000" and mute["data"].endswith("(200 timings)")
    assert (volume["name"], volume["protocol"], volume["command"]) == ("Vol_up", "Samsung32", "02 00 00 00")


@pytest.mark.anyio
async def test_a_line_the_firmware_misreads_is_reported_and_repaired(server: Any, fake: FakeFlipper) -> None:
    path = "/ext/subghz/assets/x.settings"
    _put(fake, path, b"Filetype: Test\nVersion: 1\nHopping:true\n")
    async with Client(server) as client:
        result = json_of(await call_ok(client, "flipper_format_read", {"path": path}))
        assert "no space after 'Hopping:'" in json.dumps(result["warnings"])
        await call_ok(client, "flipper_format_set", {"path": path, "key": "Hopping", "value": "true", "confirm": True})
    assert fake.fs[path].endswith(b"Hopping: true\n")


@pytest.mark.anyio
async def test_a_huge_timeout_error_is_shortened(server: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(self: FlipperDevice, command: str, **kw: Any) -> str:
        raise FlipperTimeout("CLI command timed out; partial output:\n" + "line\n" * 100_000)

    monkeypatch.setattr(FlipperDevice, "cli", slow)
    async with Client(server) as client:
        result = await client.call_tool("cli_run", {"command": "storage tree /ext"})
        assert result.is_error and len(text_of(result)) < 12_000


# ------------------------------------------------------------------------------------------------
# found by the final review


@pytest.mark.anyio
async def test_settings_need_consent_also_inside_a_folder(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    folder = "/ext/subghz/assets"
    _put(fake, f"{folder}/last_subghz.settings", b"old")
    src = _tree(tmp_path, {"last_subghz.settings": b"new", "notes.txt": b"n"})
    async with Client(server) as client:
        one = {"local_path": str(src / "last_subghz.settings"), "remote_path": folder, "overwrite": True}
        refused = await client.call_tool("storage_upload", one)
        assert refused.is_error and "settings of the Flipper" in text_of(refused)
        whole = json_of(await call_ok(client, "storage_upload", {**one, "local_path": str(src)}))
        assert whole["uploaded"] == 1 and "confirm=true" in whole["files"][0]["note"]
        assert fake.fs[f"{folder}/last_subghz.settings"] == b"old"
        await call_ok(client, "storage_upload", {**one, "local_path": str(src), "confirm": True})
        assert fake.fs[f"{folder}/last_subghz.settings"] == b"new"
        hidden = {"path": "/ext/.int/.desktop.settings", "content": "x", "overwrite": True}
        assert (await client.call_tool("storage_write", hidden)).is_error


@pytest.mark.anyio
async def test_a_cut_off_file_is_finished_by_the_next_call(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    data = bytes(range(256)) * 40
    src = _tree(tmp_path, {"b.bin": data})
    _put(fake, "/ext/up/b.bin", data[:3000])  # what a lost link leaves
    async with Client(server) as client:
        args = {"local_path": str(src), "remote_path": "/ext/up"}
        assert json_of(await call_ok(client, "storage_upload", args))["uploaded"] == 1
        assert fake.fs["/ext/up/b.bin"] == data
        fake.fs["/ext/up/b.bin"] = data[:3000]
        await call_ok(client, "storage_upload", {**args, "local_path": str(src / "b.bin")})
        assert fake.fs["/ext/up/b.bin"] == data


@pytest.mark.anyio
async def test_mkdir_does_not_claim_what_is_not_there(server: Any, fake: FakeFlipper) -> None:
    _put(fake, "/ext/file.txt", b"x")
    async with Client(server) as client:
        for path in ("foo", "/nonsense", "/data", "/ext/file.txt"):
            assert (await client.call_tool("storage_mkdir", {"path": path})).is_error, path
        await call_ok(client, "storage_mkdir", {"path": "/ext"})
        await call_ok(client, "storage_mkdir", {"path": "/ext/a/b/c/"})
        assert fake.fs["/ext/a/b/c"] is None


@pytest.mark.anyio
async def test_hidden_settings_survive_backup_and_restore(server: Any, fake: FakeFlipper, tmp_path: Path) -> None:
    before = fake.fs["/int/.desktop.settings"]
    async with Client(server) as client:
        await call_ok(client, "storage_download_dir", {"remote_dir": "/int", "local_dir": str(tmp_path / "int")})
        (tmp_path / "int" / ".DS_Store").write_bytes(b"clutter")
        fake.fs["/int/.desktop.settings"] = b"broken"
        args = {"local_path": str(tmp_path / "int"), "remote_path": "/int", "overwrite": True, "confirm": True}
        assert json_of(await call_ok(client, "storage_upload", args))["uploaded"] == 1
    assert fake.fs["/int/.desktop.settings"] == before and "/int/.DS_Store" not in fake.fs


@pytest.mark.anyio
async def test_names_that_differ_only_in_case_do_not_overwrite_each_other(
    server: Any, fake: FakeFlipper, tmp_path: Path
) -> None:
    src = _tree(tmp_path, {"Lamp.ir": b"first", "lamp.ir": b"second one"})
    if len(list(src.iterdir())) < 2:
        pytest.skip("this computer's file system ignores case")
    async with Client(server) as client:
        args = {"local_path": str(src), "remote_path": "/ext/new", "overwrite": True}
        result = json_of(await call_ok(client, "storage_upload", args))
    assert (result["uploaded"], result["errors"]) == (1, 1)


@pytest.mark.anyio
async def test_reading_from_the_middle_of_a_character(server: Any, fake: FakeFlipper) -> None:
    _put(fake, "/ext/ru.txt", ("привет " * 50).encode())
    async with Client(server) as client:
        for offset in range(-105, -98):
            part = json_of(await call_ok(client, "storage_read", {"path": "/ext/ru.txt", "offset": offset}))
            assert part["encoding"] == "text" and "\ufffd" not in part["content"]
            assert part["offset"] + part["bytes"] == len(("привет " * 50).encode())


@pytest.mark.anyio
async def test_a_trailing_slash_does_not_hurt(server: Any, fake: FakeFlipper) -> None:
    _put(fake, "/ext/a.txt", b"old")
    async with Client(server) as client:
        await call_ok(client, "storage_write", {"path": "/ext/a.txt/", "content": "new", "overwrite": True})
    assert fake.fs["/ext/a.txt"] == b"new" and not [p for p in fake.fs if "mcp-tmp" in p]


@pytest.mark.anyio
async def test_no_result_is_too_long_for_the_client(server: Any, fake: FakeFlipper) -> None:
    _put(fake, "/ext/raw.sub", b"Filetype: Flipper SubGhz RAW File\nVersion: 1\nRAW_Data: " + b"512 -400 " * 7000 + b"\n")
    _put(fake, "/ext/lines.txt", b'"\n' * 40_000)
    button = "name: B%d\ntype: parsed\nprotocol: NEC\naddress: 04 00 00 00\ncommand: 08 00 00 00\n#\n"
    _put(fake, "/ext/big.ir", ("Filetype: IR signals file\nVersion: 1\n" + "".join(button % i for i in range(700))).encode())
    for i in range(900):
        _put(fake, f"/ext/many/f{i}", b"x")
    async with Client(server) as client:
        for tool, args in [
            ("flipper_format_read", {"path": "/ext/raw.sub"}),
            ("flipper_format_read", {"path": "/ext/big.ir"}),
            ("storage_read", {"path": "/ext/lines.txt", "max_bytes": 40_000}),
            ("storage_list", {"path": "/ext/many", "limit": 1000}),
        ]:
            assert len(text_of(await call_ok(client, tool, args))) < 50_000, args


@pytest.mark.anyio
@pytest.mark.parametrize("error", [RpcError(13, "storage rename"), FlipperTimeout("storage rename")])
async def test_a_failed_rename_says_where_the_new_content_is(
    server: Any, fake: FakeFlipper, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """Official firmware deletes the old file before it copies: a full card can stop it in between."""
    _put(fake, "/ext/a.txt", b"old")

    def full(self: FlipperDevice, old: str, new: str, **_kw: Any) -> None:
        raise error

    monkeypatch.setattr(FlipperDevice, "storage_rename", full)
    async with Client(server) as client:
        result = await client.call_tool("storage_write", {"path": "/ext/a.txt", "content": "new", "overwrite": True})
        assert result.is_error and "complete new content is in /ext/a.txt.mcp-tmp" in text_of(result)
