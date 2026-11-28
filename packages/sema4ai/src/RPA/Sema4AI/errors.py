"""Exceptions raised by the ``RPA.Sema4AI`` library."""


class Sema4AIError(RuntimeError):
    """Base class for every error the library raises on purpose."""


class NotOnPlatformError(Sema4AIError):
    """The operation needs the Sema4.ai platform runtime, and it is not available."""


class ApiError(Sema4AIError):
    """The project REST API answered a request with an error.

    ``status`` is the HTTP status code, ``code`` the platform's machine-readable
    error code (such as ``INFRA_NOT_FOUND``) and ``request_id`` the platform's
    identifier of the request, when it gave one.
    """

    def __init__(
        self, message: str, status: int = 0, code: str = "", request_id: str = ""
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.request_id = request_id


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
