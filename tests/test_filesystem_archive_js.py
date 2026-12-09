"""The Files pane's folder download button."""

from __future__ import annotations

from tests._js_harness_helpers import node_skip
from tests.test_filesystem_js import _run_files

pytestmark = node_skip

_CLICK = r"""
const started = [];
if (!document.body) document.body = document.createElement("body");
const append = document.body.append.bind(document.body);
document.body.append = (...nodes) => {
  for (const node of nodes) if (node.tagName === "A") started.push({href: node.href, download: node.download});
  return append(...nodes);
};
const clickArchive = async (pane) => {
  let prevented = false;
  // The fake DOM's click() passes no preventDefault; call the listeners with one.
  const event = {type: "click", target: pane._archiveLink, preventDefault() { prevented = true; }};
  for (const {fn} of pane._archiveLink._listeners.get("click") || []) fn(event);
  await flush();
  return prevented;
};
"""


def test_folder_download_follows_the_listed_directory() -> None:
    _run_files(
        _CLICK
        + r"""
const pane = mount();
assert(pane._archiveLink.hidden, "no folder download before a conversation opens files");
pane.showFiles({base: "/node/node A", wsId: "ws/A"});
assert(pane._archiveLink.hidden, "no folder download while the listing loads");
await listing(requests.shift(), "", [folder("out put")]);
assert(!pane._archiveLink.hidden, "folder download offered once listed");
assert(pane._archiveLink.getAttribute("href") === "/node/node A/v1/api/workstreams/ws%2FA/files/archive?root=workspace&path=", "root archive on the originating node");
assert(pane._archiveLink.title === "Download Workspace as a .zip", "root label");
row(pane, "out put").click();
await flush();
assert(pane._archiveLink.hidden, "hidden again while the subfolder loads");
await listing(requests.shift(), "out put", []);
assert(pane._archiveLink.getAttribute("href").endsWith("/files/archive?root=workspace&path=out%20put"), "subfolder path is encoded");
assert(pane._archiveLink.title === "Download out put as a .zip", "subfolder label");
pane._rootSelect.value = "data";
pane._rootSelect.dispatch("change");
await listing(requests.shift(), "", []);
assert(pane._archiveLink.getAttribute("href").includes("/files/archive?root=data&path="), "selected root is used");
"""
    )


def test_folder_download_checks_limits_then_starts_the_browser_download() -> None:
    _run_files(
        _CLICK
        + r"""
const pane = mount();
pane.showFiles({base: "", wsId: "ws-A"});
await listing(requests.shift(), "reports", []);
assert(await clickArchive(pane), "the link does not navigate by itself");
assert(requests[0].url === "/v1/api/workstreams/ws-A/files/archive?root=workspace&path=reports&probe=1", "limits are probed first");
assert(pane._archiveLink.getAttribute("aria-disabled") === "true", "busy while checking");
await clickArchive(pane);
assert(requests.length === 1, "a second click while checking is ignored");
await succeed(requests.shift(), JSON.stringify({name: "reports.zip", entries: 3, bytes: 2048}));
assert(started.length === 1, "browser download started");
assert(started[0].href === "/v1/api/workstreams/ws-A/files/archive?root=workspace&path=reports", "download fetches the archive itself");
assert(started[0].download === "reports.zip", "suggested name comes from the node");
assert(pane._status.textContent.includes("reports.zip") && pane._status.textContent.includes("2.0 KB"), "progress note names the archive");
assert(pane._archiveLink.getAttribute("aria-disabled") === null, "ready again");

await clickArchive(pane);
await succeed(requests.shift(), JSON.stringify({error: "Folder exceeds the 1 GiB folder download limit; download a subfolder instead"}), 413);
assert(started.length === 1, "a refused folder starts no download");
assert(pane._status.textContent.startsWith("Folder exceeds the 1 GiB"), "the node's reason is shown");

await clickArchive(pane);
await succeed(requests.shift(), "<html>bad gateway</html>", 502);
assert(pane._status.textContent === "Could not download this folder (502).", "non-JSON failure is explained");

await clickArchive(pane);
requests.shift().reject(new TypeError("offline"));
await flush();
assert(pane._status.textContent.startsWith("Could not check this folder"), "network failure is explained");
assert(started.length === 1, "no download after failures");
"""
    )
