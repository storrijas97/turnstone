"""Folder downloads: a bounded zip of a workspace directory, served and proxied."""

from __future__ import annotations

import io
import os
import zipfile

import pytest

from tests.test_filesystem import _auth
from tests.test_filesystem import files_client as files_client
from tests.test_filesystem import workspace as workspace
from tests.test_server_attachments_endpoints import _TEST_JWT_SECRET
from tests.test_server_attachments_endpoints import app_client as app_client
from turnstone.core import filesystem as fs
from turnstone.core.auth import JWT_AUD_CONSOLE, required_scope


def _tree(root):
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "main.py").write_text("print('hi')\n")
    (root / "src" / "notes.md").write_text("# Notes\n")
    (root / "empty").mkdir()
    (root / "top.txt").write_bytes(b"\x00\x01binary")
    os.chmod(root / "top.txt", 0o640)


def _members(out) -> dict[str, bytes]:
    with zipfile.ZipFile(out) as zf:
        assert zf.testzip() is None
        return {info.filename: zf.read(info) for info in zf.infolist()}


def test_archive_zips_the_folder_under_its_own_name(workspace):
    _tree(workspace)
    out, name, length = fs.build_archive("src")
    with out:
        assert name == "src.zip"
        assert length == len(out.read())
        out.seek(0)
        members = _members(out)
    assert members == {
        "src/": b"",
        "src/notes.md": b"# Notes\n",
        "src/pkg/": b"",
        "src/pkg/main.py": b"print('hi')\n",
    }


def test_archive_of_the_root_keeps_empty_folders_and_modes(workspace):
    _tree(workspace)
    out, name, _ = fs.build_archive("")
    with out, zipfile.ZipFile(out) as zf:
        assert name == "workspace.zip"
        names = set(zf.namelist())
        assert {"workspace/", "workspace/empty/", "workspace/top.txt"} <= names
        assert zf.read("workspace/top.txt") == b"\x00\x01binary"
        assert (zf.getinfo("workspace/top.txt").external_attr >> 16) & 0o777 == 0o640


def test_archive_leaves_out_symlinks_staging_files_and_outside_targets(workspace, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (workspace / "real.txt").write_text("ok")
    (workspace / "linked-file").symlink_to(outside / "secret.txt")
    (workspace / "linked-dir").symlink_to(outside, target_is_directory=True)
    (workspace / ".file-upload-0123456789abcdef0123456789abcdef").mkdir()
    os.mkfifo(workspace / "pipe")
    out, _, _ = fs.build_archive("")
    with out:
        members = _members(out)
    assert members == {"workspace/": b"", "workspace/real.txt": b"ok"}
    scan = fs.scan_archive("")
    assert scan == {"name": "workspace.zip", "entries": 2, "bytes": 2}


@pytest.mark.parametrize("path", ["../x", "/etc", "a/../b", "missing"])
def test_archive_paths_stay_confined(workspace, path):
    with pytest.raises(fs.FilesystemError) as exc:
        fs.build_archive(path)
    assert exc.value.status in (400, 404)


def test_archive_refuses_a_symlinked_folder(workspace, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (workspace / "link").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(fs.FilesystemError) as exc:
        fs.build_archive("link")
    # Opened with O_NOFOLLOW | O_DIRECTORY, as the listing does: ENOTDIR or ELOOP.
    assert exc.value.status in (403, 404)


def test_archive_limits_are_checked_before_zipping(workspace, monkeypatch):
    _tree(workspace)
    monkeypatch.setattr(fs, "ARCHIVE_SIZE_CAP", 10)
    for call in (fs.scan_archive, fs.build_archive):
        with pytest.raises(fs.FilesystemError) as exc:
            call("")
        assert exc.value.status == 413
        assert "GiB" in str(exc.value) or "limit" in str(exc.value)
    monkeypatch.setattr(fs, "ARCHIVE_SIZE_CAP", 1 << 30)
    monkeypatch.setattr(fs, "ARCHIVE_ENTRY_CAP", 3)
    with pytest.raises(fs.FilesystemError) as exc:
        fs.build_archive("")
    assert exc.value.status == 413
    assert "entries" in str(exc.value)


def test_archive_a_growing_file_contributes_only_its_opened_size(workspace, monkeypatch):
    target = workspace / "log.txt"
    target.write_bytes(b"12345")
    real_read = os.read

    def growing_read(fd, n):
        chunk = real_read(fd, n)
        if chunk:
            with open(target, "ab") as handle:
                handle.write(b"more")
        return chunk

    monkeypatch.setattr(fs.os, "read", growing_read)
    out, _, _ = fs.build_archive("")
    with out:
        assert _members(out)["workspace/log.txt"] == b"12345"


def test_archive_concurrency_is_bounded_and_slots_are_released(workspace, monkeypatch):
    (workspace / "a.txt").write_text("a")
    held = [fs._ARCHIVE_SLOTS.acquire(blocking=False) for _ in range(2)]
    try:
        assert all(held)
        with pytest.raises(fs.FilesystemError) as exc:
            fs.build_archive("")
        assert exc.value.status == 429
    finally:
        for _ in held:
            fs._ARCHIVE_SLOTS.release()
    monkeypatch.setattr(fs, "ARCHIVE_SIZE_CAP", 0)
    for _ in range(3):  # failures must release their slot too
        with pytest.raises(fs.FilesystemError):
            fs.build_archive("")
    monkeypatch.setattr(fs, "ARCHIVE_SIZE_CAP", 1 << 30)
    out, _, _ = fs.build_archive("")
    out.close()


@pytest.mark.parametrize("prefix", ["/v1/api", "/api", "/node/n1/v1/api", "/node/n1/api"])
def test_archive_requires_write_scope(prefix):
    assert required_scope("GET", f"{prefix}/workstreams/ws-A/files/archive") == "write"


def test_archive_http_download_probe_and_auth(files_client):
    client, _, root = files_client
    _tree(root)
    url = "/v1/api/workstreams/ws-A/files/archive"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=_auth("userA", permissions=())).status_code == 403
    assert client.get(url, headers=_auth("userA", scopes=("read",))).status_code == 403
    probe = client.get(url, params={"path": "src", "probe": "1"}, headers=_auth("userA"))
    assert probe.status_code == 200
    assert probe.json() == {"name": "src.zip", "entries": 4, "bytes": 20}
    download = client.get(url, params={"path": "src"}, headers=_auth("userA"))
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/zip"
    assert download.headers["content-disposition"] == 'attachment; filename="src.zip"'
    assert download.headers["x-content-type-options"] == "nosniff"
    assert download.headers["cache-control"] == "private, no-store"
    assert int(download.headers["content-length"]) == len(download.content)
    assert "src/pkg/main.py" in _members(io.BytesIO(download.content))
    missing = client.get(url, params={"path": "nope"}, headers=_auth("userA"))
    assert missing.status_code == 404
    assert "error" in missing.json()
    other_root = client.get(url, params={"root": "etc"}, headers=_auth("userA"))
    assert other_root.status_code == 400


def test_archive_requires_an_active_interactive_workstream(files_client):
    client, _, _ = files_client
    response = client.get("/v1/api/workstreams/ws-Z/files/archive", headers=_auth("userA"))
    assert response.status_code == 409


@pytest.mark.anyio
async def test_console_streams_the_archive_and_relays_refusals(files_client, monkeypatch):
    from unittest.mock import MagicMock

    import httpx2

    from turnstone.console.collector import ClusterCollector
    from turnstone.console.server import create_app as create_console

    client, _, root = files_client
    _tree(root)
    collector = MagicMock(spec=ClusterCollector)
    collector.get_node_detail.return_value = {"server_url": "http://node.test"}
    console = create_console(collector=collector, jwt_secret=_TEST_JWT_SECRET)
    headers = _auth("userA", audience=JWT_AUD_CONSOLE)
    url = "/node/n1/v1/api/workstreams/ws-A/files/archive"
    async with (
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(client.app), base_url="http://node.test"
        ) as node,
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(console), base_url="http://console.test"
        ) as proxy,
    ):
        console.state.proxy_client = node
        sent = []
        real_send = node.send

        async def spy(request, **kwargs):
            sent.append(kwargs.get("stream", False))
            return await real_send(request, **kwargs)

        monkeypatch.setattr(node, "send", spy)
        response = await proxy.get(url, params={"path": "src"}, headers=headers)
        assert response.status_code == 200, response.text
        assert response.headers["content-disposition"] == 'attachment; filename="src.zip"'
        assert response.headers["content-type"] == "application/zip"
        assert response.headers["cache-control"] == "private, no-store"
        assert int(response.headers["content-length"]) == len(response.content)
        assert "src/notes.md" in _members(io.BytesIO(response.content))
        assert sent == [True], "the archive must be relayed as a stream"

        probe = await proxy.get(url, params={"path": "src", "probe": "1"}, headers=headers)
        assert probe.json()["name"] == "src.zip"

        monkeypatch.setattr(fs, "ARCHIVE_SIZE_CAP", 1)
        refused = await proxy.get(url, params={"path": "src"}, headers=headers)
        assert refused.status_code == 413
        assert "subfolder" in refused.json()["error"]
