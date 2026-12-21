import importlib
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .client import API_KEY_ENV, BASE_URL_ENV, PROJECT_ID_ENV, ProjectApiClient
from .errors import (
    ApiError,
    NotFoundError,
    NotOnPlatformError,
    ProjectNotFoundError,
    Sema4AIError,
    WaitTimeoutError,
    WorkspaceFileExistsError,
    WorkspaceFileNotFoundError,
    WorkspacePathError,
)
from .project import Json, ProjectApi, is_uuid, status_reference
from .remote import RemoteWorkspace
from .workspace import WORKSPACE_ROOT_ENV, FileEntry, Workspace

__all__ = [
    "ApiError",
    "NotFoundError",
    "NotOnPlatformError",
    "ProjectApi",
    "ProjectApiClient",
    "ProjectNotFoundError",
    "RemoteWorkspace",
    "Sema4AI",
    "Sema4AIError",
    "WaitTimeoutError",
    "Workspace",
    "WorkspaceFileExistsError",
    "WorkspaceFileNotFoundError",
    "WorkspacePathError",
]

PROJECT_KEYS = ("project_id", "slug", "name")
API_SETTINGS_HELP = (
    "Use 'Connect To Sema4 Project', give the library 'project_id', 'api_key' and "
    f"'base_url', or set {BASE_URL_ENV}, {PROJECT_ID_ENV} and {API_KEY_ENV}"
)


class Sema4AI:
    """Library for working with a project on the `Sema4.ai <https://sema4.ai>`_
    cloud platform.

    It gives automation code four things:

    - the **workspace files** of a project,
    - the project's **workflows and work items**: list and read them, submit
      new work, wait for it to finish and read its outputs,
    - the project's **runs and background tasks**, for monitoring, and
    - the **projects** the current run can see (on the platform only).

    **Where the code runs**

    *On the platform*, the files of the project are mounted into the sandbox as
    a normal directory and no configuration is needed.

    *Outside the platform*, for example a robot on a Control Room worker or on
    a developer machine, the same file keywords work through the project's
    REST API. Give the library the address of the deployment, the project ID
    and a **project API key**, which is created in the project's settings.
    They can be passed when the library is imported, set as the environment
    variables ``SEMA4AI_BASE_URL``, ``SEMA4AI_PROJECT_ID`` and
    ``SEMA4AI_API_KEY``, or given later with ``Connect To Sema4 Project``,
    which suits a key read from a vault.

    **Workspace paths**

    Every file keyword takes a path relative to the workspace root, with ``/``
    as the separator, for example ``reports/2026/summary.md``. Absolute paths
    and ``..`` segments are refused, and a symbolic link cannot be used to step
    outside the workspace.

    The platform keeps its own content under ``.blockparty`` (workflows,
    skills, memories, schemas). Those files can be read, but the library
    refuses to write, move or delete them unless it is created with
    ``protect_managed=False``, because the platform expects such content to be
    changed through its own review flows. They are also left out of
    ``List Workspace Files`` by default. Through the REST API the platform
    itself refuses every change under ``.blockparty``, so there the option does
    not unlock that directory.

    **Local directory**

    Give the library a ``workspace_root`` directory to develop and test against
    a local copy of a workspace. It takes precedence over everything else.

    **Workflows, work items, runs and tasks**

    These keywords always use the project REST API, so they need the project ID,
    the API key and the address also inside a sandbox, where the project's
    network policy must allow reaching the deployment. A workflow can be named
    by its ID or by its name. Work items, runs and tasks are returned exactly
    as the platform returns them; the keyword documentation names the keys
    automation code usually needs.

    .. code-block:: robotframework

        *** Tasks ***
        Process invoices through a workflow
            ${created}=    Create Work Item    Invoice processing
            ...    payload=${invoice}    title=Invoice ${invoice}[number]
            ${done}=    Wait For Work Item    Invoice processing    ${created}
            Should Be Equal    ${done}[work_item][status]    succeeded
            FOR    ${output}    IN    @{done}[outputs]
                Log    ${output}[key] = ${output}[value]
            END

    **Robot Framework example**

    .. code-block:: robotframework

        *** Settings ***
        Library    RPA.Sema4AI

        *** Tasks ***
        Write a report into the project
            Write Workspace File    reports/summary.md    All 12 invoices matched.
            ${files}=    List Workspace Files    reports
            FOR    ${file}    IN    @{files}
                Log    ${file}[path] (${file}[size] bytes)
            END

    **Python example**

    .. code-block:: python

        from RPA.Sema4AI import Sema4AI

        sema4 = Sema4AI()
        sema4.write_workspace_file("reports/summary.md", "All 12 invoices matched.")
        for file in sema4.list_workspace_files("reports"):
            print(file["path"], file["size"])
    """

    ROBOT_LIBRARY_SCOPE = "GLOBAL"
    ROBOT_LIBRARY_DOC_FORMAT = "REST"

    def __init__(
        self,
        workspace_root: str | None = None,
        protect_managed: bool = True,
        project_id: str | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
    ):
        """
        :param workspace_root: Directory to use as the workspace. Leave empty on
            the platform, where the root is taken from the environment.
        :param protect_managed: Refuse to write, move or delete files in
            platform-managed areas such as ``.blockparty``.
        :param project_id: Project to reach through the REST API when the code
            runs outside the platform.
        :param api_key: Project API key for the REST API.
        :param base_url: Address of the Sema4.ai deployment, for example
            ``https://us3.sema4.ai``.
        """
        self.logger = logging.getLogger(__name__)
        self._workspace_root = workspace_root
        self._protect_managed = protect_managed
        self._project_id = project_id
        self._api_key = api_key
        self._base_url = base_url
        self._workspace: Workspace | RemoteWorkspace | None = None
        self._api: ProjectApi | None = None

    @property
    def workspace(self) -> Workspace | RemoteWorkspace:
        """The workspace the file keywords operate on, resolved on first use."""
        if self._workspace is None:
            self._workspace = self._open_workspace()
        return self._workspace

    def _api_settings(self) -> dict[str, str] | None:
        """Project API settings from the import arguments or the environment.

        ``None`` when nothing was given; an error when only part was given.
        """
        settings = {
            "base_url": self._base_url or os.environ.get(BASE_URL_ENV),
            "project_id": self._project_id or os.environ.get(PROJECT_ID_ENV),
            "api_key": self._api_key or os.environ.get(API_KEY_ENV),
        }
        if not any(settings.values()):
            return None
        missing = [name for name, value in settings.items() if not value]
        if missing:
            raise Sema4AIError(
                "Incomplete project API settings, missing: " + ", ".join(missing)
            )
        return {name: str(value) for name, value in settings.items()}

    def _open_workspace(self) -> Workspace | RemoteWorkspace:
        if self._workspace_root or os.environ.get(WORKSPACE_ROOT_ENV):
            return Workspace(self._workspace_root, self._protect_managed)
        settings = self._api_settings()
        if settings is None:
            raise NotOnPlatformError(
                f"No workspace: the {WORKSPACE_ROOT_ENV} environment variable is not "
                "set, so this does not look like a Sema4.ai sandbox, and no project "
                f"API settings were given. {API_SETTINGS_HELP}, or give the "
                "library a 'workspace_root' to work on a local directory."
            )
        return RemoteWorkspace(
            settings["base_url"],
            settings["project_id"],
            settings["api_key"],
            self._protect_managed,
        )

    @property
    def api(self) -> ProjectApi:
        """The project REST API behind the workflow, work item, run and task keywords."""
        if self._api is None:
            settings = self._api_settings()
            if settings is None:
                raise Sema4AIError(
                    "Workflow, work item, run and task keywords use the project REST "
                    f"API, and no project API settings were given. {API_SETTINGS_HELP}."
                )
            self._api = ProjectApi(
                ProjectApiClient(
                    settings["base_url"], settings["project_id"], settings["api_key"]
                )
            )
        return self._api

    def connect_to_sema4_project(
        self, project_id: str, api_key: str, base_url: str | None = None
    ) -> None:
        """Use a project through its REST API from now on.

        Switches the file keywords to the project's files, and points the
        workflow, work item, run and task keywords at the project. Meant for
        code running outside the platform. The API key is a project
        API key, created in the project's settings; read it from a vault rather
        than writing it into the robot.

        :param project_id: ID of the project.
        :param api_key: Project API key.
        :param base_url: Address of the Sema4.ai deployment, for example
            ``https://us3.sema4.ai``. When left out, the value given at import
            or in ``SEMA4AI_BASE_URL`` is used.
        :raises Sema4AIError: A value is missing, or the address is not https.

        Robot Framework example:

        .. code-block:: robotframework

            ${secret}=    Get Secret    sema4_project
            Connect To Sema4 Project    ${secret}[project_id]    ${secret}[api_key]
            ...    base_url=https://us3.sema4.ai
            ${files}=    List Workspace Files    reports

        Python example:

        .. code-block:: python

            sema4.connect_to_sema4_project(
                secret["project_id"], secret["api_key"], base_url="https://us3.sema4.ai"
            )
            files = sema4.list_workspace_files("reports")
        """
        address = base_url or self._base_url or os.environ.get(BASE_URL_ENV) or ""
        self._workspace = RemoteWorkspace(
            address, project_id, api_key, self._protect_managed
        )
        self._api = ProjectApi(ProjectApiClient(address, project_id, api_key))
        self.logger.info("Connected to Sema4.ai project %s at %s", project_id, address)

    def running_on_sema4_platform(self) -> bool:
        """Tell whether the code runs inside a Sema4.ai sandbox.

        :return: ``True`` when the platform's workspace variable is set.

        Robot Framework example:

        .. code-block:: robotframework

            ${on_platform}=    Running On Sema4 Platform
            IF    not ${on_platform}    Log    Using a local workspace copy

        Python example:

        .. code-block:: python

            if not sema4.running_on_sema4_platform():
                print("Using a local workspace copy")
        """
        return bool(os.environ.get(WORKSPACE_ROOT_ENV))

    def get_workspace_root(self) -> str:
        """Return the location of the workspace: a directory, or an API address.

        :return: Directory under which every workspace path is resolved. For a
            project reached through the REST API, the address of its file API.

        Robot Framework example:

        .. code-block:: robotframework

            ${root}=    Get Workspace Root
            Log    Project files are in ${root}

        Python example:

        .. code-block:: python

            root = sema4.get_workspace_root()
        """
        return self.workspace.location

    def list_workspace_files(
        self,
        prefix: str = ".",
        recursive: bool = True,
        include_managed: bool = False,
    ) -> list[FileEntry]:
        """List the files of the workspace, or of one directory in it.

        :param prefix: Workspace directory to list, ``.`` for the whole
            workspace. When it names a file, only that file is returned.
        :param recursive: Include the files of subdirectories.
        :param include_managed: Include platform-managed content such as
            ``.blockparty``.
        :return: One dictionary per file, with ``path`` (workspace-relative),
            ``name`` and ``size`` (bytes). A local workspace adds ``modified``
            (UTC, ISO 8601); a project reached through the REST API adds
            ``sha256`` when the platform reports it.
        :raises WorkspaceFileNotFoundError: The prefix does not exist. Through
            the REST API a directory exists only while it holds a file.

        Robot Framework example:

        .. code-block:: robotframework

            ${files}=    List Workspace Files    reports    recursive=${FALSE}
            FOR    ${file}    IN    @{files}
                Log    ${file}[path]
            END

        Python example:

        .. code-block:: python

            for file in sema4.list_workspace_files("reports", recursive=False):
                print(file["path"], file["modified"])
        """
        return self.workspace.list_files(prefix, recursive, include_managed)

    def workspace_file_exists(self, path: str) -> bool:
        """Tell whether a file exists in the workspace.

        :param path: Workspace-relative path.
        :return: ``True`` for an existing file, ``False`` for a missing path
            or a directory.

        Robot Framework example:

        .. code-block:: robotframework

            ${exists}=    Workspace File Exists    reports/summary.md

        Python example:

        .. code-block:: python

            if sema4.workspace_file_exists("reports/summary.md"):
                ...
        """
        return self.workspace.exists(path)

    def read_workspace_file(self, path: str, encoding: str = "utf-8") -> str:
        """Read a workspace file as text.

        :param path: Workspace-relative path.
        :param encoding: Text encoding of the file.
        :return: The file content.
        :raises WorkspaceFileNotFoundError: The file does not exist.

        Robot Framework example:

        .. code-block:: robotframework

            ${text}=    Read Workspace File    email_templates/reminder.md

        Python example:

        .. code-block:: python

            text = sema4.read_workspace_file("email_templates/reminder.md")
        """
        return self.workspace.read_bytes(path).decode(encoding)

    def read_workspace_binary_file(self, path: str) -> bytes:
        """Read a workspace file as bytes.

        :param path: Workspace-relative path.
        :return: The file content.
        :raises WorkspaceFileNotFoundError: The file does not exist.

        Robot Framework example:

        .. code-block:: robotframework

            ${data}=    Read Workspace Binary File    invoices/1234.pdf

        Python example:

        .. code-block:: python

            data = sema4.read_workspace_binary_file("invoices/1234.pdf")
        """
        return self.workspace.read_bytes(path)

    def write_workspace_file(
        self,
        path: str,
        content: str | bytes,
        overwrite: bool = True,
        encoding: str = "utf-8",
    ) -> str:
        """Create or replace a workspace file. Missing directories are created.

        :param path: Workspace-relative path.
        :param content: Text or bytes to write. The project REST API does not
            accept empty content, so an empty file can only be written on the
            platform or into a local workspace.
        :param overwrite: Replace an existing file. With ``False`` an existing
            file raises an error and is left untouched.
        :param encoding: Encoding used when ``content`` is text.
        :return: The workspace-relative path that was written.
        :raises WorkspaceFileExistsError: The file exists and ``overwrite`` is off.
        :raises WorkspacePathError: The path is not allowed, or is a directory.

        Robot Framework example:

        .. code-block:: robotframework

            Write Workspace File    reports/summary.md    All 12 invoices matched.
            Write Workspace File    reports/summary.md    Second try    overwrite=${FALSE}

        Python example:

        .. code-block:: python

            sema4.write_workspace_file("reports/summary.md", "All 12 invoices matched.")
            sema4.write_workspace_file("exports/data.bin", b"\\x00\\x01")
        """
        if isinstance(content, str):
            data = content.encode(encoding)
        elif isinstance(content, (bytes, bytearray)):
            data = bytes(content)
        else:
            raise TypeError(
                f"File content must be text or bytes, got {type(content).__name__}"
            )
        relative = self.workspace.write_bytes(path, data, overwrite)
        self.logger.info("Wrote workspace file %s", relative)
        return relative

    def copy_file_to_workspace(
        self, source: str, path: str, overwrite: bool = True
    ) -> str:
        """Copy a file from the local file system into the workspace.

        Use this for files produced outside the workspace, for example in a
        temporary directory or the robot's output directory.

        :param source: Path of the local file to copy.
        :param path: Workspace-relative destination path.
        :param overwrite: Replace an existing workspace file.
        :return: The workspace-relative path that was written.
        :raises FileNotFoundError: The source file does not exist.
        :raises WorkspaceFileExistsError: The destination exists and
            ``overwrite`` is off.

        Robot Framework example:

        .. code-block:: robotframework

            Copy File To Workspace    ${OUTPUT_DIR}${/}report.xlsx    reports/report.xlsx

        Python example:

        .. code-block:: python

            sema4.copy_file_to_workspace("output/report.xlsx", "reports/report.xlsx")
        """
        local = Path(source).expanduser()
        if not local.is_file():
            raise FileNotFoundError(f"Source file {str(local)!r} does not exist")
        relative = self.workspace.write_bytes(path, local.read_bytes(), overwrite)
        self.logger.info("Copied %s to workspace file %s", source, relative)
        return relative

    def copy_file_from_workspace(
        self, path: str, target: str, overwrite: bool = True
    ) -> str:
        """Copy a workspace file to the local file system.

        :param path: Workspace-relative path of the file to copy.
        :param target: Local destination. When it is an existing directory the
            file keeps its name.
        :param overwrite: Replace an existing local file.
        :return: Absolute path of the copy.
        :raises WorkspaceFileNotFoundError: The workspace file does not exist.
        :raises FileExistsError: The target exists and ``overwrite`` is off.

        Robot Framework example:

        .. code-block:: robotframework

            ${copy}=    Copy File From Workspace    invoices/1234.pdf    ${OUTPUT_DIR}

        Python example:

        .. code-block:: python

            copy = sema4.copy_file_from_workspace("invoices/1234.pdf", "output")
        """
        data = self.workspace.read_bytes(path)
        local = Path(target).expanduser()
        if local.is_dir():
            local = (
                local
                / str(path).replace("\\", "/").rstrip("/").rsplit("/", maxsplit=1)[-1]
            )
        if local.exists() and not overwrite:
            raise FileExistsError(f"Target file {str(local)!r} already exists")
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(data)
        return str(local.resolve())

    def move_workspace_file(
        self, from_path: str, to_path: str, overwrite: bool = False
    ) -> str:
        """Move or rename a workspace file. Missing directories are created.

        :param from_path: Workspace-relative path of the file to move.
        :param to_path: Workspace-relative destination path.
        :param overwrite: Replace an existing destination file. Through the
            REST API this removes the old destination and then moves the file,
            which is two steps and not atomic.
        :return: The workspace-relative destination path.
        :raises WorkspaceFileNotFoundError: The source file does not exist.
        :raises WorkspaceFileExistsError: The destination exists and
            ``overwrite`` is off.

        Robot Framework example:

        .. code-block:: robotframework

            Move Workspace File    inbox/1234.pdf    processed/1234.pdf

        Python example:

        .. code-block:: python

            sema4.move_workspace_file("inbox/1234.pdf", "processed/1234.pdf")
        """
        relative = self.workspace.move_file(from_path, to_path, overwrite)
        self.logger.info("Moved workspace file %s to %s", from_path, relative)
        return relative

    def delete_workspace_file(self, path: str, missing_ok: bool = False) -> bool:
        """Delete a workspace file. Directories are never deleted.

        :param path: Workspace-relative path.
        :param missing_ok: Return ``False`` for a missing file instead of
            raising an error.
        :return: ``True`` when a file was deleted.
        :raises WorkspaceFileNotFoundError: The file does not exist and
            ``missing_ok`` is off.
        :raises WorkspacePathError: The path is a directory or not allowed.

        Robot Framework example:

        .. code-block:: robotframework

            Delete Workspace File    reports/draft.md    missing_ok=${TRUE}

        Python example:

        .. code-block:: python

            sema4.delete_workspace_file("reports/draft.md", missing_ok=True)
        """
        deleted = self.workspace.delete(path, missing_ok)
        if deleted:
            self.logger.info("Deleted workspace file %s", path)
        return deleted

    def _platform_meta(self) -> Any:
        # The ``sdk`` package exists only inside the platform sandbox.
        try:
            return importlib.import_module("sdk.meta")
        except ImportError as exc:
            raise NotOnPlatformError(
                "Project information comes from the platform SDK, which is only "
                "available inside a Sema4.ai sandbox"
            ) from exc

    def list_projects(self, include_archived: bool = False) -> list[dict[str, Any]]:
        """List the projects the current run can see. Works on the platform only.

        :param include_archived: Include archived projects.
        :return: One dictionary per project, exactly as the platform returns
            it. At the time of writing the keys are ``project_id``, ``name``,
            ``slug``, ``kind``, ``status`` and ``description``.
        :raises NotOnPlatformError: The platform SDK is not available.

        Robot Framework example:

        .. code-block:: robotframework

            ${projects}=    List Projects
            FOR    ${project}    IN    @{projects}
                Log    ${project}[name] (${project}[project_id])
            END

        Python example:

        .. code-block:: python

            for project in sema4.list_projects():
                print(project["name"], project["project_id"])
        """
        meta = self._platform_meta()
        return list(meta.tenant.list_projects(include_archived=include_archived))

    def get_project(
        self, project: str, include_archived: bool = False
    ) -> dict[str, Any]:
        """Return one project by its ID, slug or name. Works on the platform only.

        The ID and slug are compared exactly, the name without regard to case.

        :param project: Project ID, slug or name.
        :param include_archived: Also look among archived projects.
        :return: The project dictionary, as in ``List Projects``.
        :raises ProjectNotFoundError: No project matches, or several do.
        :raises NotOnPlatformError: The platform SDK is not available.

        Robot Framework example:

        .. code-block:: robotframework

            ${project}=    Get Project    Invoice processing
            Log    ${project}[description]

        Python example:

        .. code-block:: python

            project = sema4.get_project("Invoice processing")
            print(project["description"])
        """
        wanted = str(project).strip()
        if not wanted:
            raise ProjectNotFoundError("Project identifier is empty")
        projects = self.list_projects(include_archived=include_archived)
        for key in PROJECT_KEYS:
            if key == "name":
                matches = [
                    item
                    for item in projects
                    if str(item.get(key, "")).casefold() == wanted.casefold()
                ]
            else:
                matches = [item for item in projects if item.get(key) == wanted]
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                ids = ", ".join(str(item.get("project_id")) for item in matches)
                raise ProjectNotFoundError(
                    f"{len(matches)} projects have the {key} {wanted!r} ({ids}); "
                    "use the project ID"
                )
        raise ProjectNotFoundError(
            f"No project with the ID, slug or name {wanted!r} among "
            f"{len(projects)} visible projects"
        )

    # Workflows

    def list_workflows(self) -> list[Json]:
        """List the workflows of the project.

        :return: One dictionary per workflow, as the platform returns it. The
            keys automation code usually needs are ``workflow_id``, ``name``,
            ``description``, ``state`` and ``updated_at``.
        :raises Sema4AIError: The project API settings are missing.

        Robot Framework example:

        .. code-block:: robotframework

            ${workflows}=    List Workflows
            FOR    ${workflow}    IN    @{workflows}
                Log    ${workflow}[name] (${workflow}[workflow_id])
            END

        Python example:

        .. code-block:: python

            for workflow in sema4.list_workflows():
                print(workflow["name"], workflow["workflow_id"])
        """
        return self.api.list_workflows()

    def get_workflow(self, workflow: str) -> Json:
        """Return one workflow by its ID or name.

        :param workflow: Workflow ID, or its name compared without regard to case.
        :return: The workflow dictionary, as in ``List Workflows``.
        :raises NotFoundError: No workflow has that ID or name.
        :raises Sema4AIError: Several workflows share the name.

        Robot Framework example:

        .. code-block:: robotframework

            ${workflow}=    Get Workflow    Invoice processing
            Log    ${workflow}[workflow_id]

        Python example:

        .. code-block:: python

            workflow = sema4.get_workflow("Invoice processing")
        """
        return self.api.get_workflow(self._workflow_id(workflow))

    def _workflow_id(self, workflow: str) -> str:
        return self.api.resolve_workflow_id(workflow)

    # Work items

    def list_work_items(
        self,
        workflow: str | list[str] | None = None,
        status: str | list[str] | None = None,
        include_archived: bool = False,
        created_since: str | datetime | None = None,
        created_before: str | datetime | None = None,
        updated_since: str | datetime | None = None,
        updated_before: str | datetime | None = None,
        ended_since: str | datetime | None = None,
        ended_before: str | datetime | None = None,
    ) -> list[Json]:
        """List the work items of one workflow, of several, or of the whole project.

        :param workflow: Workflow ID or name, or a list of them (at most 100).
            Leave empty for every workflow.
        :param status: Only work items in this state, or in one of a list of
            states: ``queued``, ``running``, ``blocked``,
            ``waiting_for_children``, ``succeeded``, ``failed`` or ``cancelled``.
        :param include_archived: Include archived work items.
        :param created_since: Only work items created at or after this time,
            as a ``datetime`` or an ISO 8601 string.
        :param created_before: Only work items created before this time.
        :param updated_since: Only work items updated at or after this time.
        :param updated_before: Only work items updated before this time.
        :param ended_since: Only work items that ended at or after this time.
        :param ended_before: Only work items that ended before this time.
        :return: One dictionary per work item, as the platform returns it. The
            keys automation code usually needs are ``work_item_id``,
            ``workflow_definition_id``, ``title``, ``status``, ``outcome``,
            ``metadata``, ``active_flow_id``, ``last_error_message``,
            ``created_at`` and ``completed_at``.

        Robot Framework example:

        .. code-block:: robotframework

            ${failed}=    List Work Items    Invoice processing    status=failed
            FOR    ${item}    IN    @{failed}
                Log    ${item}[title]: ${item}[last_error_message]
            END

        Python example:

        .. code-block:: python

            failed = sema4.list_work_items("Invoice processing", status="failed")
            ended = sema4.list_work_items(status=["failed", "cancelled"])
        """
        filters: dict[str, Any] = {
            "status": _values(status) or None,
            "include_archived": include_archived,
            "created_since": _timestamp(created_since),
            "created_before": _timestamp(created_before),
            "updated_since": _timestamp(updated_since),
            "updated_before": _timestamp(updated_before),
            "ended_since": _timestamp(ended_since),
            "ended_before": _timestamp(ended_before),
        }
        workflow_ids = [self._workflow_id(item) for item in _values(workflow)]
        if len(workflow_ids) == 1:
            return self.api.list_work_items(workflow_ids[0], **filters)
        return self.api.list_work_items(workflow=workflow_ids or None, **filters)

    def get_work_item(self, workflow: str, work_item_id: str) -> Json:
        """Return one work item with its inputs, outputs and recent runs.

        :param workflow: Workflow ID or name the work item belongs to.
        :param work_item_id: ID of the work item.
        :return: The platform's detail object. ``work_item`` holds the record
            (``status``, ``title``, ``outcome``, ``last_error_message``),
            ``item`` the inputs (``payload``, ``metadata``, ``attachments``),
            ``outputs`` the outputs produced so far (``key``, ``value``,
            ``kind``) and ``recent_runs`` the runs that processed it.
        :raises NotFoundError: The workflow or the work item does not exist.

        Robot Framework example:

        .. code-block:: robotframework

            ${item}=    Get Work Item    Invoice processing    ${work_item_id}
            Log    ${item}[work_item][status]

        Python example:

        .. code-block:: python

            item = sema4.get_work_item("Invoice processing", work_item_id)
            print(item["work_item"]["status"], item["outputs"])
        """
        return self.api.get_work_item(self._workflow_id(workflow), work_item_id)

    def create_work_item(
        self,
        workflow: str,
        payload: Any = None,
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
        external_key: str | None = None,
    ) -> Json:
        """Submit one work item to a workflow.

        The work item starts right away. Use ``Wait For Work Item`` to wait for
        it, or ``Get Work Item Statuses`` to check on it later.

        :param workflow: Workflow ID or name.
        :param payload: Input of the work item: any JSON value, usually a
            dictionary matching the workflow's input schema.
        :param title: Title shown in the platform, at most 96 characters.
            Generated by the platform when left out.
        :param metadata: Extra key-value data kept with the work item.
        :param external_key: Your own identifier for the work item, at most
            200 characters. The platform refuses a key it has already seen for
            another work item of the workflow (``ApiError`` with status 409),
            which makes a retried submission safe.
        :return: The platform's detail object, as in ``Get Work Item``. The new
            work item's ID is ``work_item.work_item_id``.
        :raises ApiError: The platform refused the work item, for example
            because the payload does not match the workflow's input schema or
            the external key was used before.

        Robot Framework example:

        .. code-block:: robotframework

            ${created}=    Create Work Item    Invoice processing
            ...    payload=${invoice}    title=Invoice ${invoice}[number]
            Log    Submitted ${created}[work_item][work_item_id]

        Python example:

        .. code-block:: python

            created = sema4.create_work_item(
                "Invoice processing", payload=invoice, title=f"Invoice {invoice['number']}"
            )
            work_item_id = created["work_item"]["work_item_id"]
        """
        request = _create_request(payload, title, metadata, external_key)
        created = self.api.create_work_item(self._workflow_id(workflow), request)
        self.logger.info(
            "Created work item %s", created.get("work_item", {}).get("work_item_id")
        )
        return created

    def create_work_items(self, workflow: str, items: list[Json]) -> Json:
        """Submit many work items to a workflow in one go.

        :param workflow: Workflow ID or name.
        :param items: One dictionary per work item with the keys ``payload``,
            ``title``, ``metadata`` and ``external_key``, each optional, as in
            ``Create Work Item``.
        :return: A dictionary with ``submitted`` and ``failed`` counts and
            ``items``, one per input in order, each with ``index`` and either
            a ``receipt`` (``work_item_id``, ``flow_id``, ``status``,
            ``title``) or an ``error``. The receipts are what
            ``Wait For Work Items`` takes.

        More than 1000 items are sent in several requests. If a later request
        fails, the error's ``partial_result`` attribute holds this same
        dictionary for the items submitted so far. Give every item an
        ``external_key`` to make submitting the whole list again safe.

        Robot Framework example:

        .. code-block:: robotframework

            ${result}=    Create Work Items    Invoice processing    ${items}
            Should Be Equal As Integers    ${result}[failed]    0
            ${receipts}=    Evaluate    [i["receipt"] for i in $result["items"]]
            Wait For Work Items    Invoice processing    ${receipts}

        Python example:

        .. code-block:: python

            result = sema4.create_work_items(
                "Invoice processing",
                [{"payload": invoice, "title": invoice["number"]} for invoice in invoices],
            )
            receipts = [item["receipt"] for item in result["items"] if item.get("receipt")]
        """
        if not isinstance(items, (list, tuple)) or not items:
            raise Sema4AIError("Give a non-empty list of work items to create")
        requests = []
        for item in items:
            if not isinstance(item, dict):
                raise TypeError(
                    f"Each work item must be a dictionary, got {type(item).__name__}"
                )
            unknown = set(item) - {"payload", "title", "metadata", "external_key"}
            if unknown:
                raise Sema4AIError(
                    f"Unknown work item keys {sorted(unknown)}; use payload, title, "
                    "metadata and external_key"
                )
            requests.append(_create_request(**item))
        result = self.api.create_work_items(self._workflow_id(workflow), requests)
        self.logger.info(
            "Created %s work items, %s failed", result["submitted"], result["failed"]
        )
        return result

    def get_work_item_statuses(self, workflow: str, work_items: Any) -> Json:
        """Check the current status of submitted work items.

        :param workflow: Workflow ID or name.
        :param work_items: The work items to check: a list of what the other
            keywords return (receipts from ``Create Work Items``, detail objects
            from ``Create Work Item`` or ``Get Work Item``, records from
            ``List Work Items``) or of work item IDs. A single item is accepted
            too.
        :return: A dictionary with ``total``, ``terminal_count``,
            ``all_complete``, ``all_succeeded``, ``counts`` (per status) and
            ``items``, one per work item in order, each with ``work_item_id``,
            ``flow_id`` and ``status`` (``queued``, ``running``, ``succeeded``,
            ``failed``, ``cancelled`` or ``missing``).

        Robot Framework example:

        .. code-block:: robotframework

            ${statuses}=    Get Work Item Statuses    Invoice processing    ${receipts}
            Log    ${statuses}[counts]

        Python example:

        .. code-block:: python

            statuses = sema4.get_work_item_statuses("Invoice processing", receipts)
            if statuses["all_complete"]:
                ...
        """
        workflow_id = self._workflow_id(workflow)
        references = self._references(workflow_id, work_items)
        return self.api.poll_work_items(workflow_id, references)

    def wait_for_work_items(
        self,
        workflow: str,
        work_items: Any,
        timeout: float = 600.0,
        interval: float = 5.0,
    ) -> Json:
        """Wait until submitted work items have finished.

        :param workflow: Workflow ID or name.
        :param work_items: The work items to wait for, as in
            ``Get Work Item Statuses``.
        :param timeout: Seconds to wait before giving up.
        :param interval: Seconds between two status checks, more than 0.
        :return: The final statuses, as in ``Get Work Item Statuses``. Check
            ``all_succeeded`` or the ``counts``: a finished work item may have
            failed or been cancelled.
        :raises WaitTimeoutError: Not every work item finished in time.

        Robot Framework example:

        .. code-block:: robotframework

            ${result}=    Wait For Work Items    Invoice processing    ${receipts}
            ...    timeout=1800
            Should Be True    ${result}[all_succeeded]

        Python example:

        .. code-block:: python

            result = sema4.wait_for_work_items("Invoice processing", receipts, timeout=1800)
            assert result["all_succeeded"], result["counts"]
        """
        workflow_id = self._workflow_id(workflow)
        references = self._references(workflow_id, work_items)
        return self._wait(workflow_id, references, timeout, interval)

    def wait_for_work_item(
        self,
        workflow: str,
        work_item: Any,
        timeout: float = 600.0,
        interval: float = 5.0,
    ) -> Json:
        """Wait until one work item has finished and return it with its outputs.

        :param workflow: Workflow ID or name.
        :param work_item: The work item: its ID, or what ``Create Work Item``,
            ``Get Work Item`` or ``List Work Items`` returned for it.
        :param timeout: Seconds to wait before giving up.
        :param interval: Seconds between two status checks, more than 0.
        :return: The platform's detail object, as in ``Get Work Item``. Check
            ``work_item.status``: a finished work item may have failed or been
            cancelled.
        :raises WaitTimeoutError: The work item did not finish in time.

        Robot Framework example:

        .. code-block:: robotframework

            ${done}=    Wait For Work Item    Invoice processing    ${created}
            Should Be Equal    ${done}[work_item][status]    succeeded

        Python example:

        .. code-block:: python

            done = sema4.wait_for_work_item("Invoice processing", created)
            outputs = {output["key"]: output["value"] for output in done["outputs"]}
        """
        workflow_id = self._workflow_id(workflow)
        references = self._references(workflow_id, [work_item])
        self._wait(workflow_id, references, timeout, interval)
        return self.api.get_work_item(workflow_id, references[0][0])

    def _wait(
        self,
        workflow_id: str,
        references: list[tuple[str, str]],
        timeout: float,
        interval: float,
    ) -> Json:
        timeout, interval = float(timeout), float(interval)
        if interval <= 0:
            raise ValueError(
                f"The interval must be more than 0 seconds, got {interval}"
            )
        if timeout < 0:
            raise ValueError(f"The timeout cannot be negative, got {timeout}")
        deadline = time.monotonic() + timeout
        while True:
            result = self.api.poll_work_items(workflow_id, references)
            if result["all_complete"]:
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                pending = result["total"] - result["terminal_count"]
                raise WaitTimeoutError(
                    f"{pending} of {result['total']} work items still running after "
                    f"{timeout} seconds: {result['counts']}"
                )
            time.sleep(min(interval, remaining))

    def rerun_work_item(
        self,
        workflow: str,
        work_item_id: str,
        start: str = "beginning",
        confirmation_token: str | None = None,
    ) -> Json:
        """Run a work item again.

        :param workflow: Workflow ID or name.
        :param work_item_id: ID of the work item.
        :param start: ``beginning`` to run every step again, ``failed_step`` to
            continue from the step that failed, or ``output_check`` to repeat
            only the check of the outputs, without running any step, for
            example after a person added a missing output. The platform allows
            ``failed_step`` and ``output_check`` only for a work item whose last
            run failed.
        :param confirmation_token: Token that confirms a ``failed_step`` rerun
            which has to repeat a step that already completed. The platform
            refuses such a rerun with the error code
            ``WORK_ITEM_REPLAY_CONFIRMATION_REQUIRED`` and gives the token to
            send back; the error's ``details`` hold what the platform sent.
        :return: The platform's detail object, as in ``Get Work Item``. Its
            ``work_item.active_flow_id`` is the new run, which is what
            ``Wait For Work Item`` follows.
        :raises NotFoundError: The workflow or the work item does not exist.
        :raises ApiError: The work item cannot be rerun that way (status 409).

        Robot Framework example:

        .. code-block:: robotframework

            ${item}=    Rerun Work Item    Invoice processing    ${work_item_id}
            ...    start=failed_step

        Python example:

        .. code-block:: python

            item = sema4.rerun_work_item("Invoice processing", work_item_id, "failed_step")
        """
        result = self.api.rerun_work_item(
            self._workflow_id(workflow), work_item_id, start, confirmation_token
        )
        self.logger.info("Rerunning work item %s from %s", work_item_id, start)
        return result

    def cancel_work_item(
        self, workflow: str, work_item_id: str, reason: str | None = None
    ) -> Json:
        """Cancel a work item that is still being processed.

        The cancellation is final: the work item ends as ``cancelled``, together
        with the work it delegated. ``Rerun Work Item`` can start it again.

        :param workflow: Workflow ID or name.
        :param work_item_id: ID of the work item.
        :param reason: Why the work item is cancelled, at most 500 characters.
            The platform keeps it in the audit event of the cancellation.
        :return: A dictionary with ``work_item_id`` and
            ``cancellation_pending``, which is ``True`` while the platform is
            still interrupting the run. ``Wait For Work Item`` returns once the
            work item has ended.
        :raises NotFoundError: The workflow or the work item does not exist.
        :raises ApiError: The work item is not running, so there is nothing to
            cancel (status 409).

        Robot Framework example:

        .. code-block:: robotframework

            ${receipt}=    Cancel Work Item    Invoice processing    ${work_item_id}
            ...    reason=Sent twice by mistake

        Python example:

        .. code-block:: python

            sema4.cancel_work_item(
                "Invoice processing", work_item_id, reason="Sent twice by mistake"
            )
        """
        result = self.api.cancel_work_item(
            self._workflow_id(workflow), work_item_id, reason
        )
        self.logger.info("Cancelled work item %s", work_item_id)
        return result

    def archive_work_items(
        self, workflow: str, work_item_ids: str | list[str], archived: bool = True
    ) -> Json:
        """Archive work items, or bring archived ones back.

        :param workflow: Workflow ID or name.
        :param work_item_ids: One work item ID or a list of them.
        :param archived: ``True`` to archive, ``False`` to unarchive.
        :return: A dictionary with ``requested``, ``applied`` and ``failed``
            counts and ``results``, one per work item with ``work_item_id`` and
            an ``outcome`` of ``ok`` or ``not_found``.

        Robot Framework example:

        .. code-block:: robotframework

            ${result}=    Archive Work Items    Invoice processing    ${done_ids}
            Should Be Equal As Integers    ${result}[failed]    0

        Python example:

        .. code-block:: python

            sema4.archive_work_items("Invoice processing", done_ids)
        """
        ids = [work_item_ids] if isinstance(work_item_ids, str) else list(work_item_ids)
        result = self.api.archive_work_items(self._workflow_id(workflow), ids, archived)
        self.logger.info(
            "%s %s of %s work items",
            "Archived" if archived else "Unarchived",
            result["applied"],
            result["requested"],
        )
        return result

    def get_work_item_outputs(
        self,
        workflow: str,
        work_item_ids: str | list[str],
        output_keys: list[str] | None = None,
    ) -> dict[str, list[Json]]:
        """Read the current outputs of work items.

        :param workflow: Workflow ID or name.
        :param work_item_ids: One work item ID or a list of them.
        :param output_keys: Only these output keys. All of them when left out.
        :return: A dictionary from work item ID to its outputs, each with
            ``key``, ``value``, ``kind`` and ``produced_at``. A work item that
            has produced nothing yet maps to an empty list.
        :raises NotFoundError: A work item does not exist in the workflow.

        Robot Framework example:

        .. code-block:: robotframework

            ${outputs}=    Get Work Item Outputs    Invoice processing    ${work_item_id}
            FOR    ${output}    IN    @{outputs}[${work_item_id}]
                Log    ${output}[key] = ${output}[value]
            END

        Python example:

        .. code-block:: python

            outputs = sema4.get_work_item_outputs("Invoice processing", done_ids)
            for work_item_id, produced in outputs.items():
                values = {output["key"]: output["value"] for output in produced}
        """
        ids = [work_item_ids] if isinstance(work_item_ids, str) else list(work_item_ids)
        result = self.api.work_item_outputs(
            self._workflow_id(workflow), ids, output_keys
        )
        if result["missing_work_item_ids"]:
            raise NotFoundError(
                "No such work items in the workflow: "
                + ", ".join(str(item) for item in result["missing_work_item_ids"]),
                404,
            )
        return {
            str(entry.get("work_item_id")): list(entry.get("outputs") or [])
            for entry in result["work_items"]
        }

    def _references(self, workflow_id: str, work_items: Any) -> list[tuple[str, str]]:
        """Turn whatever names work items into ``(work_item_id, flow_id)`` pairs."""
        if isinstance(work_items, (str, dict)):
            work_items = [work_items]
        if not isinstance(work_items, (list, tuple)) or not work_items:
            raise Sema4AIError("Give at least one work item")
        references = []
        for item in work_items:
            if isinstance(item, str):
                item = self.api.get_work_item(workflow_id, item)
            references.append(status_reference(item))
        return references

    # Runs and tasks

    def list_runs(
        self, status: str | None = None, thread_id: str | None = None, limit: int = 100
    ) -> list[Json]:
        """List the most recent runs of the project's agent.

        :param status: Only runs in this state: ``queued``, ``running``,
            ``succeeded``, ``failed`` or ``cancelled``.
        :param thread_id: Only runs of this thread.
        :param limit: Most runs to return, at most 200. The platform does not
            page further back.
        :return: One dictionary per run, as the platform returns it: ``run_id``,
            ``thread_id``, ``status``, ``created_at``, ``started_at``,
            ``finished_at`` and ``run_metrics`` among others.

        Robot Framework example:

        .. code-block:: robotframework

            ${runs}=    List Runs    status=failed    limit=20

        Python example:

        .. code-block:: python

            runs = sema4.list_runs(status="failed", limit=20)
        """
        return self.api.list_runs(status, thread_id, limit)

    def get_run(self, run_id: str) -> Json:
        """Return one run of the project's agent.

        :param run_id: ID of the run.
        :return: The run dictionary, as in ``List Runs``. A run that is still
            queued has ``pending`` set.
        :raises NotFoundError: The run does not exist.

        Robot Framework example:

        .. code-block:: robotframework

            ${run}=    Get Run    ${run_id}
            Log    ${run}[status]

        Python example:

        .. code-block:: python

            run = sema4.get_run(run_id)
        """
        return self.api.get_run(run_id)

    def list_tasks(
        self, status: str | None = None, spawn_group_id: str | None = None
    ) -> list[Json]:
        """List the project's background tasks, which run workflow steps.

        :param status: Only tasks in this state: ``queued``, ``running``,
            ``succeeded``, ``failed``, ``cancelled`` or ``dead``.
        :param spawn_group_id: Only tasks of this spawn group.
        :return: One dictionary per task, as the platform returns it:
            ``task_id``, ``status``, ``task_kind``, ``work_item_id``,
            ``step_key``, ``attempt``, ``max_attempts``, ``error_message``,
            ``created_at`` and ``finished_at`` among others.

        Robot Framework example:

        .. code-block:: robotframework

            ${running}=    List Tasks    status=running
            ${count}=    Get Length    ${running}
            Log    ${count} tasks are running

        Python example:

        .. code-block:: python

            running = sema4.list_tasks(status="running")
        """
        return self.api.list_tasks(status, spawn_group_id)

    def get_task(self, task_id: str, attempts_limit: int = 50) -> Json:
        """Return one background task with its attempts.

        :param task_id: ID of the task.
        :param attempts_limit: Most attempts to include, at most 200.
        :return: A dictionary with ``task`` (as in ``List Tasks``) and
            ``attempts``, each with ``attempt``, ``outcome``, ``error_message``,
            ``started_at`` and ``finished_at``.
        :raises NotFoundError: The task does not exist.

        Robot Framework example:

        .. code-block:: robotframework

            ${task}=    Get Task    ${task_id}
            Log    ${task}[task][status]

        Python example:

        .. code-block:: python

            task = sema4.get_task(task_id)
            print(task["task"]["status"], len(task["attempts"]))
        """
        return self.api.get_task(task_id, attempts_limit)


def _values(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Return one value or a list of values as a list without empty entries."""
    if value is None:
        return []
    items = [value] if isinstance(value, str) else list(value)
    return [str(item).strip() for item in items if str(item or "").strip()]


def _timestamp(value: str | datetime | None) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _create_request(
    payload: Any = None,
    title: str | None = None,
    metadata: dict[str, Any] | None = None,
    external_key: str | None = None,
) -> Json:
    request: Json = {}
    if payload is not None:
        request["payload"] = payload
    if title is not None:
        if len(str(title)) > 96:
            raise Sema4AIError("A work item title is at most 96 characters")
        request["title"] = str(title)
    if metadata is not None:
        if not isinstance(metadata, dict):
            raise TypeError(
                f"Work item metadata must be a dictionary, got {type(metadata).__name__}"
            )
        request["metadata"] = metadata
    if external_key is not None:
        if not 1 <= len(str(external_key)) <= 200:
            raise Sema4AIError("A work item external key is 1 to 200 characters")
        request["external_key"] = str(external_key)
    return request
