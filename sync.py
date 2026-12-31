#!/usr/bin/env python3
"""Keep our standard files the same in all repositories.

The originals are in this repository; `sync.json` says where each one goes, and
which repositories have their own version of it. Run this after changing one of
them: every repository with a different version gets a pull request. Nothing is
ever written to a main branch.

The version of our shared workflows that a repository uses is left as it is, as
Renovate takes care of that.

Use `--dry-run` to only show what would change, and name repositories to limit
it to those. It uses your own login of the GitHub CLI.
"""

import argparse
import base64
import hashlib
import json
import re
import subprocess
from pathlib import Path

ORGANIZATION = "hassio-addons"
BRANCH = "sync-standard-files"
TITLE = "📚 Update our standard files"
LABEL = "documentation"

ROOT = Path(__file__).parent
CONFIG = json.loads((ROOT / "sync.json").read_text(encoding="utf-8"))
FILES = {
    path: (ROOT / file["source"]).read_bytes() for path, file in CONFIG["files"].items()
}

# For example: app-ci.yaml@<commit> # v6.0.0
PIN = re.compile(rb"(?<=\.yaml)@[0-9a-f]{40} # v\S+")


def api(path: str, data: dict | None = None, method: str | None = None) -> dict | list:
    """Call the GitHub API."""
    command = ["gh", "api", path]
    if method:
        command += ["--method", method]
    if data is not None:
        command += ["--input", "-"]
    result = subprocess.run(
        command,
        input=json.dumps(data) if data is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(f"{path}: {result.stderr.strip() or result.stdout.strip()}")
    return json.loads(result.stdout)


def blob_id(content: bytes) -> str:
    """Return the ID Git gives a file with this content."""
    return hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()


def repositories() -> list[str]:
    """Return the names of all repositories to keep in sync."""
    names, page = [], 1
    while batch := api(
        f"orgs/{ORGANIZATION}/repos?type=public&per_page=100&page={page}"
    ):
        names += [repo["name"] for repo in batch if not repo["archived"]]
        page += 1
    return sorted(set(names) - set(CONFIG["skip"]))


def differences(repository: str, ref: str) -> dict[str, bytes]:
    """Return the files that are different or missing, with what they should be."""
    base = f"repos/{ORGANIZATION}/{repository}/git"
    tree = api(f"{base}/trees/{ref}?recursive=1")
    current = {item["path"]: item["sha"] for item in tree["tree"]}

    result = {}
    for path, content in FILES.items():
        if repository in CONFIG["files"][path]["own"]:
            continue

        if PIN.search(content) and path in current:
            blob = api(f"{base}/blobs/{current[path]}")
            if pin := PIN.search(base64.b64decode(blob["content"])):
                content = PIN.sub(pin.group(), content)

        if current.get(path) != blob_id(content):
            result[path] = content

    return result


def description(changed: dict[str, bytes]) -> str:
    """Fill in the pull request template."""
    prompt = "> (Describe the changes and rationale behind them)\n"
    template = FILES[".github/PULL_REQUEST_TEMPLATE.md"].decode()
    if prompt not in template:
        raise RuntimeError("The pull request template has changed; update sync.py")
    files = "\n".join(f"- `{path}`" for path in changed)
    return template.replace(
        prompt,
        f"{prompt}\nUpdates these files to the shared version from our"
        f" [`.github` repository](https://github.com/{ORGANIZATION}/.github):\n\n"
        f"{files}\n\nPlease make changes to them over there, as they get"
        " overwritten here.\n",
    )


def open_pull_request(repository: str, changed: dict[str, bytes]) -> str:
    """Put the files on a branch, and open or update its pull request."""
    base = f"repos/{ORGANIZATION}/{repository}"
    default = api(base)["default_branch"]
    head = api(f"{base}/git/ref/heads/{default}")["object"]["sha"]
    pulls = api(f"{base}/pulls?state=open&head={ORGANIZATION}:{BRANCH}")

    if pulls and not differences(repository, BRANCH):
        return f"already open: {pulls[0]['html_url']}"

    tree = [
        {
            "path": path,
            "mode": "100644",
            "type": "blob",
            "sha": api(
                f"{base}/git/blobs",
                {
                    "content": base64.b64encode(content).decode(),
                    "encoding": "base64",
                },
            )["sha"],
        }
        for path, content in changed.items()
    ]
    parent = api(f"{base}/git/commits/{head}")
    commit = api(
        f"{base}/git/commits",
        {
            "message": TITLE,
            "parents": [head],
            "tree": api(
                f"{base}/git/trees",
                {"base_tree": parent["tree"]["sha"], "tree": tree},
            )["sha"],
        },
    )["sha"]

    # The branch is only used by this script, so it can be replaced
    if any(
        ref["ref"] == f"refs/heads/{BRANCH}"
        for ref in api(f"{base}/git/matching-refs/heads/{BRANCH}")
    ):
        api(f"{base}/git/refs/heads/{BRANCH}", {"sha": commit, "force": True}, "PATCH")
    else:
        api(f"{base}/git/refs", {"ref": f"refs/heads/{BRANCH}", "sha": commit})

    if pulls:
        pull = api(
            f"{base}/pulls/{pulls[0]['number']}",
            {"body": description(changed)},
            "PATCH",
        )
        return f"updated: {pull['html_url']}"

    pull = api(
        f"{base}/pulls",
        {
            "title": TITLE,
            "head": BRANCH,
            "base": default,
            "body": description(changed),
        },
    )
    api(f"{base}/issues/{pull['number']}/labels", {"labels": [LABEL]})
    return f"opened: {pull['html_url']}"


def main() -> int:
    """Sync all repositories."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repositories", nargs="*", help="only sync these")
    parser.add_argument("--dry-run", action="store_true", help="change nothing")
    arguments = parser.parse_args()

    failed = 0
    for repository in arguments.repositories or repositories():
        try:
            if not (changed := differences(repository, "HEAD")):
                print(f"{repository}: up to date", flush=True)
            elif arguments.dry_run:
                print(f"{repository}: {', '.join(changed)}", flush=True)
            else:
                result = open_pull_request(repository, changed)
                print(f"{repository}: {result}", flush=True)
        except RuntimeError as error:
            print(f"::error::{repository}: {error}", flush=True)
            failed += 1

    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
