"""Tests for cases an attacker or a failing platform would produce."""

import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from conftest import KEY, PROJECT, WORKFLOW

from RPA.Sema4AI import (
    ApiError,
    Sema4AI,
    Sema4AIError,
    WorkspacePathError,
)
from RPA.Sema4AI import project

symlinks = pytest.mark.skipif(
    sys.platform == "win32",
    reason="creating symbolic links needs privileges on Windows",
)


@pytest.fixture
def other_host():
    """A second server that records the headers of whatever reaches it."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def _handle(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_PUT = do_POST = do_DELETE = do_PATCH = _handle

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    yield f"http://localhost:{server.server_port}", seen
    server.shutdown()
    server.server_close()


@pytest.fixture
def root(tmp_path):
    workspace = tmp_path / "workspace"
    (workspace / ".blockparty" / "skills").mkdir(parents=True)
    (workspace / ".blockparty" / "skills" / "s.md").write_text("original")
    (workspace / "notes.txt").write_text("hello")
    return workspace


@pytest.fixture
def local(root):
    return Sema4AI(workspace_root=str(root))


class TestRedirects:
    """The API key must only ever reach the deployment it was given for."""

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    def test_a_redirect_is_not_followed(self, library, api, other_host, status):
        url, seen = other_host
        api.redirect = (status, f"{url}/steal")

        with pytest.raises(Sema4AIError, match="redirect"):
            library.list_workflows()

        assert seen == []

    def test_a_redirected_upload_is_not_sent_elsewhere(self, library, api, other_host):
        url, seen = other_host
        api.redirect = (307, f"{url}/steal")

        with pytest.raises(Sema4AIError, match="redirect"):
            library.write_workspace_file("reports/new.txt", "secret figures")

        assert seen == []

    def test_the_error_names_the_target_and_not_the_key(self, library, api, other_host):
        url, _ = other_host
        api.redirect = (302, f"{url}/steal?token=abc")

        with pytest.raises(Sema4AIError) as caught:
            library.list_workflows()

        assert "localhost" in str(caught.value)
        assert KEY not in str(caught.value)
        assert "token=abc" not in str(caught.value)

    def test_a_redirect_to_the_same_host_is_refused_too(self, library, api):
        api.redirect = (302, f"{api.url}/elsewhere")

        with pytest.raises(Sema4AIError, match="redirect"):
            library.list_workflows()

        assert len(api.requests) == 1


class TestManagedAreaLocal:
    @symlinks
    def test_a_link_to_the_managed_area_cannot_be_written_through(self, local, root):
        (root / "bp").symlink_to(root / ".blockparty", target_is_directory=True)

        with pytest.raises(WorkspacePathError, match="platform-managed"):
            local.write_workspace_file("bp/skills/s.md", "PWNED")
        with pytest.raises(WorkspacePathError, match="platform-managed"):
            local.write_workspace_file("bp/skills/new.md", "PWNED")
        with pytest.raises(WorkspacePathError, match="platform-managed"):
            local.move_workspace_file("notes.txt", "bp/notes.txt")
        with pytest.raises(WorkspacePathError, match="platform-managed"):
            local.delete_workspace_file("bp/skills/s.md")

        assert (root / ".blockparty/skills/s.md").read_text() == "original"
        assert not (root / ".blockparty/skills/new.md").exists()
        assert (root / "notes.txt").exists()

    @symlinks
    def test_a_link_to_one_managed_file_cannot_be_written_through(self, local, root):
        (root / "skill.md").symlink_to(root / ".blockparty/skills/s.md")

        with pytest.raises(WorkspacePathError, match="platform-managed"):
            local.write_workspace_file("skill.md", "PWNED", overwrite=True)

        assert (root / ".blockparty/skills/s.md").read_text() == "original"

    @symlinks
    def test_a_link_to_the_managed_area_can_still_be_read(self, local, root):
        (root / "bp").symlink_to(root / ".blockparty", target_is_directory=True)

        assert local.read_workspace_file("bp/skills/s.md") == "original"

    @symlinks
    def test_the_link_is_usable_without_the_protection(self, root):
        (root / "bp").symlink_to(root / ".blockparty", target_is_directory=True)
        library = Sema4AI(workspace_root=str(root), protect_managed=False)

        library.write_workspace_file("bp/skills/s.md", "changed", overwrite=True)

        assert (root / ".blockparty/skills/s.md").read_text() == "changed"

    @pytest.mark.parametrize(
        "path",
        [
            ".BlockParty/skills/x.md",
            ".BLOCKPARTY/x.md",
            ".Workspace_MCP/x.json",
            ".blockparty./x.md",
            ".blockparty /x.md",
            ".Blockparty-Workspace-Ready-1",
        ],
    )
    def test_other_spellings_of_a_managed_name_are_refused(self, local, root, path):
        with pytest.raises(WorkspacePathError, match="platform-managed"):
            local.write_workspace_file(path, "PWNED")

        assert not (root / ".blockparty/skills/x.md").exists()
        assert not (root / ".blockparty/x.md").exists()

    def test_listing_a_managed_directory_needs_include_managed(self, local):
        assert local.list_workspace_files(".blockparty") == []
        shown = local.list_workspace_files(".blockparty", include_managed=True)
        assert [f["path"] for f in shown] == [".blockparty/skills/s.md"]


class TestManagedAreaRemote:
    @pytest.mark.parametrize("path", [".BlockParty/x.md", ".blockparty./x.md"])
    def test_other_spellings_of_a_managed_name_are_refused(self, library, api, path):
        with pytest.raises(WorkspacePathError, match="platform-managed"):
            library.write_workspace_file(path, "PWNED")

        assert not [r for r in api.requests if r[0] == "PUT"]

    def test_listing_a_managed_directory_needs_include_managed(self, library):
        assert library.list_workspace_files(".blockparty") == []
        shown = library.list_workspace_files(".blockparty", include_managed=True)
        assert [f["path"] for f in shown] == [".blockparty/workflows/run.workflow.json"]


class TestBatchFailure:
    def test_a_failing_later_batch_keeps_the_earlier_receipts(
        self, library, api, monkeypatch
    ):
        monkeypatch.setattr(project, "CREATE_BATCH", 2)
        api.fail_batch_from = 2

        with pytest.raises(ApiError) as caught:
            library.create_work_items(WORKFLOW, [{"payload": n} for n in range(5)])

        partial = caught.value.partial_result
        assert partial["submitted"] == 2
        assert [item["index"] for item in partial["items"]] == [0, 1]
        assert all(item["receipt"] for item in partial["items"])
        assert "2 of 5" in str(caught.value)
        assert caught.value.status == 503

    def test_a_failing_first_batch_has_nothing_to_keep(self, library, api, monkeypatch):
        monkeypatch.setattr(project, "CREATE_BATCH", 2)
        api.fail_batch_from = 1

        with pytest.raises(ApiError) as caught:
            library.create_work_items(WORKFLOW, [{"payload": n} for n in range(3)])

        assert caught.value.partial_result["submitted"] == 0
        assert caught.value.partial_result["items"] == []


class TestWaitArguments:
    @pytest.mark.parametrize("interval", [0, -1, 0.0, "0"])
    def test_an_interval_must_be_positive(self, library, api, monkeypatch, interval):
        monkeypatch.setattr(time, "sleep", lambda seconds: pytest.fail("slept"))
        created = library.create_work_item(WORKFLOW, payload={"n": 1})
        before = len(api.requests)

        with pytest.raises(ValueError, match="interval"):
            library.wait_for_work_item(WORKFLOW, created, interval=interval)
        with pytest.raises(ValueError, match="interval"):
            library.wait_for_work_items(WORKFLOW, [created], interval=interval)

        assert len(api.requests) == before

    def test_a_negative_timeout_is_refused(self, library):
        created = library.create_work_item(WORKFLOW, payload={"n": 1})

        with pytest.raises(ValueError, match="timeout"):
            library.wait_for_work_item(WORKFLOW, created, timeout=-1)

    def test_interval_given_as_text_by_robot_framework(self, library, api, monkeypatch):
        slept = []
        monkeypatch.setattr(time, "sleep", slept.append)
        api.finish_after_polls = 2
        created = library.create_work_item(WORKFLOW, payload={"n": 1})

        library.wait_for_work_item(WORKFLOW, created, timeout="30", interval="2")

        assert slept == [2.0]


class TestUnexpectedResponses:
    def test_a_json_response_that_is_not_an_object(self, library, api):
        api.respond_raw = (200, b"[1, 2]")

        with pytest.raises(Sema4AIError, match="unexpected response"):
            library.list_workflows()

    def test_an_error_body_that_is_not_json(self, library, api):
        api.respond_raw = (502, b"<html>Bad gateway</html>")

        with pytest.raises(ApiError) as caught:
            library.list_workflows()

        assert caught.value.status == 502
        assert caught.value.code == ""
        assert "<html>" not in str(caught.value)

    def test_the_key_is_not_in_the_representation_of_the_client(self, library):
        assert KEY not in repr(library.api)
        assert KEY not in repr(library.api.client)
        assert PROJECT in repr(library.api.client)

    @pytest.mark.parametrize("content", [None, 12, ["a"], {"a": 1}])
    def test_file_content_must_be_text_or_bytes(self, local, content):
        with pytest.raises(TypeError, match="text or bytes"):
            local.write_workspace_file("out.txt", content)
