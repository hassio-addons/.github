#!/usr/bin/env python3
"""Keep our standard files the same in all repositories.

The originals are in this repository; `sync.json` says where each one goes, and
which repositories have their own version of it. Files under `remove` get
deleted everywhere.

Run this after changing something: every repository that is different gets a pull
request. Nothing is ever written to a main branch.

`{{ repository }}` in a file becomes the name of the repository, and `{{ ideas }}`
the category for ideas in its discussions; `ideas` in `sync.json` lists where that
one has another name. The version of our shared workflows that a repository uses is
left as it is, as Renovate takes care of that.

Use `--dry-run` to only show what would change, and name repositories to limit
it to those. It uses your own login of the GitHub CLI, and your SSH key to push.
"""

import argparse
import base64
import hashlib
import json
import re
import subprocess
import tempfile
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


def differences(repository: str, ref: str) -> dict[str, bytes | None]:
    """Return the files to change, with what they should be, or None to remove it."""
    base = f"repos/{ORGANIZATION}/{repository}/git"
    tree = api(f"{base}/trees/{ref}?recursive=1")
    current = {item["path"]: item["sha"] for item in tree["tree"]}

    result = dict.fromkeys(path for path in CONFIG["remove"] if path in current)
    for path, content in FILES.items():
        if repository in CONFIG["files"][path]["own"]:
            continue

        content = content.replace(b"{{ repository }}", repository.encode())
        ideas = CONFIG["ideas"].get(repository, "ideas")
        content = content.replace(b"{{ ideas }}", ideas.encode())

        if PIN.search(content) and path in current:
            blob = api(f"{base}/blobs/{current[path]}")
            if pin := PIN.search(base64.b64decode(blob["content"])):
                content = PIN.sub(pin.group(), content)

        if current.get(path) != blob_id(content):
            result[path] = content

    return result


def description(changed: dict[str, bytes | None]) -> str:
    """Fill in the pull request template."""
    prompt = "> (Describe the changes and rationale behind them)\n"
    template = FILES[".github/PULL_REQUEST_TEMPLATE.md"].decode()
    if prompt not in template:
        raise RuntimeError("The pull request template has changed; update sync.py")
    files = "\n".join(
        f"- `{path}`" + (" (removed)" if content is None else "")
        for path, content in changed.items()
    )
    return template.replace(
        prompt,
        f"{prompt}\nUpdates these files to the shared version from our"
        f" [`.github` repository](https://github.com/{ORGANIZATION}/.github):\n\n"
        f"{files}\n\nPlease make changes to them over there, as they get"
        " overwritten here.\n",
    )


def push(repository: str, changed: dict[str, bytes | None]) -> None:
    """Put the files on a branch, on top of the default branch."""

    def git(*arguments: str) -> None:
        result = subprocess.run(
            ["git", *arguments],
            cwd=folder,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(f"git {arguments[0]}: {result.stderr.strip()}")

    with tempfile.TemporaryDirectory() as folder:
        url = f"git@github.com:{ORGANIZATION}/{repository}.git"
        git("clone", "--quiet", "--depth=1", url, ".")
        for path, content in changed.items():
            file = Path(folder) / path
            if content is None:
                file.unlink()
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
        git("add", "--all", "--", *changed)
        git("commit", "--quiet", "--message", TITLE)
        # The branch is only used by this script, so it can be replaced
        git("push", "--quiet", "--force", "origin", f"HEAD:refs/heads/{BRANCH}")


def open_pull_request(repository: str, changed: dict[str, bytes | None]) -> str:
    """Open a pull request with the files, or update the one there is."""
    base = f"repos/{ORGANIZATION}/{repository}"
    pulls = api(f"{base}/pulls?state=open&head={ORGANIZATION}:{BRANCH}")

    if pulls and not differences(repository, BRANCH):
        return f"already open: {pulls[0]['html_url']}"

    push(repository, changed)
    body = description(changed)

    if pulls:
        pull = api(f"{base}/pulls/{pulls[0]['number']}", {"body": body}, "PATCH")
        return f"updated: {pull['html_url']}"

    pull = api(
        f"{base}/pulls",
        {
            "title": TITLE,
            "head": BRANCH,
            "base": api(base)["default_branch"],
            "body": body,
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
