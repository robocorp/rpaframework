"""Exceptions raised by the ``RPA.Sema4AI`` library."""

from typing import Any


class Sema4AIError(RuntimeError):
    """Base class for every error the library raises on purpose.

    ``partial_result`` is set when ``Create Work Items`` fails after some of its
    batches went through: it is the result for the work items submitted so far.
    """

    partial_result: dict[str, Any] | None = None


class NotOnPlatformError(Sema4AIError):
    """The operation needs the Sema4.ai platform runtime, and it is not available."""


class ApiError(Sema4AIError):
    """The project REST API answered a request with an error.

    ``status`` is the HTTP status code, ``code`` the platform's machine-readable
    error code (such as ``INFRA_NOT_FOUND``) and ``request_id`` the platform's
    identifier of the request, when it gave one. ``details`` holds the entries
    the platform added to the error, as it sent them; it is empty for most errors.
    """

    def __init__(
        self,
        message: str,
        status: int = 0,
        code: str = "",
        request_id: str = "",
        details: list[Any] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.request_id = request_id
        self.details = list(details or [])


class NotFoundError(ApiError, LookupError):
    """No workflow, work item, run or task exists with the given identifier."""


class WaitTimeoutError(Sema4AIError, TimeoutError):
    """Work items did not finish within the time allowed."""


class WorkspacePathError(Sema4AIError, ValueError):
    """A workspace path is empty, absolute, leaves the workspace or is protected."""


class WorkspaceFileNotFoundError(Sema4AIError, FileNotFoundError):
    """The workspace path does not exist."""


class WorkspaceFileExistsError(Sema4AIError, FileExistsError):
    """The workspace path already exists and overwriting was not allowed."""


class ProjectNotFoundError(Sema4AIError, LookupError):
    """No project, or more than one project, matches the given identifier."""
