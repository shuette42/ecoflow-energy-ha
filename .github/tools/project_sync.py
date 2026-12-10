"""Mirror issue events onto the EcoFlow GitHub Project board.

GitHub's built-in project workflows cover "added", "closed" and "reopened" for
the Status field. They have no trigger for an edited issue, a new comment or a
label change, and they set only one field. This script fills that gap: for every
issue event it makes sure the issue sits on the board, stamps what just happened
and when, gives a brand-new issue its default Type and Control values, and
derives Status and "Wartet auf" from the issue's labels.

The labels are the source and the board follows them. Triage and the maintainer
only ever set labels, so whoever changes a label has changed the board.

It also keeps the date "Antwort offen seit": the UTC day of the first post by
somebody outside the maintainers that nobody has answered yet. The date is
always recomputed from who posted when (logins and times only) and never from
the value on the board, so every run repairs the one before. A scheduled sweep
checks all open threads and every card that still has a date.

Everything the event carries arrives through environment variables. Nothing
user-controlled (title, body, comment text) is read or interpolated, and no
query asks for it.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from typing import NamedTuple

PROJECT_OWNER = "shuette42"
PROJECT_NUMBER = 2
REPO_NAME = "ecoflow-energy-ha"
REPO_FULL = f"{PROJECT_OWNER}/{REPO_NAME}"
# Errors a single thread may raise without stopping the run.
THREAD_ERRORS = (RuntimeError, KeyError, TypeError, ValueError)

# Logins whose posts count as our word, and whose thumbs-up counts as "seen".
MAINTAINERS = frozenset({"shuette42", "shuette42-bot"})
ACK_LOGIN = "shuette42"

ANSWER_FIELD = "Antwort offen seit"
# Closed threads only count posts from this day on, so old threads stay quiet.
CLOSED_FROM = "2026-12-10"
CLOSED_WINDOW_DAYS = 60
# A scheduled sweep is red only for a question older than this and still undated.
MISSED_AFTER_MINUTES = 60
SWEEP_EVENTS = frozenset({"schedule", "workflow_dispatch", "push"})
VIEW_NAME = "Antwort offen"
# ANSWER_FIELD the way a board filter spells it: lower case, hyphens.
VIEW_FILTER = "has:antwort-offen-seit"
VIEW_COLUMNS = ("Title", "Antwort offen seit", "Status", "Wartet auf", "Typ")

# Board field names. The board itself is German, so the values stay German.
EVENT_FIELD = "Letztes Ereignis"
DATE_FIELD = "Letzte Änderung"

# (event name, action) -> option of the "last event" single-select field.
EVENT_OPTIONS = {
    ("issues", "opened"): "Neu",
    ("issues", "edited"): "Bearbeitet",
    ("issues", "closed"): "Geschlossen",
    ("issues", "reopened"): "Wieder geöffnet",
    ("issue_comment", "created"): "Kommentiert",
}

# Set once, when the issue is first opened. Later events leave them alone so a
# hand-made change on the board is never overwritten. "Steuerung" is deliberately
# not here: an empty field means "observe", and the first value has to come from
# the maintainer so that the field value's creator names the maintainer.
NEW_ISSUE_DEFAULTS = {"Typ": "Issue"}

# A label change has no "last event" option of its own; it gets the date stamp
# and the derived Status.
LABEL_EVENTS = {("issues", "labeled"), ("issues", "unlabeled")}

STATUS_FIELD = "Status"
WAITING_FIELD = "Wartet auf"
NO_WAIT = "Keine"

# Labels that say who holds the issue. "in-progress", "ship-ready" and
# "analysis-ready" are claims, every "action:" label means the maintainer owes
# the next step, and "needs-info" means a person outside owes it. The two
# "-ready" labels both wait for the maintainer, but for different things:
# "analysis-ready" for the decision on an analysis, "ship-ready" for the click
# that delivers a finished, staged change.
IN_PROGRESS = "in-progress"
SHIP_READY = "ship-ready"
ANALYSIS_READY = "analysis-ready"
NEEDS_INFO = "needs-info"
WAITING_RELEASE = "waiting-release"
RESPOND = "action:respond"
ACTION_PREFIX = "action:"


def is_claim_label(name: str) -> bool:
    """True for a label whose removal hands the issue to somebody else."""
    return name.startswith(ACTION_PREFIX) or name in (
        IN_PROGRESS,
        SHIP_READY,
        ANALYSIS_READY,
    )


def plan_status(
    labels: list[str],
    waiting_on: str | None,
    action: str,
    label_name: str = "",
) -> list[tuple[str, str]]:
    """Return the Status and "Wartet auf" values the labels imply.

    The first matching rule wins:

    1. in-progress        -> In Arbeit, nothing to wait for
    2. ship-ready         -> Auslieferung, waiting for the maintainer's approval
    3. any action: label  -> Bereit, the maintainer owes the next step
    4. analysis-ready     -> Review, waiting for the maintainer's decision
    5. waiting-release    -> Wartet, on the release
    6. needs-info         -> Wartet, on what the board already names
                             (Hardwaredaten, ...) or else the reporter; a
                             leftover "Release" without the label is the reporter
    7. a claim label was just removed and none of the above holds
                          -> Wartet, as in rule 6: our step is done

    Anything else returns nothing, so a value set by hand on the board stays.
    """
    names = set(labels)
    named_wait = (
        waiting_on
        if waiting_on and waiting_on not in (NO_WAIT, "Release")
        else "Reporter"
    )
    if IN_PROGRESS in names:
        return [(STATUS_FIELD, "In Arbeit"), (WAITING_FIELD, NO_WAIT)]
    if SHIP_READY in names:
        return [(STATUS_FIELD, "Auslieferung"), (WAITING_FIELD, "Freigabe")]
    if any(n.startswith(ACTION_PREFIX) for n in names):
        return [(STATUS_FIELD, "Bereit"), (WAITING_FIELD, NO_WAIT)]
    if ANALYSIS_READY in names:
        return [(STATUS_FIELD, "Review"), (WAITING_FIELD, "Freigabe")]
    if WAITING_RELEASE in names:
        return [(STATUS_FIELD, "Wartet"), (WAITING_FIELD, "Release")]
    if NEEDS_INFO in names:
        return [(STATUS_FIELD, "Wartet"), (WAITING_FIELD, named_wait)]
    if action == "unlabeled" and is_claim_label(label_name):
        return [(STATUS_FIELD, "Wartet"), (WAITING_FIELD, named_wait)]
    return []


FIELDS_QUERY = """
query($owner: String!, $number: Int!) {
  user(login: $owner) {
    projectV2(number: $number) {
      id
      fields(first: 50) {
        nodes {
          ... on ProjectV2Field { id name dataType }
          ... on ProjectV2SingleSelectField { id name options { id name } }
        }
      }
    }
  }
}
"""

ADD_ITEM_MUTATION = """
mutation($project: ID!, $content: ID!) {
  addProjectV2ItemById(input: {projectId: $project, contentId: $content}) {
    item { id }
  }
}
"""

AUTHOR = "author { login __typename }"
THREAD_PARTS = f"""
  id number state closedAt createdAt {AUTHOR}
  labels(first: 50) {{ nodes {{ name }} }}
  comments(last: 100) {{ nodes {{ id createdAt {AUTHOR} }} }}
"""
# A review counts from the day it was submitted; a draft has no such day.
REVIEW_PARTS = f"reviews(last: 50) {{ nodes {{ id createdAt: submittedAt {AUTHOR} }} }}"
# Only our own card on the board is read, and only three of its values.
BOARD_PARTS = """
  projectItems(first: 20) {
    nodes {
      id
      isArchived
      project { id }
      status: fieldValueByName(name: "Status") {
        ... on ProjectV2ItemFieldSingleSelectValue { name }
      }
      wait: fieldValueByName(name: "Wartet auf") {
        ... on ProjectV2ItemFieldSingleSelectValue { name }
      }
      since: fieldValueByName(name: "Antwort offen seit") {
        ... on ProjectV2ItemFieldDateValue { date }
      }
    }
  }
"""

ACKS_QUERY = """
query($ids: [ID!]!) {
  nodes(ids: $ids) {
    ... on Reactable {
      id
      reactions(content: THUMBS_UP, first: 100) { nodes { user { login } } }
    }
  }
}
"""

PAGE_INFO = "pageInfo { hasNextPage endCursor }"
ISSUES_QUERY = f"""
query($owner: String!, $name: String!, $states: [IssueState!], $since: DateTime,
      $cursor: String) {{
  repository(owner: $owner, name: $name) {{
    issues(first: 100, after: $cursor, states: $states, filterBy: {{since: $since}}) {{
      nodes {{ id }} {PAGE_INFO}
    }}
  }}
}}
"""
PRS_QUERY = f"""
query($owner: String!, $name: String!, $states: [PullRequestState!], $cursor: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequests(first: 100, after: $cursor, states: $states) {{
      nodes {{ id }} {PAGE_INFO}
    }}
  }}
}}
"""
ITEMS_QUERY = f"""
query($owner: String!, $number: Int!, $cursor: String) {{
  user(login: $owner) {{
    projectV2(number: $number) {{
      items(first: 100, after: $cursor) {{
        nodes {{
          content {{
            ... on Issue {{ id repository {{ nameWithOwner }} }}
            ... on PullRequest {{ id repository {{ nameWithOwner }} }}
          }}
          since: fieldValueByName(name: "{ANSWER_FIELD}") {{
            ... on ProjectV2ItemFieldDateValue {{ date }}
          }}
        }}
        {PAGE_INFO}
      }}
    }}
  }}
}}
"""

CLEAR_VALUE_MUTATION = """
mutation($project: ID!, $item: ID!, $field: ID!) {
  clearProjectV2ItemFieldValue(
    input: {projectId: $project, itemId: $item, fieldId: $field}
  ) {
    projectV2Item { id }
  }
}
"""
CREATE_FIELD_MUTATION = """
mutation($project: ID!, $name: String!) {
  createProjectV2Field(input: {projectId: $project, dataType: DATE, name: $name}) {
    projectV2Field { ... on ProjectV2Field { id } }
  }
}
"""
VIEWS_QUERY = """
query($project: ID!) {
  node(id: $project) {
    ... on ProjectV2 { views(first: 50) { nodes { id name filter } } }
  }
}
"""
# createProjectV2View takes no filter: the filter goes through the update.
CREATE_VIEW_MUTATION = """
mutation($project: ID!, $name: String!) {
  createProjectV2View(
    input: {projectId: $project, name: $name, layout: TABLE_LAYOUT}
  ) {
    projectV2View { id }
  }
}
"""
UPDATE_VIEW_MUTATION = """
mutation($view: ID!, $filter: String!, $fields: [ID!]) {
  updateProjectV2View(
    input: {viewId: $view, filter: $filter, configuration: {visibleFieldIds: $fields}}
  ) {
    projectV2View { id }
  }
}
"""
UNARCHIVE_MUTATION = """
mutation($project: ID!, $item: ID!) {
  unarchiveProjectV2Item(input: {projectId: $project, itemId: $item}) {
    item { id }
  }
}
"""

SET_VALUE_MUTATION = """
mutation($project: ID!, $item: ID!, $field: ID!, $value: ProjectV2FieldValue!) {
  updateProjectV2ItemFieldValue(
    input: {projectId: $project, itemId: $item, fieldId: $field, value: $value}
  ) {
    projectV2Item { id }
  }
}
"""


def run_graphql(query: str, **variables: object) -> dict:
    """Run one GraphQL call through the gh CLI and return its data object."""
    # A JSON body keeps input-object variables (the field value) typed correctly,
    # which the -f/-F flags cannot do.
    body = json.dumps({"query": query, "variables": variables})
    result = subprocess.run(
        ["gh", "api", "graphql", "--input", "-"],
        input=body,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"gh api graphql failed: {result.stderr.strip()}")
    payload = json.loads(result.stdout)
    if payload.get("errors"):
        raise RuntimeError(f"GraphQL errors: {payload['errors']}")
    return payload["data"]


def load_project() -> tuple[str, dict[str, dict]]:
    """Return the project id and its fields keyed by name."""
    data = run_graphql(FIELDS_QUERY, owner=PROJECT_OWNER, number=PROJECT_NUMBER)
    project = (data.get("user") or {}).get("projectV2")
    if not project:
        raise RuntimeError(f"Project {PROJECT_OWNER}/{PROJECT_NUMBER} not found")
    fields = {}
    for node in project["fields"]["nodes"]:
        if not node or "name" not in node:
            continue
        options = {o["name"]: o["id"] for o in node.get("options", [])}
        fields[node["name"]] = {
            "id": node["id"],
            "type": node.get("dataType", "SINGLE_SELECT"),
            "options": options,
        }
    return project["id"], fields


def plan_updates(event_name: str, action: str, today: str) -> list[tuple[str, str]]:
    """Return the stamp (field name, value) pairs to write for this event.

    The value is an option name for single-select fields and an ISO date for the
    date field. A label change gets the date only. An event the board does not
    track yields no updates.
    """
    if (event_name, action) in LABEL_EVENTS:
        return [(DATE_FIELD, today)]
    option = EVENT_OPTIONS.get((event_name, action))
    if option is None:
        return []
    updates = [(EVENT_FIELD, option), (DATE_FIELD, today)]
    if (event_name, action) == ("issues", "opened"):
        updates += list(NEW_ISSUE_DEFAULTS.items())
    return updates


def to_field_value(field_name: str, field: dict, value: str) -> dict:
    """Build the ProjectV2FieldValue payload for one field."""
    if field["type"] == "DATE":
        return {"date": value}
    if field["type"] == "TEXT":
        return {"text": value}
    option_id = field["options"].get(value)
    if option_id is None:
        # The log is public: the field is named, no value and no option list.
        raise RuntimeError(f"Field '{field_name}' has no option for the value to write")
    return {"singleSelectOptionId": option_id}


def write_value(
    project_id: str, item_id: str, name: str, field: dict, value: str
) -> None:
    """Set a field value, or clear the field when the value is empty."""
    if value:
        run_graphql(
            SET_VALUE_MUTATION,
            project=project_id,
            item=item_id,
            field=field["id"],
            value=to_field_value(name, field, value),
        )
    else:
        run_graphql(
            CLEAR_VALUE_MUTATION, project=project_id, item=item_id, field=field["id"]
        )


def run_gh(args: list[str]) -> None:
    """Run one gh command as an argument list (no shell) against this repository."""
    result = subprocess.run(
        ["gh", *args, "-R", f"{PROJECT_OWNER}/{REPO_NAME}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()}")


# --- Who spoke when ---------------------------------------------------------
# Times are UTC strings like 2026-12-10T09:00:00Z, so they compare as text.


class Post(NamedTuple):
    id: str
    at: str
    login: str


def parse_posts(node: dict) -> list[Post]:
    """Opening post, comments and reviews of a thread, oldest first, bots dropped.

    A deleted account has no login and counts as outside.
    """
    nodes = [node]
    for key in ("comments", "reviews"):
        nodes += (node.get(key) or {}).get("nodes", [])
    posts = []
    for n in nodes:
        who = (n or {}).get("author") or {}
        login = who.get("login", "")
        if not n or not n.get("createdAt"):
            continue  # a review that was never submitted has no day
        if who.get("__typename") != "Bot" or login in MAINTAINERS:
            posts.append(Post(n["id"], n["createdAt"], login))
    return sorted(posts, key=lambda p: p.at)


def unanswered(
    posts: list[Post], closed_at: str | None, acked: frozenset | set = frozenset()
) -> list[Post]:
    """Outside posts after the latest answer.

    An answer is one of our posts, a post carrying our thumbs-up, or the closing
    of the thread. A closed thread only counts posts from CLOSED_FROM on.
    """
    marks = [p.at for p in posts if p.login in MAINTAINERS or p.id in acked]
    if closed_at is not None:
        marks += [closed_at, f"{CLOSED_FROM}T00:00:00Z"]
    cutoff = max(marks, default="")
    return [p for p in posts if p.login not in MAINTAINERS and p.at > cutoff]


def answer_open_since(
    posts: list[Post], closed_at: str | None, acked: frozenset | set
) -> str | None:
    """UTC day of the first outside post nobody answered, else None."""
    pending = unanswered(posts, closed_at, acked)
    return pending[0].at[:10] if pending else None


def load_acks(ids: list[str]) -> set[str]:
    """Ids among `ids` that carry a thumbs-up by the maintainer (by login)."""
    acked: set[str] = set()
    for start in range(0, len(ids), 100):
        for n in run_graphql(ACKS_QUERY, ids=ids[start : start + 100])["nodes"]:
            reactions = ((n or {}).get("reactions") or {}).get("nodes", [])
            if any((r.get("user") or {}).get("login") == ACK_LOGIN for r in reactions):
                acked.add(n["id"])
    return acked


class Thread(NamedTuple):
    kind: str
    id: str
    number: int
    state: str
    closed_at: str | None
    labels: list[str]
    posts: list[Post]
    item_id: str | None = None
    status: str | None = None
    waiting_on: str | None = None
    since: str | None = None
    archived: bool = False


def one_line(text: object, limit: int = 200) -> str:
    """Error text for a public log: one line, cut."""
    return " ".join(str(text).split())[:limit]


def thread_query(with_board: bool) -> str:
    board = BOARD_PARTS if with_board else ""
    return (
        "query($id: ID!) { node(id: $id) { __typename "
        f"... on Issue {{ {THREAD_PARTS} {board} }} "
        f"... on PullRequest {{ {THREAD_PARTS} {REVIEW_PARTS} {board} }} }} }}"
    )


def load_thread(node_id: str, project_id: str | None = None) -> Thread:
    """Read an issue or pull request live (and our card when a project id is given)."""
    node = (
        run_graphql(thread_query(project_id is not None), id=node_id).get("node") or {}
    )
    state = node.get("state", "")
    card: dict = {}
    for item in (node.get("projectItems") or {}).get("nodes", []):
        if item and (item.get("project") or {}).get("id") == project_id:
            card = item
    return Thread(
        kind=node.get("__typename", ""),
        id=node_id,
        number=node.get("number", 0),
        state=state,
        closed_at=None if state == "OPEN" else (node.get("closedAt") or ""),
        labels=[n["name"] for n in (node.get("labels") or {}).get("nodes", []) if n],
        posts=parse_posts(node) if node else [],
        item_id=card.get("id"),
        status=(card.get("status") or {}).get("name"),
        waiting_on=(card.get("wait") or {}).get("name"),
        since=(card.get("since") or {}).get("date"),
        archived=bool(card.get("isArchived")),
    )


def open_post(thread: Thread) -> Post | None:
    """The first outside post nobody answered (closed threads: see `unanswered`)."""
    pending = unanswered(thread.posts, thread.closed_at)
    if not pending:
        return None
    acked = load_acks([p.id for p in pending])
    still = unanswered(thread.posts, thread.closed_at, acked)
    return still[0] if still else None


# --- The label swap ---------------------------------------------------------


def hand_back(node_id: str) -> int:
    """After an outside comment on a needs-info issue, hand it back to us.

    Adds action:respond first and removes needs-info second, so an interrupted
    run leaves the issue visible and the next comment finishes the swap. It never
    touches waiting-release and never acts beside another claim label. Returns the
    number of label edits.
    """
    thread = load_thread(node_id)
    if (
        thread.kind != "Issue"
        or thread.state != "OPEN"
        or NEEDS_INFO not in thread.labels
        or {n for n in thread.labels if is_claim_label(n)} - {RESPOND}
        or open_post(thread) is None
    ):
        return 0
    number = str(thread.number)
    edits = 0
    if RESPOND not in thread.labels:
        run_gh(["issue", "edit", number, "--add-label", RESPOND])
        edits += 1
    run_gh(["issue", "edit", number, "--remove-label", NEEDS_INFO])
    print(f"Issue #{number}: needs-info handed back with {RESPOND}")
    return edits + 1


# --- One event --------------------------------------------------------------


def sync(
    event_name: str,
    action: str,
    issue_node_id: str,
    today: str,
    label_name: str = "",
) -> int:
    """Write the planned updates for one event. Returns the number written."""
    updates = plan_updates(event_name, action, today)
    if not updates:
        print(f"No board update for {event_name}/{action}")
        return 0

    project_id, fields = load_project()

    # A closed issue gets its Status from the built-in workflow; the labels it
    # still carries say nothing about who holds it.
    thread = load_thread(issue_node_id, project_id)
    if thread.kind == "Issue" and thread.state == "OPEN":
        updates += plan_status(thread.labels, thread.waiting_on, action, label_name)

    # The two stamp fields are the point of this workflow: when they are missing
    # the run must fail loudly instead of looking like it worked.
    for required in (EVENT_FIELD, DATE_FIELD):
        if required not in fields:
            raise RuntimeError(
                f"Project field '{required}' is missing; "
                "create it before enabling this workflow"
            )

    post = open_post(thread)
    day = post.at[:10] if post else ""
    if thread.kind == "PullRequest":
        # A pull request gets only the date, and a card only when it is set.
        updates = []
        if not day and thread.item_id is None:
            print("Pull request without an open question: no card")
            return 0
    if ANSWER_FIELD not in fields:
        print(f"::warning::Project field '{ANSWER_FIELD}' not found, the sweep adds it")
    elif day != (thread.since or ""):
        updates.append((ANSWER_FIELD, day))

    added = run_graphql(ADD_ITEM_MUTATION, project=project_id, content=issue_node_id)
    item_id = added["addProjectV2ItemById"]["item"]["id"]
    if thread.archived and day:
        run_graphql(UNARCHIVE_MUTATION, project=project_id, item=item_id)

    written = 0
    for name, value in updates:
        field = fields.get(name)
        if field is None:
            print(f"::warning::Project field '{name}' not found, skipped")
            continue
        write_value(project_id, item_id, name, field, value)
        written += 1
    print(f"Wrote {written} field(s) for {event_name}/{action}")
    return written


# --- The sweep ----------------------------------------------------------------


def _pages(query: str, pick: Callable[[dict], dict], **variables: object) -> Iterator:
    cursor = None
    while True:
        connection = pick(run_graphql(query, cursor=cursor, **variables))
        yield from connection["nodes"]
        if not connection["pageInfo"]["hasNextPage"]:
            return
        cursor = connection["pageInfo"]["endCursor"]


def _stamp(moment: datetime.datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def thread_ids(project_id: str, fields: dict, now: datetime.datetime) -> list[str]:
    """Every thread the sweep looks at: open ones, recently closed ones, dated cards.

    Closed pull requests are found through their dated card only, so a comment on
    one whose event was lost is not repaired here.
    """
    since = max(
        _stamp(now - datetime.timedelta(days=CLOSED_WINDOW_DAYS)),
        f"{CLOSED_FROM}T00:00:00Z",
    )
    repo = {"owner": PROJECT_OWNER, "name": REPO_NAME}
    ids = [
        n["id"]
        for n in _pages(
            ISSUES_QUERY, lambda d: d["repository"]["issues"], states=["OPEN"], **repo
        )
    ]
    ids += [
        n["id"]
        for n in _pages(
            ISSUES_QUERY,
            lambda d: d["repository"]["issues"],
            states=["CLOSED"],
            since=since,
            **repo,
        )
    ]
    ids += [
        n["id"]
        for n in _pages(
            PRS_QUERY,
            lambda d: d["repository"]["pullRequests"],
            states=["OPEN"],
            **repo,
        )
    ]
    if ANSWER_FIELD in fields:
        for n in _pages(
            ITEMS_QUERY,
            lambda d: d["user"]["projectV2"]["items"],
            owner=PROJECT_OWNER,
            number=PROJECT_NUMBER,
        ):
            content = n.get("content") or {}
            # The token reaches every repository on the board: only ours counts.
            if (
                content.get("id")
                and (content.get("repository") or {}).get("nameWithOwner") == REPO_FULL
                and (n.get("since") or {}).get("date")
            ):
                ids.append(content["id"])
    return list(dict.fromkeys(ids))


def plan_thread(
    node_id: str, project_id: str
) -> tuple[Thread, Post | None, list[tuple[str, str]]]:
    """Read one thread and return what its card should change."""
    thread = load_thread(node_id, project_id)
    post = open_post(thread)
    changes: list[tuple[str, str]] = []
    if thread.kind == "Issue" and thread.state == "OPEN":
        planned = dict(plan_status(thread.labels, thread.waiting_on, "sync"))
        for name, current in (
            (STATUS_FIELD, thread.status),
            (WAITING_FIELD, thread.waiting_on),
        ):
            if planned.get(name) not in (None, current):
                changes.append((name, planned[name]))
    day = post.at[:10] if post else ""
    # An archived card with an open question counts as a change even when its day
    # is right: writing the day again brings the card back into the views.
    if day != (thread.since or "") or (day and thread.archived):
        changes.append((ANSWER_FIELD, day))
    return thread, post, changes


def apply_changes(
    project_id: str, fields: dict, thread: Thread, changes: list[tuple[str, str]]
) -> None:
    item_id = thread.item_id
    if item_id is None:
        added = run_graphql(ADD_ITEM_MUTATION, project=project_id, content=thread.id)
        item_id = added["addProjectV2ItemById"]["item"]["id"]
        if thread.kind == "Issue":
            changes = [*NEW_ISSUE_DEFAULTS.items(), *changes]
    elif thread.archived and any(n == ANSWER_FIELD and v for n, v in changes):
        # A date on an archived card would be written and never seen.
        run_graphql(UNARCHIVE_MUTATION, project=project_id, item=item_id)
    for name, value in changes:
        if name not in fields:
            raise RuntimeError(f"The board has no field '{name}'")
        write_value(project_id, item_id, name, fields[name], value)


def check_answer_field(fields: dict) -> None:
    """An existing field of that name has to be a date field."""
    field = fields.get(ANSWER_FIELD)
    if field is not None and field["type"] != "DATE":
        raise RuntimeError(f"Project field '{ANSWER_FIELD}' exists but is not a date")


def ensure_field(project_id: str, fields: dict) -> bool:
    """Create the date field when it is missing (only the sweep calls this).

    The id comes from the create answer and the field is entered into `fields`.
    """
    check_answer_field(fields)
    if ANSWER_FIELD in fields:
        return False
    created = run_graphql(CREATE_FIELD_MUTATION, project=project_id, name=ANSWER_FIELD)
    new_id = created["createProjectV2Field"]["projectV2Field"]["id"]
    fields[ANSWER_FIELD] = {"id": new_id, "type": "DATE", "options": {}}
    return True


def ensure_view(project_id: str, fields: dict) -> None:
    """Make sure a table view shows the cards with a date.

    The filter cannot be set on create. A view with our filter is done, a view
    with our name and another filter was changed by hand and stays, a view with
    our name and no filter gets the filter, else a view is created and filtered.
    """
    views = run_graphql(VIEWS_QUERY, project=project_id)["node"]["views"]["nodes"]
    if any(v.get("filter") == VIEW_FILTER for v in views):
        return
    named = [v for v in views if v.get("name") == VIEW_NAME]
    if any(v.get("filter") for v in named):
        return
    if named:
        view_id = named[0]["id"]
    else:
        made = run_graphql(CREATE_VIEW_MUTATION, project=project_id, name=VIEW_NAME)
        view_id = made["createProjectV2View"]["projectV2View"]["id"]
    columns = [fields[name]["id"] for name in VIEW_COLUMNS if name in fields]
    run_graphql(UPDATE_VIEW_MUTATION, view=view_id, filter=VIEW_FILTER, fields=columns)


def sweep(apply: bool, loud: bool, now: datetime.datetime | None = None) -> int:
    """Bring every card's date, Status and "Wartet auf" in line with the threads.

    Returns the exit code: 1 when a thread could not be handled, or when `loud`
    and an issue had a question older than an hour and no date (an event was
    missed; the sweep repairs it first and then ends red).
    """
    now = now or datetime.datetime.now(datetime.UTC)
    project_id, fields = load_project()
    if apply:
        created = ensure_field(project_id, fields)
    else:
        check_answer_field(fields)
        created = ANSWER_FIELD not in fields
    stale = _stamp(now - datetime.timedelta(minutes=MISSED_AFTER_MINUTES))
    failed, missed, changed = 0, [], 0
    ids = thread_ids(project_id, fields, now)
    for node_id in ids:
        try:
            thread, post, changes = plan_thread(node_id, project_id)
            if changes and apply:
                # Read again right before writing: a comment may have arrived.
                thread, post, changes = plan_thread(node_id, project_id)
            if not changes:
                continue
            # The log is public: number and field name, and the days of the date.
            for name, value in changes:
                if name == ANSWER_FIELD:
                    old = thread.since or "empty"
                    print(f"#{thread.number} {name}: {old} -> {value or 'empty'}")
                else:
                    print(f"#{thread.number} {name}: corrected")
            changed += len(changes)
            if apply:
                apply_changes(project_id, fields, thread, changes)
            if (
                post
                and thread.kind == "Issue"
                and thread.since is None
                and post.at < stale
            ):
                missed.append((thread.number, post.at[:10]))
        except THREAD_ERRORS as err:
            failed += 1
            print(f"::error::thread {node_id} failed: {one_line(err)}")
    if loud and not created:
        for number, day in missed:
            print(
                f"::error::issue #{number}: unanswered since {day} had no date "
                "(an event was missed, or the date was cleared by hand); repaired"
            )
    if apply:
        try:
            ensure_view(project_id, fields)
        except THREAD_ERRORS as err:
            failed += 1
            print(f"::error::view '{VIEW_NAME}' failed: {one_line(err)}")
    print(f"Checked {len(ids)} thread(s): {changed} change(s), {failed} failed")
    return 1 if failed or (loud and not created and missed) else 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    today = datetime.datetime.now(datetime.UTC).date().isoformat()
    try:
        if args[:1] == ["reply"]:
            hand_back(os.environ["ISSUE_NODE_ID"])
            return 0
        event = os.environ["EVENT_NAME"]
        if event in SWEEP_EVENTS:
            return sweep(True, event == "schedule")
        sync(
            event,
            os.environ["EVENT_ACTION"],
            os.environ["ISSUE_NODE_ID"],
            today,
            os.environ.get("LABEL_NAME", ""),
        )
    except THREAD_ERRORS as err:
        print(f"::error::{one_line(err)}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
