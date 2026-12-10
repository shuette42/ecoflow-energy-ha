"""Tests for the project board sync script and its workflow."""

from __future__ import annotations

import datetime
import importlib.util
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "tools" / "project_sync.py"
WORKFLOW = ROOT / ".github" / "workflows" / "project-sync.yml"

spec = importlib.util.spec_from_file_location("project_sync", SCRIPT)
assert spec is not None
assert spec.loader is not None
project_sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(project_sync)

EVENT_OPTIONS = ["Neu", "Bearbeitet", "Geschlossen", "Wieder geöffnet", "Kommentiert"]

FIELD_NODES: list[dict[str, Any]] = [
    {
        "id": "F_EVENT",
        "name": "Letztes Ereignis",
        "options": [
            {"id": f"O_{i}", "name": name} for i, name in enumerate(EVENT_OPTIONS)
        ],
    },
    {"id": "F_DATE", "name": "Letzte Änderung", "dataType": "DATE"},
    {"id": "F_ANS", "name": "Antwort offen seit", "dataType": "DATE"},
    {"id": "F_TYPE", "name": "Typ", "options": [{"id": "O_ISSUE", "name": "Issue"}]},
    {
        "id": "F_CTRL",
        "name": "Steuerung",
        "options": [{"id": "O_WATCH", "name": "Nur beobachten"}],
    },
    {
        "id": "F_STATUS",
        "name": "Status",
        "options": [
            {"id": f"S_{name}", "name": name}
            for name in (
                "Eingang",
                "Bereit",
                "In Arbeit",
                "Review",
                "Auslieferung",
                "Wartet",
            )
        ],
    },
    {
        "id": "F_WAIT",
        "name": "Wartet auf",
        "options": [
            {"id": f"W_{name}", "name": name}
            for name in ("Keine", "Hardwaredaten", "Reporter", "Freigabe", "Release")
        ],
    },
    {},
]


def project_with(nodes: list[dict]) -> dict:
    return {"id": "PROJECT", "fields": {"nodes": nodes}}


ME = "shuette42"
OPENED = "2026-12-08T10:00:00Z"
NOW = datetime.datetime(2026, 12, 10, 12, 0, tzinfo=datetime.UTC)
ANSWER = "Antwort offen seit"


def author(login: str | None) -> dict | None:
    if login is None:
        return None
    return {"login": login, "__typename": "Bot" if "[bot]" in login else "User"}


def make_thread(
    node_id: str = "T1",
    number: int = 1,
    kind: str = "Issue",
    state: str = "OPEN",
    closed_at: str | None = None,
    labels: tuple | list = (),
    opened: tuple = (OPENED, "reporter"),
    comments: tuple | list = (),
    card: dict | None = None,
) -> dict:
    """One issue or pull request as the thread query returns it."""
    items: list[dict] = [
        {"id": "OTHER_ITEM", "project": {"id": "OTHER"}, "wait": {"name": "Keine"}}
    ]
    if card is not None:
        items.append(
            {
                "id": "ITEM",
                "project": {"id": "PROJECT"},
                "status": {"name": card["status"]} if card.get("status") else None,
                "wait": {"name": card["wait"]} if card.get("wait") else None,
                "since": {"date": card["since"]} if card.get("since") else None,
            }
        )
    return {
        "__typename": kind,
        "id": node_id,
        "number": number,
        "state": state,
        "closedAt": closed_at,
        "createdAt": opened[0],
        "author": author(opened[1]),
        "labels": {"nodes": [{"name": n} for n in labels]},
        "comments": {
            "nodes": [
                {"id": f"{node_id}_C{i}", "createdAt": at, "author": author(who)}
                for i, (at, who) in enumerate(comments)
            ]
        },
        "reviews": {"nodes": []},
        "projectItems": {"nodes": items},
    }


def kind_of(query: str) -> str:
    for needle, kind in (
        ("createProjectV2Field", "field_create"),
        ("createProjectV2View", "view_create"),
        ("views(first", "views"),
        ("clearProjectV2ItemFieldValue", "clear"),
        ("updateProjectV2ItemFieldValue", "set"),
        ("addProjectV2ItemById", "add"),
        ("nodes(ids", "acks"),
        ("items(first", "items"),
        ("pullRequests(first", "prs"),
        ("issues(first", "issues"),
        ("projectV2(number", "read"),
        ("node(id", "issue"),
    ):
        if needle in query:
            return kind
    raise AssertionError(f"unexpected query: {query[:60]}")


class FakeGraphQL:
    """Records calls and answers every query the script makes."""

    def __init__(
        self,
        nodes: list[dict] | None = None,
        labels: list[str] | None = None,
        state: str = "OPEN",
        waiting_on: str | None = None,
        opened_by: str = ME,
    ) -> None:
        self.project = project_with(FIELD_NODES if nodes is None else nodes)
        self.issue = make_thread(
            "ISSUE_NODE",
            labels=labels or [],
            state=state,
            opened=(OPENED, opened_by),
            card={"wait": waiting_on},
        )
        self.calls: list[tuple[str, dict]] = []
        self.snapshots: dict[str, list[dict]] = {}
        self.broken: set[str] = set()
        self.lists: dict[tuple[str, str], list[list[str]]] = {}
        self.item_list: list[str] = []
        self.views: list[dict] = []
        self.acks: dict[str, list[str]] = {}
        self.loaded: list[str] = []

    def __call__(self, query: str, **variables: object) -> dict:
        self.calls.append((query, variables))
        kind = kind_of(query)
        if kind == "field_create":
            self.project["fields"]["nodes"].append(
                {"id": "F_ANS", "name": ANSWER, "dataType": "DATE"}
            )
            return {"createProjectV2Field": {"projectV2Field": {"id": "F_ANS"}}}
        if kind == "views":
            return {"node": {"views": {"nodes": self.views}}}
        if kind == "view_create":
            return {"createProjectV2View": {"projectV2View": {"id": "V"}}}
        if kind == "clear":
            return {"clearProjectV2ItemFieldValue": {"projectV2Item": {"id": "ITEM"}}}
        if kind == "add":
            return {"addProjectV2ItemById": {"item": {"id": "ITEM"}}}
        if kind == "set":
            return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "ITEM"}}}
        if kind == "acks":
            return {
                "nodes": [
                    {
                        "id": i,
                        "reactions": {
                            "nodes": [
                                {"user": {"login": u}} for u in self.acks.get(i, [])
                            ]
                        },
                    }
                    for i in variables["ids"]
                ]
            }
        if kind == "items":
            nodes = [
                {"content": {"id": i}, "since": {"date": "2026-12-01"}}
                for i in self.item_list
            ] + [{"content": {}, "since": {"date": "2026-12-01"}}]
            page = {"nodes": nodes, "pageInfo": {"hasNextPage": False}}
            return {"user": {"projectV2": {"items": page}}}
        if kind in ("issues", "prs"):
            noun = "issues" if kind == "issues" else "pullRequests"
            pages = self.lists.get((noun, variables["states"][0]), [[]])
            index = int(variables.get("cursor") or 0)
            page = {
                "nodes": [{"id": i} for i in pages[index]],
                "pageInfo": {
                    "hasNextPage": index + 1 < len(pages),
                    "endCursor": str(index + 1),
                },
            }
            return {"repository": {noun: page}}
        if kind == "read":
            return {"user": {"projectV2": self.project}}
        node_id = str(variables["id"])
        self.loaded.append(node_id)
        if node_id in self.broken:
            raise RuntimeError("thread unreadable")
        snaps = self.snapshots.get(node_id, [self.issue])
        return {"node": snaps.pop(0) if len(snaps) > 1 else snaps[0]}

    def kinds(self) -> list[str]:
        return [kind_of(query) for query, _ in self.calls]

    def writes(self) -> list[dict]:
        return [v for q, v in self.calls if kind_of(q) == "set"]


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeGraphQL:
    fake = FakeGraphQL()
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    return fake


@pytest.mark.parametrize(
    ("event", "action", "label"),
    [
        ("issues", "opened", "Neu"),
        ("issues", "edited", "Bearbeitet"),
        ("issues", "closed", "Geschlossen"),
        ("issues", "reopened", "Wieder geöffnet"),
        ("issue_comment", "created", "Kommentiert"),
    ],
)
def test_each_tracked_event_stamps_its_label_and_date(event, action, label):
    updates = project_sync.plan_updates(event, action, "2026-10-07")
    assert updates[:2] == [
        ("Letztes Ereignis", label),
        ("Letzte Änderung", "2026-10-07"),
    ]


def test_untracked_event_plans_nothing():
    assert project_sync.plan_updates("issues", "assigned", "2026-10-07") == []


@pytest.mark.parametrize("action", ["labeled", "unlabeled"])
def test_label_change_stamps_the_date_only(action):
    assert project_sync.plan_updates("issues", action, "2026-10-08") == [
        ("Letzte Änderung", "2026-10-08")
    ]


def test_only_opened_sets_type_and_control_defaults():
    opened = dict(project_sync.plan_updates("issues", "opened", "2026-10-07"))
    edited = dict(project_sync.plan_updates("issues", "edited", "2026-10-07"))
    assert opened["Typ"] == "Issue"
    assert "Steuerung" not in opened  # the first value is the maintainer's
    assert "Typ" not in edited
    assert "Steuerung" not in edited


def test_edited_issue_writes_option_and_date_to_the_board(fake):
    assert project_sync.sync("issues", "edited", "ISSUE_NODE", "2026-10-07") == 2
    values = {w["field"]: w["value"] for w in fake.writes()}
    assert values == {
        "F_EVENT": {"singleSelectOptionId": "O_1"},
        "F_DATE": {"date": "2026-10-07"},
    }
    assert all(w["item"] == "ITEM" and w["project"] == "PROJECT" for w in fake.writes())


def test_issue_is_added_before_any_field_is_written(fake):
    project_sync.sync("issues", "opened", "ISSUE_NODE", "2026-10-07")
    kinds = fake.kinds()
    assert kinds[:3] == ["read", "issue", "add"]
    assert set(kinds[3:]) == {"set"}
    assert fake.calls[2][1]["content"] == "ISSUE_NODE"


def test_opened_issue_gets_three_fields(fake):
    assert project_sync.sync("issues", "opened", "ISSUE_NODE", "2026-10-07") == 3


def test_untracked_event_touches_nothing(fake):
    assert project_sync.sync("issues", "assigned", "ISSUE_NODE", "2026-10-07") == 0
    assert fake.calls == []


def test_missing_stamp_field_fails_instead_of_passing_quietly(monkeypatch):
    nodes = [n for n in FIELD_NODES if n.get("name") != "Letzte Änderung"]
    broken = FakeGraphQL(nodes)
    monkeypatch.setattr(project_sync, "run_graphql", broken)
    with pytest.raises(RuntimeError, match="Letzte Änderung"):
        project_sync.sync("issues", "edited", "ISSUE_NODE", "2026-10-07")
    assert "add" not in broken.kinds()


def test_missing_default_field_is_skipped_but_stamps_still_land(monkeypatch, capsys):
    nodes = [n for n in FIELD_NODES if n.get("name") != "Typ"]
    monkeypatch.setattr(project_sync, "run_graphql", FakeGraphQL(nodes))
    assert project_sync.sync("issues", "opened", "ISSUE_NODE", "2026-10-07") == 2
    assert "Typ" in capsys.readouterr().out


def test_unknown_option_name_is_an_error():
    field = {"id": "F", "type": "SINGLE_SELECT", "options": {"Neu": "O"}}
    with pytest.raises(RuntimeError, match="no option 'Bearbeitet'"):
        project_sync.to_field_value("Letztes Ereignis", field, "Bearbeitet")


def test_main_reports_failure_through_the_exit_code(monkeypatch, capsys):
    monkeypatch.setenv("EVENT_NAME", "issues")
    monkeypatch.setenv("EVENT_ACTION", "edited")
    monkeypatch.setenv("ISSUE_NODE_ID", "ISSUE_NODE")

    def boom(*_args, **_kwargs):
        raise RuntimeError("token rejected")

    monkeypatch.setattr(project_sync, "run_graphql", boom)
    assert project_sync.main() == 1
    assert "::error::token rejected" in capsys.readouterr().out


def test_main_fails_when_the_event_environment_is_missing(monkeypatch):
    monkeypatch.delenv("EVENT_NAME", raising=False)
    assert project_sync.main() == 1


def test_workflow_never_interpolates_event_text_into_the_shell():
    text = WORKFLOW.read_text()
    run_blocks = re.findall(r"^\s+run:\s*(.+)$", text, flags=re.MULTILINE)
    assert run_blocks, "workflow has no run step"
    assert not any("${{" in block for block in run_blocks)
    assert "github.event.issue.title" not in text
    assert "github.event.issue.body" not in text
    assert "github.event.comment" not in text


def workflow_jobs() -> dict[str, dict]:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]


def token_secrets(job: dict) -> set[str]:
    """The secrets a job names anywhere in its steps."""
    return set(re.findall(r"secrets\.(\w+)", yaml.safe_dump(job["steps"])))


def test_workflow_has_two_jobs_and_no_job_holds_both_tokens():
    jobs = workflow_jobs()
    assert set(jobs) == {"reply", "sync"}
    assert token_secrets(jobs["reply"]) == {"GITHUB_TOKEN"}
    assert token_secrets(jobs["sync"]) == {"PROJECT_SYNC_TOKEN"}


def test_workflow_gives_each_job_only_what_it_needs():
    document = yaml.safe_load(WORKFLOW.read_text())
    jobs = document["jobs"]
    assert document["permissions"] == {}
    assert jobs["reply"]["permissions"] == {"contents": "read", "issues": "write"}
    assert jobs["sync"]["permissions"] == {"contents": "read"}


def test_sync_also_runs_when_reply_failed_or_was_skipped():
    sync = workflow_jobs()["sync"]
    assert sync["needs"] == "reply"
    assert sync["if"].startswith("always()")
    assert "github.repository == 'shuette42/ecoflow-energy-ha'" in sync["if"]


def test_reply_runs_for_issue_comments_only_and_never_on_a_pull_request():
    condition = workflow_jobs()["reply"]["if"]
    assert "github.event_name == 'issue_comment'" in condition
    assert "!github.event.issue.pull_request" in condition
    assert "github.repository == 'shuette42/ecoflow-energy-ha'" in condition


def test_sync_has_no_pull_request_condition_because_the_date_is_written_there():
    assert "pull_request" not in workflow_jobs()["sync"]["if"]


def test_each_job_has_its_own_concurrency_group_that_never_cancels():
    document = yaml.safe_load(WORKFLOW.read_text())
    assert "concurrency" not in document
    groups = []
    for job in document["jobs"].values():
        assert job["concurrency"]["cancel-in-progress"] is False
        groups.append(job["concurrency"]["group"])
    # Two jobs of one issue must not queue behind each other: the text before
    # the expression (the group's name) differs.
    assert groups[0].split("${{")[0] != groups[1].split("${{")[0]
    assert "'all'" in groups[1]


def test_workflow_triggers_cover_events_schedule_dispatch_and_its_own_files():
    on = yaml.safe_load(WORKFLOW.read_text())[True]
    assert on["schedule"] == [{"cron": "15 5,17 * * *"}]
    assert "workflow_dispatch" in on
    assert on["push"]["branches"] == ["main"]
    assert set(on["push"]["paths"]) == {
        ".github/workflows/project-sync.yml",
        ".github/tools/project_sync.py",
    }


def test_checkout_keeps_no_credentials_and_takes_only_the_tools():
    for job in workflow_jobs().values():
        checkout = job["steps"][0]
        assert checkout["with"]["persist-credentials"] is False
        assert checkout["with"]["sparse-checkout"] == ".github/tools"
        assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])


def test_the_reply_job_runs_the_reply_argument():
    assert workflow_jobs()["reply"]["steps"][1]["run"].endswith("project_sync.py reply")


def test_the_two_replaced_workflows_are_gone():
    folder = ROOT / ".github" / "workflows"
    assert not (folder / "reporter-reply.yml").exists()
    assert not (folder / "dependabot-auto-merge.yml").exists()


# --- Status derived from labels -------------------------------------------


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["in-progress", "action:bugfix", "needs-info"], ("In Arbeit", "Keine")),
        (["in-progress", "ship-ready"], ("In Arbeit", "Keine")),
        (["ship-ready", "action:respond", "needs-info"], ("Auslieferung", "Freigabe")),
        (["ship-ready", "analysis-ready"], ("Auslieferung", "Freigabe")),
        (["action:respond", "needs-info"], ("Bereit", "Keine")),
        (["action:followup"], ("Bereit", "Keine")),
        (["action:respond", "analysis-ready"], ("Bereit", "Keine")),
        (["analysis-ready", "needs-info"], ("Review", "Freigabe")),
        (["needs-info", "priority:p2"], ("Wartet", "Reporter")),
    ],
)
def test_labels_decide_status_first_rule_wins(labels, expected):
    planned = project_sync.plan_status(labels, None, "labeled", "x")
    assert planned == [("Status", expected[0]), ("Wartet auf", expected[1])]


def test_a_staged_change_and_an_analysis_wait_on_different_statuses():
    # Both wait for the maintainer, but the board must tell a delivery click
    # apart from an analysis decision.
    ship = dict(project_sync.plan_status(["ship-ready"], None, "labeled", "ship-ready"))
    analysis = dict(
        project_sync.plan_status(["analysis-ready"], None, "labeled", "analysis-ready")
    )
    assert ship == {"Status": "Auslieferung", "Wartet auf": "Freigabe"}
    assert analysis == {"Status": "Review", "Wartet auf": "Freigabe"}


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("ship-ready", True),
        ("analysis-ready", True),
        ("in-progress", True),
        ("action:respond", True),
        ("needs-info", False),
        ("enhancement", False),
    ],
)
def test_claim_labels_include_ship_ready(label, expected):
    assert project_sync.is_claim_label(label) is expected


def test_removing_ship_ready_hands_the_issue_to_the_reporter():
    planned = project_sync.plan_status(["bug"], None, "unlabeled", "ship-ready")
    assert planned == [("Status", "Wartet"), ("Wartet auf", "Reporter")]


def test_ship_ready_label_writes_auslieferung_to_the_board(monkeypatch):
    fake = FakeGraphQL(labels=["bug", "ship-ready"], waiting_on="Reporter")
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    assert (
        project_sync.sync("issues", "labeled", "ISSUE_NODE", "2026-10-08", "ship-ready")
        == 3
    )
    values = {w["field"]: w["value"] for w in fake.writes()}
    assert values == {
        "F_DATE": {"date": "2026-10-08"},
        "F_STATUS": {"singleSelectOptionId": "S_Auslieferung"},
        "F_WAIT": {"singleSelectOptionId": "W_Freigabe"},
    }


def test_ship_ready_on_a_board_without_the_status_option_fails_loudly(monkeypatch):
    # The option has to exist before the label is used; a missing one must stop
    # the run with a named error instead of leaving the card on its old Status.
    nodes = [
        {
            **n,
            "options": [o for o in n["options"] if o["name"] != "Auslieferung"],
        }
        if n.get("name") == "Status"
        else n
        for n in FIELD_NODES
    ]
    fake = FakeGraphQL(nodes, labels=["ship-ready"])
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    with pytest.raises(RuntimeError, match="no option 'Auslieferung'"):
        project_sync.sync("issues", "labeled", "ISSUE_NODE", "2026-10-08", "ship-ready")


def test_needs_info_keeps_a_wait_reason_set_by_hand():
    planned = dict(project_sync.plan_status(["needs-info"], "Hardwaredaten", "labeled"))
    assert planned["Wartet auf"] == "Hardwaredaten"
    planned = dict(project_sync.plan_status(["needs-info"], "Keine", "labeled"))
    assert planned["Wartet auf"] == "Reporter"


def test_removing_the_last_claim_hands_the_issue_to_the_reporter():
    planned = project_sync.plan_status(
        ["bug", "priority:p2"], None, "unlabeled", "action:respond"
    )
    assert planned == [("Status", "Wartet"), ("Wartet auf", "Reporter")]


@pytest.mark.parametrize(
    ("action", "label"),
    [("unlabeled", "priority:p2"), ("labeled", "enhancement"), ("created", "")],
)
def test_labels_without_a_claim_leave_the_board_alone(action, label):
    assert project_sync.plan_status(["bug", "priority:p2"], None, action, label) == []


def test_labeled_event_writes_derived_status_to_the_board(monkeypatch):
    fake = FakeGraphQL(labels=["bug", "action:respond"], waiting_on="Reporter")
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    assert (
        project_sync.sync(
            "issues", "labeled", "ISSUE_NODE", "2026-10-08", "action:respond"
        )
        == 3
    )
    values = {w["field"]: w["value"] for w in fake.writes()}
    assert values == {
        "F_DATE": {"date": "2026-10-08"},
        "F_STATUS": {"singleSelectOptionId": "S_Bereit"},
        "F_WAIT": {"singleSelectOptionId": "W_Keine"},
    }


def test_wait_reason_is_read_from_this_board_not_another(monkeypatch):
    fake = FakeGraphQL(labels=["needs-info"])
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    project_sync.sync("issue_comment", "created", "ISSUE_NODE", "2026-10-08")
    values = {w["field"]: w["value"] for w in fake.writes()}
    assert values["F_WAIT"] == {"singleSelectOptionId": "W_Reporter"}


def test_closed_issue_keeps_the_status_the_builtin_workflow_set(monkeypatch):
    fake = FakeGraphQL(labels=["action:respond"], state="CLOSED")
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    project_sync.sync("issues", "closed", "ISSUE_NODE", "2026-10-08")
    assert "F_STATUS" not in {w["field"] for w in fake.writes()}


def test_workflow_listens_to_label_changes():
    text = WORKFLOW.read_text()
    assert "labeled, unlabeled" in text
    assert "LABEL_NAME: ${{ github.event.label.name }}" in text


# --- Antwort offen seit: who spoke last ------------------------------------


def posts_of(*items: tuple[str, str | None]) -> list:
    return [
        project_sync.Post(f"P{i}", at, who or "") for i, (at, who) in enumerate(items)
    ]


D8, D9 = "2026-12-08T10:00:00Z", "2026-12-09T10:00:00Z"
D10_AM, D10_PM = "2026-12-10T08:00:00Z", "2026-12-10T09:00:00Z"


@pytest.mark.parametrize(
    ("items", "closed_at", "acked", "expected"),
    [
        ([(D8, "rep")], None, set(), "2026-12-08"),
        ([(D8, "rep"), (D9, "rep")], None, set(), "2026-12-08"),
        ([(D8, "rep"), (D9, ME)], None, set(), None),
        ([(D8, "rep"), (D9, ME), (D10_AM, "rep")], None, set(), "2026-12-10"),
        ([(D8, "rep"), (D9, "")], None, set(), "2026-12-08"),
        ([(D8, "")], None, set(), "2026-12-08"),
        ([(D8, "rep")], None, {"P0"}, None),
        ([(D8, "rep"), (D9, "rep")], None, {"P0"}, "2026-12-09"),
        ([(D8, "rep"), (D9, "rep")], None, {"P1"}, None),
        # closed before the first day the board looks at closed threads
        ([("2026-12-05T10:00:00Z", "rep")], "2026-12-01T00:00:00Z", set(), None),
        (
            [("2026-12-11T10:00:00Z", "rep")],
            "2026-12-01T00:00:00Z",
            set(),
            "2026-12-11",
        ),
        ([(D10_PM, "rep")], D10_AM, set(), "2026-12-10"),
        ([(D10_AM, "rep")], D10_PM, set(), None),
    ],
)
def test_answer_open_since(items, closed_at, acked, expected):
    posts = posts_of(*items)
    assert project_sync.answer_open_since(posts, closed_at, acked) == expected


def test_a_bot_post_is_ignored_and_a_deleted_account_counts():
    node = make_thread(
        opened=(D8, "reporter"), comments=[(D9, "dependabot[bot]"), (D10_AM, None)]
    )
    posts = project_sync.parse_posts(node)
    assert [p.login for p in posts] == ["reporter", ""]
    assert project_sync.answer_open_since(posts[:1], None, set()) == "2026-12-08"


def test_unanswered_lists_every_outside_post_after_our_last():
    posts = posts_of((D8, "rep"), (D9, ME), (D10_AM, "rep"), (D10_PM, "other"))
    assert [p.id for p in project_sync.unanswered(posts, None)] == ["P2", "P3"]


def test_only_a_thumbs_up_by_the_maintainer_counts_as_an_answer(monkeypatch):
    fake = FakeGraphQL()
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    fake.acks = {"P0": ["somebody"], "P1": ["somebody", ME]}
    assert project_sync.load_acks(["P0", "P1"]) == {"P1"}
    fake.calls.clear()
    assert project_sync.load_acks([]) == set()
    assert fake.calls == []


def test_thread_queries_ask_for_logins_and_times_only():
    for query in (project_sync.thread_query(True), project_sync.thread_query(False)):
        for word in ("title", "body", "bodyText"):
            assert word not in query
    assert "projectItems" not in project_sync.thread_query(False)


def test_a_comment_writes_the_date_and_leaves_the_labels(monkeypatch):
    fake = FakeGraphQL(labels=["in-progress"])
    fake.issue["comments"]["nodes"].append(
        {"id": "C9", "createdAt": D9, "author": author("reporter")}
    )
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    gh: list = []
    monkeypatch.setattr(project_sync, "run_gh", gh.append)
    project_sync.sync("issue_comment", "created", "ISSUE_NODE", "2026-12-09")
    values = {w["field"]: w["value"] for w in fake.writes()}
    assert values["F_ANS"] == {"date": "2026-12-09"}
    assert gh == []


def test_a_comment_on_a_pull_request_writes_only_the_date(monkeypatch):
    fake = FakeGraphQL()
    fake.issue = make_thread(
        "ISSUE_NODE",
        kind="PullRequest",
        labels=["in-progress"],
        opened=(OPENED, "contrib"),
    )
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    project_sync.sync("issue_comment", "created", "ISSUE_NODE", "2026-12-09")
    assert [w["field"] for w in fake.writes()] == ["F_ANS"]
    assert "add" in fake.kinds()


def test_a_pull_request_without_an_open_question_gets_no_card(monkeypatch):
    fake = FakeGraphQL()
    fake.issue = make_thread(
        "ISSUE_NODE", kind="PullRequest", opened=(OPENED, ME), comments=[]
    )
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    project_sync.sync("issue_comment", "created", "ISSUE_NODE", "2026-12-09")
    assert fake.writes() == []
    assert "add" not in fake.kinds()


def test_a_thumbs_up_by_the_maintainer_leaves_the_date_empty(monkeypatch):
    fake = FakeGraphQL(opened_by="reporter")
    fake.acks = {"ISSUE_NODE": [ME]}
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    project_sync.sync("issue_comment", "created", "ISSUE_NODE", "2026-12-09")
    assert "F_ANS" not in {w["field"] for w in fake.writes()}


def test_a_stale_date_is_cleared_when_we_have_answered(monkeypatch):
    fake = FakeGraphQL()
    fake.issue = make_thread(
        "ISSUE_NODE", opened=(OPENED, ME), card={"since": "2026-12-08"}
    )
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    project_sync.sync("issue_comment", "created", "ISSUE_NODE", "2026-12-09")
    assert "clear" in fake.kinds()
    assert "F_ANS" not in {w["field"] for w in fake.writes()}


def test_write_value_clears_on_an_empty_value(fake):
    field = {"id": "F_ANS", "type": "DATE", "options": {}}
    project_sync.write_value("PROJECT", "ITEM", ANSWER, field, "")
    assert fake.kinds() == ["clear"]
    assert fake.calls[0][1] == {"project": "PROJECT", "item": "ITEM", "field": "F_ANS"}


# --- the label swap -------------------------------------------------------


def hand_back_with(monkeypatch, thread: dict) -> list:
    fake = FakeGraphQL()
    fake.issue = thread
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    calls: list = []
    monkeypatch.setattr(project_sync, "run_gh", calls.append)
    project_sync.hand_back("ISSUE_NODE")
    assert all(kind_of(q) != "set" for q, _ in fake.calls)
    return calls


SWAP = [
    ["issue", "edit", "7", "--add-label", "action:respond"],
    ["issue", "edit", "7", "--remove-label", "needs-info"],
]


@pytest.mark.parametrize(
    "label",
    [
        "in-progress",
        "ship-ready",
        "analysis-ready",
        "waiting-release",
        "action:bugfix",
        "action:respond",
        "bug",
    ],
)
def test_a_comment_beside_any_other_label_leaves_the_labels_alone(monkeypatch, label):
    thread = make_thread("ISSUE_NODE", 7, labels=[label])
    assert hand_back_with(monkeypatch, thread) == []


def test_needs_info_swaps_to_action_respond_adding_first(monkeypatch):
    thread = make_thread("ISSUE_NODE", 7, labels=["needs-info", "bug"])
    assert hand_back_with(monkeypatch, thread) == SWAP


@pytest.mark.parametrize("claim", ["in-progress", "analysis-ready", "action:bugfix"])
def test_needs_info_beside_a_claim_label_is_not_swapped(monkeypatch, claim):
    thread = make_thread("ISSUE_NODE", 7, labels=["needs-info", claim])
    assert hand_back_with(monkeypatch, thread) == []


def test_needs_info_beside_waiting_release_swaps_and_keeps_the_release_label(
    monkeypatch,
):
    thread = make_thread("ISSUE_NODE", 7, labels=["needs-info", "waiting-release"])
    assert hand_back_with(monkeypatch, thread) == SWAP


def test_a_run_stopped_between_add_and_remove_is_finished(monkeypatch):
    thread = make_thread("ISSUE_NODE", 7, labels=["needs-info", "action:respond"])
    assert hand_back_with(monkeypatch, thread) == SWAP[1:]


@pytest.mark.parametrize(
    "thread",
    [
        make_thread("ISSUE_NODE", 7, labels=["needs-info"], comments=[(D9, ME)]),
        make_thread("ISSUE_NODE", 7, labels=["needs-info"], state="CLOSED"),
        make_thread("ISSUE_NODE", 7, labels=["needs-info"], kind="PullRequest"),
        make_thread("ISSUE_NODE", 7, labels=["needs-info"], opened=(D8, "x[bot]")),
    ],
)
def test_no_swap_when_nobody_waits_for_an_answer(monkeypatch, thread):
    assert hand_back_with(monkeypatch, thread) == []


def test_a_thumbs_up_by_the_maintainer_means_no_swap(monkeypatch):
    fake = FakeGraphQL()
    fake.issue = make_thread("ISSUE_NODE", 7, labels=["needs-info"])
    fake.acks = {"ISSUE_NODE": [ME]}
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    calls: list = []
    monkeypatch.setattr(project_sync, "run_gh", calls.append)
    project_sync.hand_back("ISSUE_NODE")
    assert calls == []


def test_run_gh_passes_an_argument_list_without_a_shell(monkeypatch):
    seen: dict = {}

    def fake_run(args, **kwargs):
        seen.update(args=args, kwargs=kwargs)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    project_sync.run_gh(["issue", "edit", "7"])
    assert seen["args"][:4] == ["gh", "issue", "edit", "7"]
    assert not seen["kwargs"].get("shell")


# --- plan_status: waiting-release and a leftover Release -------------------


@pytest.mark.parametrize(
    "labels", [["waiting-release"], ["waiting-release", "needs-info"]]
)
def test_waiting_release_waits_on_the_release(labels):
    planned = project_sync.plan_status(labels, "Reporter", "labeled", "x")
    assert planned == [("Status", "Wartet"), ("Wartet auf", "Release")]


def test_a_claim_label_still_beats_waiting_release():
    planned = project_sync.plan_status(["waiting-release", "in-progress"], None, "x")
    assert planned[0] == ("Status", "In Arbeit")


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        ("Release", "Reporter"),
        (None, "Reporter"),
        ("Keine", "Reporter"),
        ("Hardwaredaten", "Hardwaredaten"),
        ("Freigabe", "Freigabe"),
    ],
)
def test_needs_info_without_waiting_release_names_the_wait(current, expected):
    planned = dict(project_sync.plan_status(["needs-info"], current, "labeled"))
    assert planned["Wartet auf"] == expected


# --- the sweep -------------------------------------------------------------


def board(monkeypatch, *threads, pages=None, nodes=None) -> FakeGraphQL:
    fake = FakeGraphQL(nodes)
    for t in threads:
        fake.snapshots[t["id"]] = [t]
        if (
            t["projectItems"]["nodes"][-1]["id"] == "ITEM"
            and (t["projectItems"]["nodes"][-1]["since"])
        ):
            fake.item_list.append(t["id"])
    noun = {"Issue": "issues", "PullRequest": "pullRequests"}
    for key in {(noun[t["__typename"]], t["state"]) for t in threads}:
        fake.lists[key] = [
            [t["id"] for t in threads if (noun[t["__typename"]], t["state"]) == key]
        ]
    fake.lists.update(pages or {})
    monkeypatch.setattr(project_sync, "run_graphql", fake)
    return fake


QUESTION = {"comments": [(D10_PM, "reporter")]}


def test_sweep_repairs_a_missed_question_and_stays_green_off_schedule(monkeypatch):
    thread = make_thread("T1", 5, opened=(OPENED, ME), **QUESTION)
    fake = board(monkeypatch, thread)
    assert project_sync.sweep(True, False, NOW) == 0
    values = {w["field"]: w["value"] for w in fake.writes()}
    assert values == {
        "F_TYPE": {"singleSelectOptionId": "O_ISSUE"},
        "F_ANS": {"date": "2026-12-10"},
    }
    assert fake.kinds().index("add") < fake.kinds().index("set")


def test_a_scheduled_sweep_repairs_first_and_then_ends_red(monkeypatch, capsys):
    thread = make_thread("T1", 5, opened=(OPENED, ME), **QUESTION)
    fake = board(monkeypatch, thread)
    assert project_sync.sweep(True, True, NOW) == 1
    assert fake.writes(), "repair must happen before the run ends red"
    out = capsys.readouterr().out
    assert "#5" in out and "2026-12-10" in out


def test_a_fresh_question_is_not_a_missed_event(monkeypatch):
    fresh = make_thread(
        "T1", 5, opened=(OPENED, ME), comments=[("2026-12-10T11:30:00Z", "rep")]
    )
    board(monkeypatch, fresh)
    assert project_sync.sweep(True, True, NOW) == 0


def test_a_board_that_already_matches_gets_no_write(monkeypatch):
    card = {"since": "2026-12-10", "status": "Wartet", "wait": "Reporter"}
    thread = make_thread(
        "T1", 5, labels=["needs-info"], opened=(OPENED, ME), card=card, **QUESTION
    )
    fake = board(monkeypatch, thread)
    fake.views = [{"id": "V", "name": "x", "filter": project_sync.VIEW_FILTER}]
    assert project_sync.sweep(True, True, NOW) == 0
    assert {"set", "clear", "add", "field_create", "view_create"}.isdisjoint(
        fake.kinds()
    )


def test_a_dry_run_writes_nothing(monkeypatch):
    thread = make_thread("T1", 5, opened=(OPENED, ME), **QUESTION)
    fake = board(
        monkeypatch, thread, nodes=[n for n in FIELD_NODES if n.get("name") != ANSWER]
    )
    assert project_sync.sweep(False, True, NOW) == 0
    assert {"set", "clear", "add", "field_create", "view_create"}.isdisjoint(
        fake.kinds()
    )


def test_a_merged_pull_request_loses_its_date_without_turning_red(monkeypatch):
    pr = make_thread(
        "PR1",
        9,
        kind="PullRequest",
        state="MERGED",
        closed_at=D10_AM,
        card={"since": "2026-12-05"},
    )
    fake = board(monkeypatch, pr)
    assert project_sync.sweep(True, True, NOW) == 0
    assert fake.kinds().count("clear") == 1


def test_an_open_pull_request_with_a_question_gets_a_card_and_the_date(monkeypatch):
    pr = make_thread("PR1", 9, kind="PullRequest", opened=(OPENED, "contrib"))
    fake = board(monkeypatch, pr)
    assert project_sync.sweep(True, True, NOW) == 0  # no event exists for a new PR
    assert [w["field"] for w in fake.writes()] == ["F_ANS"]


def test_every_page_of_a_list_is_read(monkeypatch):
    t1 = make_thread("T1", 1, opened=(OPENED, ME))
    t2 = make_thread("T2", 2, opened=(OPENED, ME))
    fake = board(monkeypatch, t1, t2, pages={("issues", "OPEN"): [["T1"], ["T2"]]})
    project_sync.sweep(True, False, NOW)
    assert {"T1", "T2"} <= set(fake.loaded)


def test_an_answer_arriving_between_list_and_write_wins(monkeypatch):
    stale = make_thread("T1", 5, opened=(OPENED, ME), **QUESTION)
    fresh = make_thread(
        "T1",
        5,
        opened=(OPENED, ME),
        comments=[(D10_PM, "reporter"), ("2026-12-10T11:00:00Z", ME)],
    )
    fake = board(monkeypatch, stale)
    fake.snapshots["T1"] = [stale, fresh]
    project_sync.sweep(True, False, NOW)
    assert fake.loaded.count("T1") == 2
    assert fake.writes() == [] and "add" not in fake.kinds()


def test_one_broken_thread_does_not_stop_the_others(monkeypatch):
    good = make_thread("T1", 5, opened=(OPENED, ME), **QUESTION)
    fake = board(monkeypatch, good, pages={("issues", "OPEN"): [["BAD", "T1"]]})
    fake.broken = {"BAD"}
    assert project_sync.sweep(True, False, NOW) == 1
    assert "F_ANS" in {w["field"] for w in fake.writes()}


def test_the_first_sweep_creates_field_then_view_and_stays_green(monkeypatch):
    thread = make_thread("T1", 5, opened=(OPENED, ME), **QUESTION)
    nodes = [n for n in FIELD_NODES if n.get("name") != ANSWER]
    fake = board(monkeypatch, thread, nodes=nodes)
    assert project_sync.sweep(True, True, NOW) == 0
    kinds = fake.kinds()
    assert kinds.count("field_create") == 1
    assert kinds[-1] == "view_create"
    assert "F_ANS" in {w["field"] for w in fake.writes()}


def test_an_existing_view_with_the_filter_is_not_created_again(monkeypatch):
    fake = board(monkeypatch, make_thread("T1", 1, opened=(OPENED, ME)))
    fake.views = [{"id": "V", "name": "x", "filter": project_sync.VIEW_FILTER}]
    project_sync.sweep(True, False, NOW)
    assert "view_create" not in fake.kinds()


def test_closed_issues_are_listed_from_the_cutoff_day_on(monkeypatch):
    fake = board(monkeypatch)
    project_sync.sweep(True, False, NOW)
    since = [
        v["since"] for q, v in fake.calls if kind_of(q) == "issues" and "since" in v
    ]
    assert since == ["2026-12-10T00:00:00Z"]


# --- entry point ------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "event", "expected"),
    [
        (["reply"], "issue_comment", ("hand_back", ("NODE",))),
        ([], "schedule", ("sweep", (True, True))),
        ([], "push", ("sweep", (True, False))),
        ([], "workflow_dispatch", ("sweep", (True, False))),
    ],
)
def test_main_routes_by_argument_and_event(monkeypatch, argv, event, expected):
    seen: list = []
    monkeypatch.setattr(
        project_sync, "hand_back", lambda *a: seen.append(("hand_back", a)) or 0
    )
    monkeypatch.setattr(
        project_sync, "sweep", lambda *a, **k: seen.append(("sweep", a)) or 0
    )
    monkeypatch.setenv("EVENT_NAME", event)
    monkeypatch.setenv("ISSUE_NODE_ID", "NODE")
    assert project_sync.main(argv) == 0
    assert seen == [expected]
