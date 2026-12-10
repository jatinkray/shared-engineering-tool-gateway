"""One-shot seed for the local compose stack. Safe to rerun.

Loads the gateway's packaged sample data into Gitea (org, repositories, branches, work-item issues),
loads the documentation preseed (index settings plus documents) into Meilisearch, then writes a
Gitea API token to /shared/gitea_token for the gateway. All data is fictional. Standard library
only, so it runs in a plain python image.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

GITEA = os.environ.get("GITEA_URL", "http://gitea:3000").rstrip("/")
MEILI = os.environ.get("MEILI_URL", "http://meilisearch:7700").rstrip("/")
MEILI_KEY = os.environ["MEILI_KEY"]
ADMIN_USER = os.environ.get("GITEA_ADMIN_USER", "gateway-admin")
ADMIN_PASSWORD = os.environ["GITEA_ADMIN_PASSWORD"]
ORG = os.environ.get("GITEA_ORG", "engineering")
INDEX = os.environ.get("MEILI_INDEX", "documentation")
DATA = Path(os.environ.get("SEED_DATA", "/seed/sample_data.json"))
DOCS = Path(os.environ.get("SEED_DOCS", "/seed/documentation.json"))
TOKEN_FILE = Path(os.environ.get("TOKEN_FILE", "/shared/gitea_token"))
WORK_ITEM_REPO = "work-items"
STATUS_COLORS = {"To Do": "#6c757d", "In Progress": "#0d6efd", "Done": "#198754"}


def call(
    method: str, url: str, body: Any = None, headers: dict[str, str] | None = None
) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw) if raw else None
        except ValueError:
            return exc.code, None


def ok(status: int, *allowed: int) -> None:
    if status not in (200, 201, 204, *allowed):
        sys.exit(f"seed failed: unexpected HTTP {status}")


def basic() -> dict[str, str]:
    pair = base64.b64encode(f"{ADMIN_USER}:{ADMIN_PASSWORD}".encode()).decode()
    return {"Authorization": f"Basic {pair}"}


def gitea_token() -> str:
    # Reuse the token from a previous run; Gitea shows a token's value only when it is created.
    if TOKEN_FILE.exists() and TOKEN_FILE.read_text().strip():
        token = TOKEN_FILE.read_text().strip()
        status, _ = call("GET", f"{GITEA}/api/v1/user", headers={"Authorization": f"token {token}"})
        if status == 200:
            return token
    name = f"gateway-{int(time.time())}"
    # Read-only scopes: the gateway's tools only read repositories and issues.
    status, body = call(
        "POST",
        f"{GITEA}/api/v1/users/{ADMIN_USER}/tokens",
        {"name": name, "scopes": ["read:repository", "read:issue", "read:organization"]},
        basic(),
    )
    ok(status)
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_text(body["sha1"])
    return str(body["sha1"])


def seed_gitea(data: dict[str, Any]) -> None:
    auth = basic()
    api = f"{GITEA}/api/v1"
    status, _ = call("POST", f"{api}/orgs", {"username": ORG, "visibility": "private"}, auth)
    ok(status, 422)  # 422: org already exists

    for repo in data["repositories"].values():
        status, _ = call(
            "POST",
            f"{api}/orgs/{ORG}/repos",
            {
                "name": repo["id"],
                "description": repo["name"],
                "auto_init": True,
                "default_branch": repo["default_branch"],
                "private": True,
            },
            auth,
        )
        ok(status, 409)  # 409: repository already exists
        for branch in repo["branches"]:
            if branch == repo["default_branch"]:
                continue
            status, _ = call(
                "POST",
                f"{api}/repos/{ORG}/{repo['id']}/branches",
                {"new_branch_name": branch},
                auth,
            )
            ok(status, 409)

    status, _ = call(
        "POST",
        f"{api}/orgs/{ORG}/repos",
        {"name": WORK_ITEM_REPO, "auto_init": True, "private": True},
        auth,
    )
    ok(status, 409)
    status, labels = call("GET", f"{api}/repos/{ORG}/{WORK_ITEM_REPO}/labels", headers=auth)
    ok(status)
    label_ids = {label["name"]: label["id"] for label in labels}
    for name, color in STATUS_COLORS.items():
        if name not in label_ids:
            status, label = call(
                "POST",
                f"{api}/repos/{ORG}/{WORK_ITEM_REPO}/labels",
                {"name": name, "color": color},
                auth,
            )
            ok(status)
            label_ids[name] = label["id"]

    status, existing = call(
        "GET",
        f"{api}/repos/{ORG}/{WORK_ITEM_REPO}/issues?state=all&type=issues&limit=50",
        headers=auth,
    )
    ok(status)
    seeded = {str(issue["title"]).split(":", 1)[0] for issue in existing}
    for item in data["work_items"].values():
        if item["id"] in seeded:
            continue
        status, _ = call(
            "POST",
            f"{api}/repos/{ORG}/{WORK_ITEM_REPO}/issues",
            {
                "title": f"{item['id']}: {item['title']}",
                "body": item["description"],
                "labels": [label_ids[item["status"]]],
                "closed": item["status"] == "Done",
            },
            auth,
        )
        ok(status)


def _meili_task(
    auth: dict[str, str], task: dict[str, Any], what: str, allow: tuple[str, ...] = ()
) -> None:
    """Wait for one Meilisearch task; Meilisearch applies writes asynchronously.

    A task that fails with an error code in ``allow`` counts as done (for example
    ``index_already_exists`` on a rerun). Any other failure stops the seed, naming the code.
    """
    for _ in range(60):
        _, state = call("GET", f"{MEILI}/tasks/{task['taskUid']}", headers=auth)
        if state and state.get("status") == "succeeded":
            return
        if state and state.get("status") == "failed":
            code = (state.get("error") or {}).get("code")
            if code in allow:
                return
            sys.exit(f"seed failed: Meilisearch rejected the {what} ({code})")
        time.sleep(1)
    sys.exit(f"seed failed: Meilisearch did not finish the {what} in 60s")


def _create_index(auth: dict[str, str], uid: str) -> None:
    status, task = call("POST", f"{MEILI}/indexes", {"uid": uid, "primaryKey": "id"}, auth)
    ok(status, 202)
    _meili_task(auth, task, f"index {uid}", allow=("index_already_exists",))


def _delete_index(auth: dict[str, str], uid: str) -> None:
    status, task = call("DELETE", f"{MEILI}/indexes/{uid}", headers=auth)
    ok(status, 202, 404)  # 404: nothing to delete
    if status == 202:
        _meili_task(auth, task, f"removal of index {uid}", allow=("index_not_found",))


def seed_meili(preseed: dict[str, Any]) -> None:
    """Load the preseed into a staging index, then swap it in.

    The live index is never emptied: if the settings or documents are rejected, the seed exits
    with the old index still serving. A swap needs both indexes to exist, so the first run creates
    an empty live index before swapping.
    """
    auth = {"Authorization": f"Bearer {MEILI_KEY}"}
    staging = f"{INDEX}_next"
    _delete_index(auth, staging)  # leftover from a run that failed before its swap
    _create_index(auth, staging)
    # Settings first, so documents are indexed with the final ranking and synonyms.
    status, task = call("PATCH", f"{MEILI}/indexes/{staging}/settings", preseed["settings"], auth)
    ok(status, 202)
    _meili_task(auth, task, "index settings")
    status, task = call("POST", f"{MEILI}/indexes/{staging}/documents", preseed["documents"], auth)
    ok(status, 202)
    _meili_task(auth, task, "documentation documents")
    _create_index(auth, INDEX)
    status, task = call("POST", f"{MEILI}/swap-indexes", [{"indexes": [INDEX, staging]}], auth)
    ok(status, 202)
    _meili_task(auth, task, "index swap")
    # After the swap, staging holds the previous live documents.
    _delete_index(auth, staging)


def main() -> None:
    data = json.loads(DATA.read_text(encoding="utf-8"))
    preseed = json.loads(DOCS.read_text(encoding="utf-8"))
    seed_gitea(data)
    gitea_token()
    seed_meili(preseed)
    print(
        f"seeded {len(data['repositories'])} repositories, {len(data['work_items'])} work items, "
        f"{len(preseed['documents'])} documents"
    )


if __name__ == "__main__":
    main()
