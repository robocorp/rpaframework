"""Workflows, work items, runs and background tasks of a Sema4.ai project.

Thin operations over the project-scoped REST API. Every method returns the
platform's own JSON objects; the library on top of this module turns them into
keywords and adds the conveniences (workflow names, waiting).
"""

import logging
import urllib.parse
import uuid
from typing import Any

from .client import ProjectApiClient
from .errors import NotFoundError, Sema4AIError

Json = dict[str, Any]

# Page sizes and limits stated by the OpenAPI document.
WORKFLOW_PAGE = 500
WORK_ITEM_PAGE = 500
WORK_ITEM_MAX_OFFSET = 10_000
TASK_PAGE = 500
TASK_MAX_OFFSET = 10_000
RUN_LIMIT = 200
CREATE_BATCH = 1000
POLL_BATCH = 1000
ARCHIVE_BATCH = 500
OUTPUTS_BATCH = 200

WORKFLOW_FILTER_MAX = 100
CANCEL_REASON_MAX = 500

RERUN_STARTS = ("beginning", "failed_step", "output_check")

logger = logging.getLogger(__name__)


def is_uuid(value: str) -> bool:
    """Tell whether a string is a UUID, which the API uses for every identifier."""
    try:
        uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def quoted(value: Any, what: str) -> str:
    """Return a non-empty identifier, URL-quoted for use in a path."""
    text = str(value or "").strip()
    if not text:
        raise Sema4AIError(f"A {what} is required")
    return urllib.parse.quote(text, safe="")


def chunks(items: list[Any], size: int) -> list[list[Any]]:
    """Split a list into consecutive lists of at most ``size`` items."""
    return [items[index : index + size] for index in range(0, len(items), size)]


def status_reference(item: Any) -> tuple[str, str]:
    """Return the ``(work_item_id, flow_id)`` pair a work item status check needs.

    Accepts what the other operations return: a submission receipt or status
    item (``work_item_id`` and ``flow_id``), a work item record
    (``active_flow_id`` or ``latest_flow_id``) or a detail object that nests the
    record under ``work_item``.
    """
    if not isinstance(item, dict):
        raise TypeError(
            "A work item reference must be a dictionary with 'work_item_id' and a "
            f"flow id, got {type(item).__name__}"
        )
    nested = item.get("work_item")
    record: dict[str, Any] = nested if isinstance(nested, dict) else item
    work_item_id = str(record.get("work_item_id") or "")
    flow_id = str(
        item.get("flow_id")
        or record.get("flow_id")
        or record.get("active_flow_id")
        or record.get("latest_flow_id")
        or ""
    )
    if not work_item_id or not flow_id:
        raise Sema4AIError(
            f"Work item reference lacks a work_item_id or flow_id: {sorted(item)}"
        )
    return work_item_id, flow_id


class ProjectApi:
    """Workflows, work items, runs and tasks of one project."""

    def __init__(self, client: ProjectApiClient):
        self.client = client

    def __repr__(self) -> str:
        return f"ProjectApi({self.client.project_url!r})"

    # Workflows

    def list_workflows(self) -> list[Json]:
        """Return every accepted workflow of the project."""
        return list(
            self.client.pages("workflows", "workflows", page_size=WORKFLOW_PAGE)
        )

    def get_workflow(self, workflow_id: str) -> Json:
        """Return one workflow by its ID."""
        path = f"workflows/{quoted(workflow_id, 'workflow ID')}"
        return self._unwrap(self.client.json("GET", path), "workflow")

    def resolve_workflow_id(self, workflow: str) -> str:
        """Turn a workflow ID or name into the workflow ID.

        An ID is returned as given. A name is looked up among the project's
        workflows without regard to case.
        """
        wanted = str(workflow or "").strip()
        if not wanted:
            raise Sema4AIError("A workflow ID or name is required")
        if is_uuid(wanted):
            return wanted
        matches = [
            item
            for item in self.list_workflows()
            if str(item.get("name", "")).casefold() == wanted.casefold()
        ]
        if len(matches) == 1:
            return str(matches[0]["workflow_id"])
        if matches:
            ids = ", ".join(str(item.get("workflow_id")) for item in matches)
            raise Sema4AIError(
                f"{len(matches)} workflows are named {wanted!r} ({ids}); use the ID"
            )
        raise NotFoundError(f"No workflow named {wanted!r} in the project", 404)

    # Work items

    def list_work_items(
        self, workflow_id: str | None = None, **filters: Any
    ) -> list[Json]:
        """Return the work items of one workflow, or of the whole project.

        The ``status`` and ``workflow`` filters take one value or a list of
        them; the API reads a list as comma-separated values.
        """
        path = "work-items"
        if workflow_id:
            path = f"workflows/{quoted(workflow_id, 'workflow ID')}/work-items"
        workflows = filters.get("workflow")
        if (
            isinstance(workflows, (list, tuple))
            and len(workflows) > WORKFLOW_FILTER_MAX
        ):
            raise Sema4AIError(
                f"At most {WORKFLOW_FILTER_MAX} workflows can be listed at once, "
                f"not {len(workflows)}"
            )
        for key in ("status", "workflow"):
            value = filters.get(key)
            if isinstance(value, (list, tuple)):
                filters[key] = ",".join(str(item) for item in value) or None
        return list(
            self.client.pages(
                path,
                "work_items",
                filters,
                page_size=WORK_ITEM_PAGE,
                max_offset=WORK_ITEM_MAX_OFFSET,
            )
        )

    def _work_items(self, workflow_id: str, suffix: str = "") -> str:
        return f"workflows/{quoted(workflow_id, 'workflow ID')}/work-items{suffix}"

    def get_work_item(self, workflow_id: str, work_item_id: str) -> Json:
        """Return the detail object of one work item."""
        path = self._work_items(workflow_id, f"/{quoted(work_item_id, 'work item ID')}")
        return self.client.json("GET", path)

    def create_work_item(self, workflow_id: str, request: Json) -> Json:
        """Create one work item and return its detail object."""
        created = self.client.json(
            "POST", self._work_items(workflow_id), payload=request
        )
        return self._unwrap(created, "work_item")

    def create_work_items(self, workflow_id: str, requests: list[Json]) -> Json:
        """Create many work items, in batches the API accepts, and merge the results."""
        if not requests:
            raise Sema4AIError("No work items to create")
        merged: Json = {"submitted": 0, "failed": 0, "items": []}
        base = 0
        for batch in chunks(requests, CREATE_BATCH):
            try:
                result = self.client.json(
                    "POST",
                    self._work_items(workflow_id, "/batch"),
                    payload={"items": batch},
                )
            except Sema4AIError as exc:
                # Work items of the earlier batches exist; hand their receipts
                # over so the caller does not have to submit them again.
                exc.partial_result = merged
                exc.args = (
                    f"{exc.args[0] if exc.args else exc}. {merged['submitted']} of "
                    f"{len(requests)} work items were submitted before this "
                    "failure; their receipts are in the error's 'partial_result'",
                    *exc.args[1:],
                )
                raise
            merged["submitted"] += int(result.get("submitted") or 0)
            merged["failed"] += int(result.get("failed") or 0)
            for outcome in result.get("items") or []:
                outcome = dict(outcome)
                outcome["index"] = base + int(outcome.get("index") or 0)
                merged["items"].append(outcome)
            for key in ("project_id", "workflow_id"):
                if key in result:
                    merged[key] = result[key]
            if result.get("aborted") is not None:
                merged["aborted"] = result["aborted"]
            base += len(batch)
        return merged

    def poll_work_items(
        self, workflow_id: str, references: list[tuple[str, str]], detail: bool = True
    ) -> Json:
        """Return the current status of submitted work item flows.

        ``references`` are ``(work_item_id, flow_id)`` pairs; the result's items
        keep their order through ``index``.
        """
        if not references:
            raise Sema4AIError("No work items to check")
        merged: Json = {
            "total": 0,
            "counts": {},
            "terminal_count": 0,
            "all_complete": True,
            "all_succeeded": True,
            "items": [] if detail else None,
        }
        base = 0
        for batch in chunks(references, POLL_BATCH):
            payload = {
                "detail": detail,
                "items": [
                    {"index": base + index, "work_item_id": work_item, "flow_id": flow}
                    for index, (work_item, flow) in enumerate(batch)
                ],
            }
            result = self.client.json(
                "POST", self._work_items(workflow_id, "/poll"), payload=payload
            )
            merged["total"] += int(result.get("total") or 0)
            merged["terminal_count"] += int(result.get("terminal_count") or 0)
            merged["all_complete"] &= bool(result.get("all_complete"))
            merged["all_succeeded"] &= bool(result.get("all_succeeded"))
            for status, count in (result.get("counts") or {}).items():
                merged["counts"][status] = merged["counts"].get(status, 0) + int(count)
            if detail:
                merged["items"].extend(result.get("items") or [])
            base += len(batch)
        return merged

    def rerun_work_item(
        self,
        workflow_id: str,
        work_item_id: str,
        start: str = "beginning",
        confirmation_token: str | None = None,
    ) -> Json:
        """Run a work item again and return its detail object."""
        if start not in RERUN_STARTS:
            raise Sema4AIError(
                f"Rerun start must be one of {', '.join(RERUN_STARTS)}, not {start!r}"
            )
        path = self._work_items(
            workflow_id, f"/{quoted(work_item_id, 'work item ID')}/rerun"
        )
        query = {"start": start, "confirmation_token": confirmation_token or None}
        result = self.client.json("POST", path, query, body=b"")
        return self._unwrap(result, "work_item")

    def cancel_work_item(
        self, workflow_id: str, work_item_id: str, reason: str | None = None
    ) -> Json:
        """Cancel a running work item for good and return the platform's receipt."""
        reason = str(reason).strip() if reason is not None else ""
        if len(reason) > CANCEL_REASON_MAX:
            raise Sema4AIError(
                f"A cancellation reason can be at most {CANCEL_REASON_MAX} "
                f"characters, not {len(reason)}"
            )
        path = self._work_items(
            workflow_id, f"/{quoted(work_item_id, 'work item ID')}/cancel"
        )
        # The API refuses an empty body, so a missing reason is sent as null.
        return self.client.json("POST", path, payload={"reason": reason or None})

    def archive_work_items(
        self, workflow_id: str, work_item_ids: list[str], archived: bool = True
    ) -> Json:
        """Archive or unarchive work items and return the merged outcome."""
        if not work_item_ids:
            raise Sema4AIError("No work items to archive")
        merged: Json = {
            "archived": archived,
            "requested": 0,
            "applied": 0,
            "failed": 0,
            "results": [],
        }
        for batch in chunks(work_item_ids, ARCHIVE_BATCH):
            result = self.client.json(
                "PATCH",
                self._work_items(workflow_id),
                payload={"work_item_ids": batch, "archived": archived},
            )
            for key in ("requested", "applied", "failed"):
                merged[key] += int(result.get(key) or 0)
            merged["results"].extend(result.get("results") or [])
        return merged

    def work_item_outputs(
        self,
        workflow_id: str,
        work_item_ids: list[str],
        output_keys: list[str] | None = None,
    ) -> Json:
        """Return the current outputs of work items, merged over API batches."""
        if not work_item_ids:
            raise Sema4AIError("No work items to read outputs for")
        merged: Json = {"work_items": [], "missing_work_item_ids": []}
        for batch in chunks(work_item_ids, OUTPUTS_BATCH):
            payload: Json = {"work_item_ids": batch}
            if output_keys:
                payload["output_keys"] = list(output_keys)
            result = self.client.json(
                "POST", self._work_items(workflow_id, "/outputs/batch"), payload=payload
            )
            merged["work_items"].extend(result.get("work_items") or [])
            merged["missing_work_item_ids"].extend(
                result.get("missing_work_item_ids") or []
            )
        return merged

    # Runs and tasks

    def list_runs(
        self,
        status: str | None = None,
        thread_id: str | None = None,
        limit: int = 100,
    ) -> list[Json]:
        """Return the most recent project runs; the API pages no further."""
        if not 1 <= int(limit) <= RUN_LIMIT:
            raise Sema4AIError(f"Run limit must be between 1 and {RUN_LIMIT}")
        page = self.client.json(
            "GET", "runs", {"status": status, "thread_id": thread_id, "limit": limit}
        )
        return [item for item in page.get("runs") or [] if isinstance(item, dict)]

    def get_run(self, run_id: str) -> Json:
        """Return one project run."""
        path = f"runs/{quoted(run_id, 'run ID')}"
        return self._unwrap(self.client.json("GET", path), "run")

    def list_tasks(
        self, status: str | None = None, spawn_group_id: str | None = None
    ) -> list[Json]:
        """Return the project's background tasks."""
        return list(
            self.client.pages(
                "tasks",
                "tasks",
                {"status": status, "spawn_group_id": spawn_group_id},
                page_size=TASK_PAGE,
                max_offset=TASK_MAX_OFFSET,
            )
        )

    def get_task(self, task_id: str, attempts_limit: int = 50) -> Json:
        """Return one background task with its attempts."""
        path = f"tasks/{quoted(task_id, 'task ID')}"
        return self.client.json("GET", path, {"attempts_limit": attempts_limit})

    @staticmethod
    def _unwrap(payload: Json, key: str) -> Json:
        value = payload.get(key)
        if not isinstance(value, dict):
            raise Sema4AIError(f"The platform's response has no {key!r} object")
        return value
