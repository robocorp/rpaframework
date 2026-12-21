"""Access to the files of a Sema4.ai project from outside the platform.

Uses the VFS operations of the project-scoped REST API through
:class:`~RPA.Sema4AI.client.ProjectApiClient`.
"""

from typing import Any

from .client import ProjectApiClient
from .errors import (
    ApiError,
    Sema4AIError,
    WorkspaceFileExistsError,
    WorkspaceFileNotFoundError,
    WorkspacePathError,
)
from .workspace import (
    FileEntry,
    PathLike,
    check_not_managed,
    is_managed,
    split_workspace_path,
)

PAGE_SIZE = 1000


class RemoteWorkspace:
    """Workspace-relative file operations on one project through the REST API."""

    def __init__(
        self,
        base_url: str,
        project_id: str,
        api_key: str,
        protect_managed: bool = True,
        timeout: float = 60.0,
    ):
        """
        :param base_url: Address of the Sema4.ai deployment, for example
            ``https://us3.sema4.ai``.
        :param project_id: ID of the project whose files are used.
        :param api_key: Project API key.
        :param protect_managed: Refuse to change platform-managed content.
        :param timeout: Seconds to wait for a connection or a response.
        """
        self.client = ProjectApiClient(base_url, project_id, api_key, timeout)
        self.protect_managed = protect_managed

    def __repr__(self) -> str:
        return f"RemoteWorkspace({self.location!r})"

    @property
    def base_url(self) -> str:
        """Address of the deployment."""
        return self.client.base_url

    @property
    def project_id(self) -> str:
        """ID of the project."""
        return self.client.project_id

    @property
    def location(self) -> str:
        """Where this workspace lives, for logs and ``Get Workspace Root``."""
        return f"{self.client.project_url}/vfs"

    def _path(self, path: PathLike, *, writing: bool = False) -> str:
        parts = split_workspace_path(path)
        if not parts:
            raise WorkspacePathError("Workspace path points at the workspace root")
        if writing and self.protect_managed:
            check_not_managed(parts)
        return "/".join(parts)

    def _request(
        self,
        method: str,
        operation: str,
        query: dict[str, Any] | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> bytes:
        try:
            return self.client.request(
                method, f"vfs/{operation}", query, body, content_type
            )
        except ApiError as exc:
            raise self._file_error(operation, exc) from None

    @staticmethod
    def _file_error(operation: str, exc: ApiError) -> Sema4AIError:
        text = str(exc)
        if exc.status == 404:
            return WorkspaceFileNotFoundError(text)
        if exc.status == 409 and operation == "files/move":
            # The platform refuses to move a file onto an occupied path.
            return WorkspaceFileExistsError(text)
        if exc.status == 400 and operation in ("files", "files/move"):
            # The platform validates the path itself, for example it never lets
            # ``.blockparty`` be changed through this API.
            return WorkspacePathError(text)
        return exc

    def _json(
        self,
        method: str,
        operation: str,
        query: dict[str, Any] | None = None,
        payload: Any = None,
        body: bytes | None = None,
        content_type: str | None = None,
    ) -> dict[str, Any]:
        try:
            return self.client.json(
                method, f"vfs/{operation}", query, payload, body, content_type
            )
        except ApiError as exc:
            raise self._file_error(operation, exc) from None

    def _entries(self, prefix: str | None, recursive: bool) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        offset = 0
        while True:
            query: dict[str, Any] = {
                "recursive": recursive,
                "limit": PAGE_SIZE,
                "offset": offset,
            }
            if prefix:
                query["prefix"] = prefix
            page = self._json("GET", "entries", query)
            batch = page.get("entries") or []
            entries.extend(item for item in batch if isinstance(item, dict))
            if not page.get("has_more") or not batch:
                return entries
            offset += len(batch)

    def list_files(
        self,
        prefix: PathLike = ".",
        recursive: bool = True,
        include_managed: bool = False,
    ) -> list[FileEntry]:
        """List the files under a workspace directory."""
        parts = split_workspace_path(prefix)
        if parts and not include_managed and is_managed(parts[0]):
            return []
        found = self._entries("/".join(parts) or None, recursive)
        if parts and not found:
            # Directories exist on the platform only while they hold a file, so
            # nothing under a prefix means the prefix is not there.
            raise WorkspaceFileNotFoundError(
                f"Workspace path {'/'.join(parts)!r} does not exist"
            )
        files: list[FileEntry] = []
        for item in found:
            path = str(item.get("path") or "")
            if item.get("kind") != "file" or not path:
                continue
            if not include_managed and is_managed(path.split("/", maxsplit=1)[0]):
                continue
            entry: FileEntry = {
                "path": path,
                "name": path.rsplit("/", maxsplit=1)[-1],
                "size": int(item.get("size_bytes") or 0),
            }
            if item.get("sha256"):
                entry["sha256"] = str(item["sha256"])
            files.append(entry)
        return files

    def exists(self, path: PathLike) -> bool:
        """Tell whether a workspace path is an existing file."""
        wanted = self._path(path)
        parent = wanted.rpartition("/")[0]
        try:
            entries = self._entries(parent or None, recursive=False)
        except WorkspaceFileNotFoundError:
            return False
        return any(
            item.get("path") == wanted and item.get("kind") == "file"
            for item in entries
        )

    def read_bytes(self, path: PathLike) -> bytes:
        """Return the content of an existing workspace file."""
        return self._request("GET", "files", {"path": self._path(path)})

    def write_bytes(self, path: PathLike, data: bytes, overwrite: bool = True) -> str:
        """Create or replace a workspace file and return its workspace-relative path."""
        target = self._path(path, writing=True)
        if not overwrite and self.exists(target):
            raise WorkspaceFileExistsError(f"Workspace file {target!r} already exists")
        self._json(
            "PUT",
            "files",
            {"path": target},
            body=bytes(data),
            content_type="application/octet-stream",
        )
        return target

    def move_file(
        self, from_path: PathLike, to_path: PathLike, overwrite: bool = False
    ) -> str:
        """Move one workspace file and return its new workspace-relative path."""
        source = self._path(from_path, writing=True)
        target = self._path(to_path, writing=True)
        if source == target:
            return target
        if self.exists(target):
            if not overwrite:
                raise WorkspaceFileExistsError(
                    f"Workspace file {target!r} already exists"
                )
            if not self.exists(source):
                raise WorkspaceFileNotFoundError(
                    f"Workspace file {source!r} does not exist"
                )
            # The platform refuses to move onto an occupied path, so the old
            # target is removed first. The two steps are not atomic.
            self.delete(target)
        self._json("POST", "files/move", payload={"from": source, "to_path": target})
        return target

    def delete(self, path: PathLike, missing_ok: bool = False) -> bool:
        """Delete one workspace file and tell whether a file was removed."""
        target = self._path(path, writing=True)
        try:
            self._json("DELETE", "files", {"path": target})
        except WorkspaceFileNotFoundError:
            if missing_ok:
                return False
            raise
        return True
