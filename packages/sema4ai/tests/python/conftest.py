"""A local stand-in for the project REST API, shared by the test modules.

The stand-in follows the published OpenAPI document (paths, query parameters,
bodies, the listing page shapes and the error payload), plus the behaviours
observed on the live service that the library handles. How the real service
behaves beyond that is not covered here.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from RPA.Sema4AI import Sema4AI
from RPA.Sema4AI.workspace import WORKSPACE_ROOT_ENV

PROJECT = "712acb53-ec27-423c-947b-8828bec317d7"
KEY = "bppk_test_0123456789abcdef"
PROJECT_PREFIX = f"/api/v1/project-api/projects/{PROJECT}"
PREFIX = f"{PROJECT_PREFIX}/vfs"

WORKFLOW = "0f8b1b3e-5d4c-4a2b-9c1d-2e3f4a5b6c7d"
OTHER_WORKFLOW = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
TWIN_A = "2b3c4d5e-6f7a-4b8c-9d0e-1f2a3b4c5d6e"
TWIN_B = "3c4d5e6f-7a8b-4c9d-0e1f-2a3b4c5d6e7f"
RUN = "4d5e6f7a-8b9c-4d0e-1f2a-3b4c5d6e7f80"
TASK = "5e6f7a8b-9c0d-4e1f-2a3b-4c5d6e7f8091"
STAMP = "2026-11-20T10:00:00Z"
REPLAY_TOKEN = "replay-token-1"
WORK_ITEM_STATUSES = {
    "queued",
    "running",
    "blocked",
    "waiting_for_children",
    "succeeded",
    "failed",
    "cancelled",
}


def record(work_item_id, workflow_id=WORKFLOW, status="succeeded", **extra):
    base = {
        "work_item_id": work_item_id,
        "tenant_id": "t",
        "project_id": PROJECT,
        "workflow_definition_id": workflow_id,
        "work_item_path": f".blockparty/work_items/{work_item_id}",
        "item_path": f".blockparty/work_items/{work_item_id}/item.json",
        "system_path": f".blockparty/work_items/{work_item_id}/system.json",
        "created_via": "project_api",
        "created_by_actor_id": "key",
        "created_by_actor_type": "project_api_key",
        "status": status,
        "outcome": status if status in ("succeeded", "failed") else None,
        "title": f"Item {work_item_id[:4]}",
        "metadata": {},
        "active_flow_id": f"flow-{work_item_id}",
        "latest_flow_id": f"flow-{work_item_id}",
        "archived_at": None,
        "last_error_message": None,
        "created_at": STAMP,
        "updated_at": STAMP,
    }
    base.update(extra)
    return base


class FakeProjectApi:
    def __init__(self):
        self.files = {
            "notes.txt": b"hello",
            "reports/summary.md": b"All matched.",
            "reports/2026/q3.csv": b"a,b\n1,2\n",
            ".blockparty/workflows/run.workflow.json": b"{}",
        }
        self.workflows = [
            self.workflow(WORKFLOW, "Invoice processing"),
            self.workflow(OTHER_WORKFLOW, "Expense audit"),
            self.workflow(TWIN_A, "Twin"),
            self.workflow(TWIN_B, "twin"),
        ]
        self.work_items = {}
        self.replay_needs_confirmation = set()
        self.cancel_reasons = {}
        self.outputs = {}
        self.inputs = {}
        for index, (status, workflow) in enumerate(
            [
                ("succeeded", WORKFLOW),
                ("failed", WORKFLOW),
                ("running", WORKFLOW),
                ("succeeded", OTHER_WORKFLOW),
            ]
        ):
            work_item_id = f"{index:08d}-aaaa-4bbb-8ccc-dddddddddddd"
            self.work_items[work_item_id] = record(work_item_id, workflow, status)
            self.outputs[work_item_id] = (
                [self.output("total", 12 + index)] if status == "succeeded" else []
            )
            self.inputs[work_item_id] = {"payload": {"number": index}, "metadata": {}}
        self.work_items["00000001-aaaa-4bbb-8ccc-dddddddddddd"]["archived_at"] = None
        self.runs = [
            {
                "run_id": RUN,
                "project_id": PROJECT,
                "thread_id": "thread-1",
                "status": "succeeded",
                "created_at": STAMP,
            },
            {
                "run_id": "run-2",
                "project_id": PROJECT,
                "thread_id": "thread-1",
                "status": "failed",
                "created_at": STAMP,
            },
        ]
        self.tasks = [
            {"task_id": TASK, "status": "succeeded", "task_kind": "workflow_step"},
            {"task_id": "task-2", "status": "running", "task_kind": "workflow_step"},
            {"task_id": "task-3", "status": "failed", "task_kind": "workflow_step"},
        ]
        self.attempts = {TASK: [{"attempt": 1, "outcome": "succeeded"}]}
        self.external_keys = set()
        self.requests = []
        self.bodies = []
        self.fail_with = None
        self.redirect = None  # (status, location) answered to every request
        self.fail_batch_from = None  # 1-based number of the first failing batch call
        self.batch_calls = 0
        self.respond_raw = None
        self.finish_after_polls = None
        self.polls = 0
        self.created = 0

    @staticmethod
    def workflow(workflow_id, name):
        return {
            "workflow_id": workflow_id,
            "project_id": PROJECT,
            "name": name,
            "description": f"{name} workflow",
            "state": "accepted",
            "active_version_id": "v1",
            "active_version_number": 1,
            "active_version": None,
            "canonical_workflow": None,
            "created_at": STAMP,
            "updated_at": STAMP,
        }

    @staticmethod
    def output(key, value):
        return {
            "key": key,
            "kind": "number",
            "value": value,
            "source_path": "x",
            "produced_at": STAMP,
        }

    def detail(self, work_item_id):
        item = self.work_items[work_item_id]
        return {
            "work_item": item,
            "item": {"work_item_id": work_item_id, **self.inputs[work_item_id]},
            "system": {"work_item_id": work_item_id, "status": item["status"]},
            "output_slots": [],
            "outputs": self.outputs[work_item_id],
            "outputs_path": "x",
            "missing_required_output_keys": [],
            "output_validation_status": "not_configured",
            "output_history_prefix": "x",
            "recent_runs": [],
            "current_snapshot_id": "snap",
        }

    def create(self, workflow_id, request):
        self.created += 1
        work_item_id = f"{self.created:08d}-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        self.work_items[work_item_id] = record(
            work_item_id,
            workflow_id,
            "queued",
            title=request.get("title") or f"Generated {self.created}",
            metadata=request.get("metadata") or {},
        )
        self.inputs[work_item_id] = {
            "payload": request.get("payload"),
            "metadata": request.get("metadata") or {},
        }
        self.outputs[work_item_id] = []
        return work_item_id

    def directories(self):
        found = set()
        for path in self.files:
            parts = path.split("/")[:-1]
            for index in range(1, len(parts) + 1):
                found.add("/".join(parts[:index]))
        return found

    def entries(self, prefix, recursive):
        result = []
        for path in sorted(self.directories()):
            result.append({"path": path, "kind": "directory"})
        for path, data in sorted(self.files.items()):
            result.append(
                {
                    "path": path,
                    "kind": "file",
                    "size_bytes": len(data),
                    "sha256": "ab" * 32,
                }
            )
        result.append(
            {"path": "link", "kind": "symlink", "symlink_target": "notes.txt"}
        )
        if prefix:
            # As observed on the live service: a prefix naming a file returns that
            # file, and a prefix that does not exist returns an empty page.
            result = [
                e
                for e in result
                if e["path"].startswith(prefix + "/")
                or (e["path"] == prefix and e["kind"] == "file")
            ]
        if not recursive:
            depth = prefix.count("/") + 2 if prefix else 1
            result = [e for e in result if e["path"].count("/") + 1 == depth]
        return result


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, status, payload=None, raw=None):
            body = raw if raw is not None else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header(
                "Content-Type",
                "application/octet-stream" if raw is not None else "application/json",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status, code, message, details=None):
            self._send(
                status,
                {
                    "code": code,
                    "message": message,
                    "request_id": "req-123",
                    "details": details,
                },
            )

        def _handle(self):
            url = urlsplit(self.path)
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            state.requests.append(
                (self.command, url.path, query, self.headers.get("Authorization"))
            )
            state.bodies.append(json.loads(body) if body[:1] in (b"{", b"[") else body)
            if self.headers.get("Authorization") != f"Bearer {KEY}":
                return self._error(401, "INFRA_UNAUTHORIZED", "Invalid API key")
            if state.fail_with:
                return self._error(*state.fail_with)
            if state.redirect:
                self.send_response(state.redirect[0])
                self.send_header("Location", state.redirect[1])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return None
            if state.respond_raw:
                return self._send(state.respond_raw[0], raw=state.respond_raw[1])
            if url.path.startswith(PREFIX + "/"):
                return self._vfs(url.path[len(PREFIX) + 1 :], query, body)
            if url.path.startswith(PROJECT_PREFIX + "/"):
                parts = [
                    unquote(p) for p in url.path[len(PROJECT_PREFIX) + 1 :].split("/")
                ]
                return self._project(parts, query, body)
            return self._error(404, "INFRA_NOT_FOUND", "Not Found")

        def _vfs(self, operation, query, body):
            if self.command == "GET" and operation == "entries":
                found = state.entries(
                    query.get("prefix"), query.get("recursive", "true") == "true"
                )
                limit, offset = (
                    int(query.get("limit", 1000)),
                    int(query.get("offset", 0)),
                )
                page = found[offset : offset + limit]
                return self._send(
                    200,
                    {
                        "snapshot_id": "s",
                        "entries": page,
                        "limit": limit,
                        "offset": offset,
                        "has_more": offset + limit < len(found),
                    },
                )
            changed = []
            if operation == "files" and self.command in ("PUT", "DELETE"):
                changed = [query["path"]]
            elif operation == "files/move" and self.command == "POST":
                changed = list(json.loads(body).values())
            for path in changed:
                if path.split("/")[0] == ".blockparty":
                    return self._error(
                        400,
                        "INFRA_VALIDATION_FAILED",
                        f"system-managed paths cannot be edited via VFS APIs: {path}",
                    )
            if operation == "files" and self.command == "GET":
                if query["path"] not in state.files:
                    return self._error(404, "INFRA_NOT_FOUND", "File not found")
                return self._send(200, raw=state.files[query["path"]])
            if operation == "files" and self.command == "PUT":
                if not body:
                    return self._error(
                        422, "INFRA_VALIDATION_FAILED", "Upload payload is empty."
                    )
                state.files[query["path"]] = body
                return self._send(201, {"path": query["path"], "size_bytes": len(body)})
            if operation == "files" and self.command == "DELETE":
                if query["path"] not in state.files:
                    return self._error(404, "INFRA_NOT_FOUND", "File not found")
                del state.files[query["path"]]
                return self._send(200, {"path": query["path"]})
            if operation == "files/move" and self.command == "POST":
                move = json.loads(body)
                if move["from"] not in state.files:
                    return self._error(404, "INFRA_NOT_FOUND", "File not found")
                if move["to_path"] in state.files:
                    return self._error(
                        409, "INFRA_CONFLICT", "destination is occupied."
                    )
                state.files[move["to_path"]] = state.files.pop(move["from"])
                return self._send(
                    200, {"from_path": move["from"], "to_path": move["to_path"]}
                )
            return self._error(404, "INFRA_NOT_FOUND", "Not Found")

        def _page(self, items, query, key, max_offset, has_more=True):
            limit, offset = int(query.get("limit", 100)), int(query.get("offset", 0))
            if offset > max_offset or limit < 1:
                return self._error(422, "INFRA_VALIDATION_FAILED", "bad paging")
            page = items[offset : offset + limit]
            payload = {key: page, "limit": limit, "offset": offset}
            if has_more:
                payload["has_more"] = offset + limit < len(items)
            return self._send(200, payload)

        def _work_item_list(self, items, query):
            # Both filters are comma-separated lists, as observed on the live service.
            if query.get("status"):
                statuses = query["status"].split(",")
                if not set(statuses) <= WORK_ITEM_STATUSES:
                    return self._error(
                        422, "INFRA_VALIDATION_FAILED", "Request validation failed."
                    )
                items = [i for i in items if i["status"] in statuses]
            if query.get("workflow"):
                wanted = query["workflow"].split(",")
                items = [i for i in items if i["workflow_definition_id"] in wanted]
            if query.get("ended_since"):
                items = [
                    i
                    for i in items
                    if (i.get("completed_at") or "") >= query["ended_since"]
                ]
            if query.get("include_archived", "false") != "true":
                items = [i for i in items if not i.get("archived_at")]
            return self._page(items, query, "work_items", 10000)

        def _project(self, parts, query, body):
            payload = json.loads(body) if body else None
            command = self.command
            if parts == ["workflows"] and command == "GET":
                return self._page(state.workflows, query, "workflows", 100000)
            if parts == ["work-items"] and command == "GET":
                return self._work_item_list(list(state.work_items.values()), query)
            if parts == ["runs"] and command == "GET":
                runs = state.runs
                if query.get("status"):
                    runs = [r for r in runs if r["status"] == query["status"]]
                if query.get("thread_id"):
                    runs = [r for r in runs if r["thread_id"] == query["thread_id"]]
                limit = int(query.get("limit", 100))
                if not 1 <= limit <= 200:
                    return self._error(422, "INFRA_VALIDATION_FAILED", "bad limit")
                return self._send(200, {"runs": runs[:limit]})
            if parts[0] == "runs" and len(parts) == 2 and command == "GET":
                for run in state.runs:
                    if run["run_id"] == parts[1]:
                        return self._send(200, {"run": run})
                return self._error(404, "INFRA_NOT_FOUND", "Run not found")
            if parts == ["tasks"] and command == "GET":
                tasks = state.tasks
                if query.get("status"):
                    tasks = [t for t in tasks if t["status"] == query["status"]]
                return self._page(tasks, query, "tasks", 10000, has_more=False)
            if parts[0] == "tasks" and len(parts) == 2 and command == "GET":
                for task in state.tasks:
                    if task["task_id"] == parts[1]:
                        attempts = state.attempts.get(parts[1], [])
                        limit = int(query.get("attempts_limit", 50))
                        return self._send(
                            200, {"task": task, "attempts": attempts[:limit]}
                        )
                return self._error(404, "INFRA_NOT_FOUND", "Task not found")
            if parts[0] != "workflows" or len(parts) < 2:
                return self._error(404, "INFRA_NOT_FOUND", "Not Found")
            workflow_id = parts[1]
            if not any(w["workflow_id"] == workflow_id for w in state.workflows):
                return self._error(404, "INFRA_NOT_FOUND", "Workflow not found")
            rest = parts[2:]
            if not rest and command == "GET":
                workflow = next(
                    w for w in state.workflows if w["workflow_id"] == workflow_id
                )
                return self._send(200, {"workflow": workflow})
            if rest[:1] != ["work-items"]:
                return self._error(404, "INFRA_NOT_FOUND", "Not Found")
            rest = rest[1:]
            owned = {
                k: v
                for k, v in state.work_items.items()
                if v["workflow_definition_id"] == workflow_id
            }
            if not rest and command == "GET":
                return self._work_item_list(list(owned.values()), query)
            if not rest and command == "POST":
                if not isinstance(payload, dict):
                    return self._error(422, "INFRA_VALIDATION_FAILED", "bad body")
                key = payload.get("external_key")
                if key and key in state.external_keys:
                    # As observed on the live service.
                    return self._error(
                        409,
                        "INFRA_CONFLICT",
                        "The submission key is already associated with a different "
                        "Work Item submission.",
                    )
                if key:
                    state.external_keys.add(key)
                work_item_id = state.create(workflow_id, payload)
                return self._send(201, {"work_item": state.detail(work_item_id)})
            if not rest and command == "PATCH":
                ids = payload["work_item_ids"]
                if not 1 <= len(ids) <= 500:
                    return self._error(422, "INFRA_VALIDATION_FAILED", "too many")
                results = []
                for work_item_id in ids:
                    if work_item_id in owned:
                        owned[work_item_id]["archived_at"] = (
                            STAMP if payload["archived"] else None
                        )
                        results.append({"work_item_id": work_item_id, "outcome": "ok"})
                    else:
                        results.append(
                            {"work_item_id": work_item_id, "outcome": "not_found"}
                        )
                applied = sum(1 for r in results if r["outcome"] == "ok")
                return self._send(
                    200,
                    {
                        "archived": payload["archived"],
                        "requested": len(ids),
                        "applied": applied,
                        "failed": len(ids) - applied,
                        "results": results,
                    },
                )
            if rest == ["batch"] and command == "POST":
                items = payload["items"]
                state.batch_calls += 1
                if state.fail_batch_from and state.batch_calls >= state.fail_batch_from:
                    return self._error(503, "INFRA_UNAVAILABLE", "try again later")
                if not 1 <= len(items) <= 1000:
                    return self._error(422, "INFRA_VALIDATION_FAILED", "too many")
                outcomes = []
                for index, request in enumerate(items):
                    if request.get("title") == "FAIL":
                        outcomes.append(
                            {
                                "index": index,
                                "error": {"code": "X", "message": "rejected"},
                            }
                        )
                        continue
                    work_item_id = state.create(workflow_id, request)
                    item = state.work_items[work_item_id]
                    outcomes.append(
                        {
                            "index": index,
                            "receipt": {
                                "work_item_id": work_item_id,
                                "flow_id": item["active_flow_id"],
                                "status": item["status"],
                                "title": item["title"],
                                "work_item_path": item["work_item_path"],
                            },
                        }
                    )
                failed = sum(1 for o in outcomes if "error" in o)
                return self._send(
                    201,
                    {
                        "project_id": PROJECT,
                        "workflow_id": workflow_id,
                        "submitted": len(outcomes) - failed,
                        "failed": failed,
                        "items": outcomes,
                    },
                )
            if rest == ["poll"] and command == "POST":
                state.polls += 1
                if (
                    state.finish_after_polls is not None
                    and state.polls >= state.finish_after_polls
                ):
                    for item in owned.values():
                        if item["status"] in ("queued", "running"):
                            item["status"] = "succeeded"
                            item["outcome"] = "succeeded"
                            state.outputs[item["work_item_id"]] = [
                                state.output("total", 99)
                            ]
                refs = payload["items"]
                if not 1 <= len(refs) <= 1000:
                    return self._error(422, "INFRA_VALIDATION_FAILED", "too many")
                return self._send(
                    200, self._bulk_status(owned, refs, payload["detail"])
                )
            if rest == ["outputs", "batch"] and command == "POST":
                ids = payload["work_item_ids"]
                if not 1 <= len(ids) <= 200:
                    return self._error(422, "INFRA_VALIDATION_FAILED", "too many")
                keys = payload.get("output_keys")
                found, missing = [], []
                for work_item_id in ids:
                    if work_item_id not in owned:
                        missing.append(work_item_id)
                        continue
                    outputs = state.outputs[work_item_id]
                    if keys:
                        outputs = [o for o in outputs if o["key"] in keys]
                    found.append({"work_item_id": work_item_id, "outputs": outputs})
                return self._send(
                    200,
                    {
                        "current_snapshot_id": "snap",
                        "work_items": found,
                        "missing_work_item_ids": missing,
                    },
                )
            work_item_id = rest[0]
            if work_item_id not in owned:
                return self._error(404, "INFRA_NOT_FOUND", "Work item not found")
            if len(rest) == 1 and command == "GET":
                return self._send(200, state.detail(work_item_id))
            if rest[1:] == ["rerun"] and command == "POST":
                start = query.get("start", "beginning")
                if start not in ("beginning", "failed_step", "output_check"):
                    return self._error(422, "INFRA_VALIDATION_FAILED", "bad start")
                if start != "beginning" and owned[work_item_id]["status"] != "failed":
                    # As observed on the live service.
                    return self._error(
                        409,
                        "WORK_ITEM_RERUN_REFUSED",
                        "Only a failed run can be resumed, and this run succeeded.",
                    )
                if (
                    start == "failed_step"
                    and work_item_id in state.replay_needs_confirmation
                    and query.get("confirmation_token") != REPLAY_TOKEN
                ):
                    # From the OpenAPI document; not reproduced on the live service.
                    return self._error(
                        409,
                        "WORK_ITEM_REPLAY_CONFIRMATION_REQUIRED",
                        "Resuming repeats a completed step.",
                        [{"confirmation_token": REPLAY_TOKEN}],
                    )
                owned[work_item_id]["status"] = "queued"
                owned[work_item_id]["active_flow_id"] = f"flow2-{work_item_id}"
                return self._send(200, {"work_item": state.detail(work_item_id)})
            if rest[1:] == ["cancel"] and command == "POST":
                # As observed on the live service.
                if payload is None:
                    return self._error(
                        422, "INFRA_VALIDATION_FAILED", "Request body is empty."
                    )
                if len(payload.get("reason") or "") > 500:
                    return self._error(
                        422, "INFRA_VALIDATION_FAILED", "Request validation failed."
                    )
                if owned[work_item_id]["status"] not in ("queued", "running"):
                    return self._error(
                        409,
                        "INFRA_CONFLICT",
                        "The work item is not running, so there is nothing to cancel.",
                    )
                owned[work_item_id]["status"] = "cancelled"
                owned[work_item_id]["active_flow_id"] = None
                state.cancel_reasons[work_item_id] = payload.get("reason")
                return self._send(
                    200,
                    {
                        "work_item_id": work_item_id,
                        "cancellation_pending": False,
                        "already_finished": False,
                    },
                )
            if len(rest) == 4 and rest[1] == "flows" and rest[3] == "poll":
                refs = [{"index": 0, "work_item_id": work_item_id, "flow_id": rest[2]}]
                return self._send(200, self._bulk_status(owned, refs, True))
            return self._error(404, "INFRA_NOT_FOUND", "Not Found")

        @staticmethod
        def _bulk_status(owned, refs, detail):
            counts = dict.fromkeys(
                ("queued", "running", "succeeded", "failed", "cancelled", "missing"), 0
            )
            items = []
            for ref in refs:
                item = owned.get(ref["work_item_id"])
                if item is None or item["active_flow_id"] != ref["flow_id"]:
                    status = "missing"
                else:
                    status = {
                        "blocked": "running",
                        "waiting_for_children": "running",
                    }.get(item["status"], item["status"])
                counts[status] += 1
                items.append({**ref, "status": status})
            terminal = sum(
                counts[s] for s in ("succeeded", "failed", "cancelled", "missing")
            )
            return {
                "total": len(refs),
                "counts": counts,
                "terminal_count": terminal,
                "all_complete": terminal == len(refs),
                "all_succeeded": counts["succeeded"] == len(refs),
                "items": items if detail else None,
            }

        do_GET = do_PUT = do_POST = do_DELETE = do_PATCH = _handle

        def log_message(self, *args):
            pass

    return Handler


@pytest.fixture
def api():
    state = FakeProjectApi()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    ).start()
    state.url = f"http://127.0.0.1:{server.server_port}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in (
        WORKSPACE_ROOT_ENV,
        "SEMA4AI_BASE_URL",
        "SEMA4AI_PROJECT_ID",
        "SEMA4AI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def library(api):
    return Sema4AI(project_id=PROJECT, api_key=KEY, base_url=api.url)
