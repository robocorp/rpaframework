"""Workflow, work item, run and task keywords against the local API stand-in."""

import logging
import time
from datetime import datetime, timezone

import pytest
from conftest import (
    KEY,
    OTHER_WORKFLOW,
    PROJECT,
    PROJECT_PREFIX,
    REPLAY_TOKEN,
    RUN,
    TASK,
    WORKFLOW,
)

from RPA.Sema4AI import (
    ApiError,
    NotFoundError,
    Sema4AI,
    Sema4AIError,
    WaitTimeoutError,
)
from RPA.Sema4AI import project
from RPA.Sema4AI.workspace import WORKSPACE_ROOT_ENV

ITEM_OK = "00000000-aaaa-4bbb-8ccc-dddddddddddd"
ITEM_FAILED = "00000001-aaaa-4bbb-8ccc-dddddddddddd"
ITEM_RUNNING = "00000002-aaaa-4bbb-8ccc-dddddddddddd"
ITEM_OTHER = "00000003-aaaa-4bbb-8ccc-dddddddddddd"
MISSING = "ffffffff-aaaa-4bbb-8ccc-dddddddddddd"


def paths(api, method=None):
    return [
        path[len(PROJECT_PREFIX) + 1 :]
        for verb, path, _, _ in api.requests
        if method is None or verb == method
    ]


@pytest.fixture
def no_sleep(monkeypatch):
    slept = []
    monkeypatch.setattr(time, "sleep", slept.append)
    return slept


class TestSettings:
    def test_keywords_need_the_project_api(self, tmp_path):
        library = Sema4AI(workspace_root=str(tmp_path))

        with pytest.raises(Sema4AIError, match="Connect To Sema4 Project"):
            library.list_workflows()

    def test_platform_sandbox_alone_is_not_enough(self, tmp_path, monkeypatch):
        monkeypatch.setenv(WORKSPACE_ROOT_ENV, str(tmp_path))

        with pytest.raises(Sema4AIError, match="project REST API"):
            Sema4AI().list_work_items()

    def test_local_workspace_and_api_settings_work_side_by_side(self, api, tmp_path):
        (tmp_path / "local.txt").write_text("local", encoding="utf-8")
        library = Sema4AI(
            workspace_root=str(tmp_path),
            project_id=PROJECT,
            api_key=KEY,
            base_url=api.url,
        )

        assert library.read_workspace_file("local.txt") == "local"
        assert len(library.list_workflows()) == 4
        assert all(path.startswith("workflows") for path in paths(api))

    def test_settings_from_the_environment(self, api, monkeypatch):
        monkeypatch.setenv("SEMA4AI_BASE_URL", api.url)
        monkeypatch.setenv("SEMA4AI_PROJECT_ID", PROJECT)
        monkeypatch.setenv("SEMA4AI_API_KEY", KEY)

        assert Sema4AI().get_run(RUN)["status"] == "succeeded"

    def test_connect_keyword_points_the_api_at_the_project(self, api):
        library = Sema4AI(project_id="other", api_key="bppk_other", base_url=api.url)
        library.connect_to_sema4_project(PROJECT, KEY)

        assert library.get_workflow(WORKFLOW)["name"] == "Invoice processing"
        assert all(f"/{PROJECT}/" in path for _, path, _, _ in api.requests)

    def test_incomplete_settings_are_refused(self, api):
        with pytest.raises(Sema4AIError, match="missing: project_id, api_key"):
            Sema4AI(base_url=api.url).list_runs()

    def test_wrong_key_gives_a_hint(self, api):
        library = Sema4AI(project_id=PROJECT, api_key="bppk_wrong", base_url=api.url)

        with pytest.raises(
            ApiError, match="401 INFRA_UNAUTHORIZED.*project API key"
        ) as e:
            library.list_workflows()
        assert e.value.status == 401
        assert "bppk_wrong" not in str(e.value)

    def test_api_errors_carry_their_details(self, library, api):
        api.fail_with = (429, "INFRA_RATE_LIMITED", "slow down")

        with pytest.raises(ApiError, match="GET workflows failed: 429") as e:
            library.list_workflows()
        assert (e.value.status, e.value.code, e.value.request_id) == (
            429,
            "INFRA_RATE_LIMITED",
            "req-123",
        )

    def test_non_json_answer_is_a_library_error(self, library, api):
        api.respond_raw = (200, b"<html>maintenance</html>")

        with pytest.raises(Sema4AIError, match="not JSON"):
            library.list_tasks()

    def test_unreachable_host(self):
        library = Sema4AI(
            project_id=PROJECT, api_key=KEY, base_url="http://127.0.0.1:9"
        )
        library.api.client.timeout = 2

        with pytest.raises(Sema4AIError, match="Could not reach"):
            library.list_runs()


class TestWorkflows:
    def test_list_follows_every_page(self, library, api, monkeypatch):
        monkeypatch.setattr(project, "WORKFLOW_PAGE", 3)

        workflows = library.list_workflows()

        assert [w["name"] for w in workflows] == [
            "Invoice processing",
            "Expense audit",
            "Twin",
            "twin",
        ]
        assert [q["offset"] for _, _, q, _ in api.requests] == ["0", "3"]

    def test_get_by_id(self, library, api):
        assert library.get_workflow(WORKFLOW)["name"] == "Invoice processing"
        assert paths(api) == [f"workflows/{WORKFLOW}"]

    def test_get_by_name_ignores_case(self, library, api):
        assert library.get_workflow("invoice PROCESSING")["workflow_id"] == WORKFLOW
        assert paths(api) == ["workflows", f"workflows/{WORKFLOW}"]

    def test_unknown_name(self, library):
        with pytest.raises(NotFoundError, match="No workflow named 'Nope'"):
            library.get_workflow("Nope")

    def test_unknown_id(self, library):
        with pytest.raises(NotFoundError, match="404 INFRA_NOT_FOUND"):
            library.get_workflow(MISSING)

    def test_ambiguous_name_asks_for_the_id(self, library):
        with pytest.raises(
            Sema4AIError, match="2 workflows are named 'twin'.*use the ID"
        ):
            library.get_workflow("twin")

    @pytest.mark.parametrize("value", ["", "   ", None])
    def test_blank_workflow(self, library, api, value):
        with pytest.raises(Sema4AIError, match="required"):
            library.get_workflow(value)
        assert not api.requests

    def test_identifiers_are_url_quoted(self, library, api):
        with pytest.raises(Sema4AIError):
            library.get_work_item("abc/../../runs?x=1", "../tasks")
        assert all(
            "/runs" not in path and "?" not in path and "/tasks" not in path
            for _, path, _, _ in api.requests
        )


class TestListWorkItems:
    def test_whole_project(self, library, api):
        items = library.list_work_items()

        assert {i["work_item_id"] for i in items} == {
            ITEM_OK,
            ITEM_FAILED,
            ITEM_RUNNING,
            ITEM_OTHER,
        }
        assert paths(api) == ["work-items"]

    def test_one_workflow_by_name(self, library, api):
        items = library.list_work_items("Invoice processing", status="failed")

        assert [i["work_item_id"] for i in items] == [ITEM_FAILED]
        assert paths(api) == ["workflows", f"workflows/{WORKFLOW}/work-items"]
        assert api.requests[-1][2]["status"] == "failed"

    def test_filters_are_sent_and_empty_ones_left_out(self, library, api):
        since = datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc)
        library.list_work_items(
            WORKFLOW,
            include_archived=True,
            created_since=since,
            updated_before="2026-12-01T00:00:00Z",
        )

        query = api.requests[-1][2]
        assert query["include_archived"] == "true"
        assert query["created_since"] == "2026-11-01T08:30:00+00:00"
        assert query["updated_before"] == "2026-12-01T00:00:00Z"
        assert "status" not in query and "created_before" not in query

    def test_several_statuses_go_out_comma_separated(self, library, api):
        items = library.list_work_items(status=["failed", "running"])

        assert {i["work_item_id"] for i in items} == {ITEM_FAILED, ITEM_RUNNING}
        assert api.requests[-1][2]["status"] == "failed,running"

    def test_an_unknown_status_is_refused_by_the_platform(self, library):
        with pytest.raises(ApiError, match="422 INFRA_VALIDATION_FAILED"):
            library.list_work_items(status=["failed", "done"])

    @pytest.mark.parametrize("status", ["", [], [""], None])
    def test_an_empty_status_is_no_filter(self, library, api, status):
        assert len(library.list_work_items(status=status)) == 4
        assert "status" not in api.requests[-1][2]

    def test_several_workflows_use_the_project_listing(self, library, api):
        items = library.list_work_items(["Invoice processing", OTHER_WORKFLOW])

        assert {i["work_item_id"] for i in items} == {
            ITEM_OK,
            ITEM_FAILED,
            ITEM_RUNNING,
            ITEM_OTHER,
        }
        assert paths(api, "GET")[-1] == "work-items"
        assert api.requests[-1][2]["workflow"] == f"{WORKFLOW},{OTHER_WORKFLOW}"

    def test_a_list_of_one_workflow_uses_its_own_listing(self, library, api):
        items = library.list_work_items([OTHER_WORKFLOW])

        assert [i["work_item_id"] for i in items] == [ITEM_OTHER]
        assert paths(api, "GET") == [f"workflows/{OTHER_WORKFLOW}/work-items"]
        assert "workflow" not in api.requests[-1][2]

    def test_an_unknown_workflow_in_a_list_is_not_dropped(self, library, api):
        with pytest.raises(NotFoundError, match="No workflow named 'Nope'"):
            library.list_work_items(["Invoice processing", "Nope"])
        assert "work-items" not in paths(api)

    def test_too_many_workflows_never_reach_the_api(self, library, api):
        with pytest.raises(Sema4AIError, match="At most 100 workflows.*not 101"):
            library.list_work_items([WORKFLOW] * 101)
        assert not api.requests

    def test_ended_filters_are_sent(self, library, api):
        since = datetime(2026, 12, 1, tzinfo=timezone.utc)

        assert library.list_work_items(ended_since=since, ended_before="2027") == []
        sent = api.requests[-1][2]
        assert sent["ended_since"] == "2026-12-01T00:00:00+00:00"
        assert sent["ended_before"] == "2027"

    def test_archived_items_are_hidden_by_default(self, library, api):
        api.work_items[ITEM_FAILED]["archived_at"] = "2026-11-21T00:00:00Z"

        assert ITEM_FAILED not in {i["work_item_id"] for i in library.list_work_items()}
        assert ITEM_FAILED in {
            i["work_item_id"] for i in library.list_work_items(include_archived=True)
        }

    def test_listing_stops_where_the_api_stops_paging(
        self, library, api, monkeypatch, caplog
    ):
        monkeypatch.setattr(project, "WORK_ITEM_PAGE", 1)
        monkeypatch.setattr(project, "WORK_ITEM_MAX_OFFSET", 2)

        with caplog.at_level(logging.WARNING):
            items = library.list_work_items()

        assert len(items) == 3
        assert "does not page further" in caplog.text
        assert [q["offset"] for _, _, q, _ in api.requests] == ["0", "1", "2"]


class TestWorkItem:
    def test_get(self, library, api):
        detail = library.get_work_item(WORKFLOW, ITEM_OK)

        assert detail["work_item"]["status"] == "succeeded"
        assert detail["item"]["payload"] == {"number": 0}
        assert detail["outputs"][0]["value"] == 12

    def test_get_from_the_wrong_workflow(self, library):
        with pytest.raises(NotFoundError, match="Work item not found"):
            library.get_work_item(OTHER_WORKFLOW, ITEM_OK)

    def test_create_sends_only_what_was_given(self, library, api):
        created = library.create_work_item(
            "Invoice processing", payload={"number": "INV-1"}, title="Invoice INV-1"
        )

        assert api.bodies[-1] == {
            "payload": {"number": "INV-1"},
            "title": "Invoice INV-1",
        }
        assert created["work_item"]["status"] == "queued"
        assert created["work_item"]["title"] == "Invoice INV-1"
        assert created["item"]["payload"] == {"number": "INV-1"}

    def test_create_with_metadata_and_external_key(self, library, api):
        library.create_work_item(
            WORKFLOW, payload=[1, 2], metadata={"batch": "b1"}, external_key="inv-1"
        )

        assert api.bodies[-1] == {
            "payload": [1, 2],
            "metadata": {"batch": "b1"},
            "external_key": "inv-1",
        }

    def test_create_without_a_payload(self, library, api):
        library.create_work_item(WORKFLOW)

        assert api.bodies[-1] == {}

    @pytest.mark.parametrize(
        "kwargs, error, match",
        [
            ({"title": "x" * 97}, Sema4AIError, "96 characters"),
            ({"metadata": ["not", "a", "dict"]}, TypeError, "dictionary"),
            ({"external_key": ""}, Sema4AIError, "1 to 200"),
            ({"external_key": "k" * 201}, Sema4AIError, "1 to 200"),
        ],
    )
    def test_bad_values_never_reach_the_api(self, library, api, kwargs, error, match):
        with pytest.raises(error, match=match):
            library.create_work_item(WORKFLOW, **kwargs)
        assert not api.requests

    def test_create_many(self, library, api):
        result = library.create_work_items(
            WORKFLOW, [{"payload": {"n": 1}}, {"title": "FAIL"}, {"payload": {"n": 3}}]
        )

        assert (result["submitted"], result["failed"]) == (2, 1)
        assert [i["index"] for i in result["items"]] == [0, 1, 2]
        assert "error" in result["items"][1]
        assert result["items"][2]["receipt"]["status"] == "queued"
        assert len(library.list_work_items(WORKFLOW)) == 5

    def test_create_many_in_api_sized_batches(self, library, api, monkeypatch):
        monkeypatch.setattr(project, "CREATE_BATCH", 2)

        result = library.create_work_items(WORKFLOW, [{"payload": n} for n in range(5)])

        assert len(paths(api, "POST")) == 3
        assert [i["index"] for i in result["items"]] == [0, 1, 2, 3, 4]
        assert [b["items"] for b in api.bodies if isinstance(b, dict)] == [
            [{"payload": 0}, {"payload": 1}],
            [{"payload": 2}, {"payload": 3}],
            [{"payload": 4}],
        ]
        assert result["submitted"] == 5

    @pytest.mark.parametrize(
        "items, error, match",
        [
            ([], Sema4AIError, "non-empty list"),
            (None, Sema4AIError, "non-empty list"),
            (["payload"], TypeError, "dictionary"),
            ([{"payload": 1, "priority": 2}], Sema4AIError, r"\['priority'\]"),
            ([{"title": "x" * 97}], Sema4AIError, "96 characters"),
        ],
    )
    def test_bad_batches_never_reach_the_api(self, library, api, items, error, match):
        with pytest.raises(error, match=match):
            library.create_work_items(WORKFLOW, items)
        assert not api.requests

    def test_rerun(self, library, api):
        detail = library.rerun_work_item(WORKFLOW, ITEM_FAILED, start="failed_step")

        assert detail["work_item"]["status"] == "queued"
        assert api.requests[-1][2] == {"start": "failed_step"}
        assert paths(api, "POST") == [
            f"workflows/{WORKFLOW}/work-items/{ITEM_FAILED}/rerun"
        ]

    def test_reused_external_key_is_refused_by_the_platform(self, library, api):
        library.create_work_item(WORKFLOW, payload=1, external_key="inv-1")

        with pytest.raises(ApiError, match="409 INFRA_CONFLICT.*submission key") as e:
            library.create_work_item(WORKFLOW, payload=2, external_key="inv-1")
        assert e.value.status == 409
        assert len(library.list_work_items(WORKFLOW)) == 4

    def test_resuming_a_succeeded_item_is_refused_by_the_platform(self, library):
        with pytest.raises(ApiError, match="409 WORK_ITEM_RERUN_REFUSED") as e:
            library.rerun_work_item(WORKFLOW, ITEM_OK, start="failed_step")
        assert e.value.status == 409

    def test_rerun_start_is_checked_first(self, library, api):
        with pytest.raises(Sema4AIError, match="beginning, failed_step, output_check"):
            library.rerun_work_item(WORKFLOW, ITEM_FAILED, start="middle")
        assert not api.requests

    def test_rerun_of_the_output_check(self, library, api):
        detail = library.rerun_work_item(WORKFLOW, ITEM_FAILED, start="output_check")

        assert detail["work_item"]["status"] == "queued"
        assert api.requests[-1][2] == {"start": "output_check"}

    def test_output_check_of_a_succeeded_item_is_refused(self, library):
        with pytest.raises(ApiError, match="409 WORK_ITEM_RERUN_REFUSED"):
            library.rerun_work_item(WORKFLOW, ITEM_OK, start="output_check")

    def test_replay_confirmation_is_reported_and_then_accepted(self, library, api):
        api.replay_needs_confirmation.add(ITEM_FAILED)

        with pytest.raises(ApiError, match="CONFIRMATION_REQUIRED") as refused:
            library.rerun_work_item(WORKFLOW, ITEM_FAILED, start="failed_step")
        assert refused.value.code == "WORK_ITEM_REPLAY_CONFIRMATION_REQUIRED"
        assert refused.value.details == [{"confirmation_token": REPLAY_TOKEN}]
        assert api.work_items[ITEM_FAILED]["status"] == "failed"

        with pytest.raises(ApiError, match="CONFIRMATION_REQUIRED"):
            library.rerun_work_item(
                WORKFLOW, ITEM_FAILED, "failed_step", confirmation_token="guess"
            )

        detail = library.rerun_work_item(
            WORKFLOW, ITEM_FAILED, "failed_step", confirmation_token=REPLAY_TOKEN
        )
        assert detail["work_item"]["status"] == "queued"
        assert api.requests[-1][2] == {
            "start": "failed_step",
            "confirmation_token": REPLAY_TOKEN,
        }

    def test_cancel_a_running_item(self, library, api):
        receipt = library.cancel_work_item(
            "Invoice processing", ITEM_RUNNING, reason="  Sent twice  "
        )

        assert receipt == {
            "work_item_id": ITEM_RUNNING,
            "cancellation_pending": False,
            "already_finished": False,
        }
        assert api.bodies[-1] == {"reason": "Sent twice"}
        assert paths(api, "POST") == [
            f"workflows/{WORKFLOW}/work-items/{ITEM_RUNNING}/cancel"
        ]
        assert library.get_work_item(WORKFLOW, ITEM_RUNNING)["work_item"]["status"] == (
            "cancelled"
        )

    @pytest.mark.parametrize("reason", [None, "", "   "])
    def test_cancel_without_a_reason_still_sends_a_body(self, library, api, reason):
        library.cancel_work_item(WORKFLOW, ITEM_RUNNING, reason=reason)

        assert api.bodies[-1] == {"reason": None}

    @pytest.mark.parametrize("item", [ITEM_OK, ITEM_FAILED])
    def test_cancelling_a_finished_item_is_refused_by_the_platform(
        self, library, api, item
    ):
        with pytest.raises(ApiError, match="409 INFRA_CONFLICT.*not running") as e:
            library.cancel_work_item(WORKFLOW, item)
        assert e.value.status == 409
        assert api.work_items[item]["status"] != "cancelled"

    def test_cancelling_twice_is_refused_the_second_time(self, library):
        library.cancel_work_item(WORKFLOW, ITEM_RUNNING)

        with pytest.raises(ApiError, match="409 INFRA_CONFLICT"):
            library.cancel_work_item(WORKFLOW, ITEM_RUNNING)

    def test_cancel_a_missing_item(self, library):
        with pytest.raises(NotFoundError):
            library.cancel_work_item(WORKFLOW, MISSING)

    def test_cancel_through_the_wrong_workflow(self, library, api):
        with pytest.raises(NotFoundError):
            library.cancel_work_item(OTHER_WORKFLOW, ITEM_RUNNING)
        assert api.work_items[ITEM_RUNNING]["status"] == "running"

    def test_an_overlong_cancel_reason_never_reaches_the_api(self, library, api):
        with pytest.raises(Sema4AIError, match="at most 500 characters, not 501"):
            library.cancel_work_item(WORKFLOW, ITEM_RUNNING, reason="x" * 501)
        assert not api.requests
        library.cancel_work_item(WORKFLOW, ITEM_RUNNING, reason="x" * 500)

    def test_cancel_id_is_url_quoted(self, library, api):
        with pytest.raises(NotFoundError):
            library.cancel_work_item(WORKFLOW, "../../workflows")
        assert api.requests[-1][1].endswith("/work-items/..%2F..%2Fworkflows/cancel")

    def test_archive_and_unarchive(self, library, api):
        result = library.archive_work_items(WORKFLOW, [ITEM_OK, ITEM_FAILED, MISSING])

        assert (result["requested"], result["applied"], result["failed"]) == (3, 2, 1)
        assert result["results"][2] == {"work_item_id": MISSING, "outcome": "not_found"}
        assert api.work_items[ITEM_OK]["archived_at"]

        back = library.archive_work_items(WORKFLOW, ITEM_OK, archived=False)

        assert back["applied"] == 1
        assert api.bodies[-1] == {"work_item_ids": [ITEM_OK], "archived": False}
        assert not api.work_items[ITEM_OK]["archived_at"]

    def test_archive_in_api_sized_batches(self, library, api, monkeypatch):
        monkeypatch.setattr(project, "ARCHIVE_BATCH", 2)

        result = library.archive_work_items(
            WORKFLOW, [ITEM_OK, ITEM_FAILED, ITEM_RUNNING]
        )

        assert len(paths(api, "PATCH")) == 2
        assert (result["requested"], result["applied"]) == (3, 3)

    def test_archive_nothing(self, library, api):
        with pytest.raises(Sema4AIError, match="No work items"):
            library.archive_work_items(WORKFLOW, [])
        assert not api.requests


class TestOutputs:
    def test_outputs_by_work_item(self, library):
        outputs = library.get_work_item_outputs(WORKFLOW, [ITEM_OK, ITEM_RUNNING])

        assert outputs[ITEM_OK][0]["key"] == "total"
        assert outputs[ITEM_OK][0]["value"] == 12
        assert outputs[ITEM_RUNNING] == []

    def test_single_id_and_output_keys(self, library, api):
        api.outputs[ITEM_OK].append(api.output("notes", "n"))

        outputs = library.get_work_item_outputs(
            WORKFLOW, ITEM_OK, output_keys=["notes"]
        )

        assert [o["key"] for o in outputs[ITEM_OK]] == ["notes"]
        assert api.bodies[-1] == {"work_item_ids": [ITEM_OK], "output_keys": ["notes"]}

    def test_missing_work_item_is_an_error(self, library):
        with pytest.raises(NotFoundError, match=MISSING):
            library.get_work_item_outputs(WORKFLOW, [ITEM_OK, MISSING])

    def test_outputs_in_api_sized_batches(self, library, api, monkeypatch):
        monkeypatch.setattr(project, "OUTPUTS_BATCH", 1)

        outputs = library.get_work_item_outputs(WORKFLOW, [ITEM_OK, ITEM_FAILED])

        assert len(paths(api, "POST")) == 2
        assert set(outputs) == {ITEM_OK, ITEM_FAILED}


class TestStatuses:
    def test_statuses_from_ids(self, library, api):
        result = library.get_work_item_statuses(WORKFLOW, [ITEM_OK, ITEM_RUNNING])

        assert result["total"] == 2
        assert result["counts"]["succeeded"] == 1
        assert result["counts"]["running"] == 1
        assert not result["all_complete"]
        assert [i["status"] for i in result["items"]] == ["succeeded", "running"]
        # Each ID needs a lookup for its flow ID, then one poll call.
        assert paths(api, "GET") == [
            f"workflows/{WORKFLOW}/work-items/{ITEM_OK}",
            f"workflows/{WORKFLOW}/work-items/{ITEM_RUNNING}",
        ]
        assert paths(api, "POST") == [f"workflows/{WORKFLOW}/work-items/poll"]

    def test_statuses_from_what_other_keywords_return(self, library, api):
        created = library.create_work_item(WORKFLOW, payload=1)
        receipts = [
            i["receipt"]
            for i in library.create_work_items(WORKFLOW, [{"payload": 2}])["items"]
        ]
        records = library.list_work_items(WORKFLOW, status="failed")
        before = len(api.requests)

        result = library.get_work_item_statuses(
            WORKFLOW, [created, *receipts, *records]
        )

        assert len(api.requests) - before == 1
        assert api.bodies[-1]["items"] == [
            {
                "index": 0,
                "work_item_id": created["work_item"]["work_item_id"],
                "flow_id": created["work_item"]["active_flow_id"],
            },
            {
                "index": 1,
                "work_item_id": receipts[0]["work_item_id"],
                "flow_id": receipts[0]["flow_id"],
            },
            {"index": 2, "work_item_id": ITEM_FAILED, "flow_id": f"flow-{ITEM_FAILED}"},
        ]
        assert result["counts"] == {
            "queued": 2,
            "running": 0,
            "succeeded": 0,
            "failed": 1,
            "cancelled": 0,
            "missing": 0,
        }

    def test_a_single_work_item_is_accepted(self, library):
        result = library.get_work_item_statuses(WORKFLOW, ITEM_OK)

        assert result["all_succeeded"]

    def test_a_stale_flow_is_reported_missing(self, library, api):
        result = library.get_work_item_statuses(
            WORKFLOW, {"work_item_id": ITEM_OK, "flow_id": "old-flow"}
        )

        assert result["counts"]["missing"] == 1
        assert result["all_complete"]

    @pytest.mark.parametrize(
        "work_items, error, match",
        [
            ([], Sema4AIError, "at least one"),
            (None, Sema4AIError, "at least one"),
            ([42], TypeError, "dictionary"),
            (
                [{"work_item_id": ITEM_OK}],
                Sema4AIError,
                "lacks a work_item_id or flow_id",
            ),
            ([{"flow_id": "f"}], Sema4AIError, "lacks a work_item_id or flow_id"),
        ],
    )
    def test_bad_references_never_reach_the_api(
        self, library, api, work_items, error, match
    ):
        with pytest.raises(error, match=match):
            library.get_work_item_statuses(WORKFLOW, work_items)
        assert paths(api, "POST") == []

    def test_polls_in_api_sized_batches(self, library, api, monkeypatch):
        monkeypatch.setattr(project, "POLL_BATCH", 2)
        refs = [
            {"work_item_id": i, "flow_id": f"flow-{i}"}
            for i in (ITEM_OK, ITEM_FAILED, ITEM_RUNNING)
        ]

        result = library.get_work_item_statuses(WORKFLOW, refs)

        assert len(paths(api, "POST")) == 2
        assert result["total"] == 3
        assert result["terminal_count"] == 2
        assert not result["all_complete"] and not result["all_succeeded"]
        assert [i["index"] for i in result["items"]] == [0, 1, 2]


class TestWaiting:
    def test_waits_until_every_item_has_finished(self, library, api, no_sleep):
        api.finish_after_polls = 3
        receipts = [
            i["receipt"]
            for i in library.create_work_items(
                WORKFLOW, [{"payload": 1}, {"payload": 2}]
            )["items"]
        ]

        result = library.wait_for_work_items(WORKFLOW, receipts, timeout=60, interval=7)

        assert result["all_succeeded"]
        assert api.polls == 3
        assert no_sleep == [7, 7]

    def test_gives_up_at_the_timeout(self, library, api, no_sleep, monkeypatch):
        clock = iter([0, 0, 5, 9, 11])
        monkeypatch.setattr(time, "monotonic", lambda: next(clock))

        with pytest.raises(
            WaitTimeoutError, match="1 of 2 work items still running"
        ) as e:
            library.wait_for_work_items(
                WORKFLOW, [ITEM_OK, ITEM_RUNNING], timeout=10, interval=5
            )

        assert "'running': 1" in str(e.value)
        # The last sleep is shortened to what is left of the timeout.
        assert no_sleep == [5, 5, 1]

    def test_a_failed_item_still_counts_as_finished(self, library, no_sleep):
        result = library.wait_for_work_items(WORKFLOW, [ITEM_OK, ITEM_FAILED])

        assert result["all_complete"] and not result["all_succeeded"]
        assert no_sleep == []

    def test_wait_for_one_returns_its_detail(self, library, api, no_sleep):
        api.finish_after_polls = 2
        created = library.create_work_item("Invoice processing", payload={"n": 1})

        done = library.wait_for_work_item("Invoice processing", created, interval=1)

        assert done["work_item"]["work_item_id"] == created["work_item"]["work_item_id"]
        assert done["work_item"]["status"] == "succeeded"
        assert done["outputs"][0]["value"] == 99
        assert no_sleep == [1]

    def test_wait_for_one_by_id(self, library, no_sleep):
        done = library.wait_for_work_item(WORKFLOW, ITEM_FAILED, timeout=1)

        assert done["work_item"]["status"] == "failed"


class TestRunsAndTasks:
    def test_list_runs(self, library, api):
        runs = library.list_runs(status="failed", limit=20)

        assert [r["run_id"] for r in runs] == ["run-2"]
        assert api.requests[-1][2] == {"status": "failed", "limit": "20"}

    def test_runs_for_a_thread(self, library, api):
        assert len(library.list_runs(thread_id="thread-1")) == 2
        assert len(library.list_runs(thread_id="thread-9")) == 0

    @pytest.mark.parametrize("limit", [0, 201, -1])
    def test_run_limit_is_checked_first(self, library, api, limit):
        with pytest.raises(Sema4AIError, match="between 1 and 200"):
            library.list_runs(limit=limit)
        assert not api.requests

    def test_get_run(self, library):
        assert library.get_run(RUN)["status"] == "succeeded"

        with pytest.raises(NotFoundError, match="Run not found"):
            library.get_run(MISSING)

    def test_list_tasks_follows_pages_without_has_more(self, library, api, monkeypatch):
        monkeypatch.setattr(project, "TASK_PAGE", 2)

        tasks = library.list_tasks()

        assert [t["task_id"] for t in tasks] == [TASK, "task-2", "task-3"]
        assert [q["offset"] for _, _, q, _ in api.requests] == ["0", "2"]

    def test_list_tasks_by_status(self, library, api):
        assert [t["task_id"] for t in library.list_tasks(status="running")] == [
            "task-2"
        ]
        assert api.requests[-1][2]["status"] == "running"
        assert "spawn_group_id" not in api.requests[-1][2]

    def test_get_task(self, library, api):
        task = library.get_task(TASK, attempts_limit=3)

        assert task["task"]["status"] == "succeeded"
        assert task["attempts"][0]["outcome"] == "succeeded"
        assert api.requests[-1][2] == {"attempts_limit": "3"}

        with pytest.raises(NotFoundError):
            library.get_task(MISSING)
