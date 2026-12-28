#!/usr/bin/env python3
"""Updates a Mac, Windows or Linux install from the public release repository, without git.

The install's release.json names the repository and the commit it was installed from. This
downloads the newest code (GitHub's zip of the main branch), copies it over the install, adds any
new Python packages, notes the new commit and asks radio_web.py to restart (launcher.py starts it
again). Files that belong to this machine (settings, presets edited on the radio, the DMR inbox)
are not in the release, so they are never touched.

    python update_release.py            update now
    python update_release.py --check    print what is new, change nothing
"""

import io
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
RELEASE_FILE = HERE / "release.json"
UA = {"User-Agent": "bunker-radio-updater/1", "Accept": "application/vnd.github+json"}
KEEP = {"release.json", "venv", "bin"}      # this machine's, at the top of the install


def info():
    return json.loads(RELEASE_FILE.read_text())


def _get(url, timeout=30):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


def latest(repo):
    d = json.loads(_get(f"https://api.github.com/repos/{repo}/commits/main"))
    return {"hash": d["sha"], "date": d["commit"]["committer"]["date"][:10],
            "subject": d["commit"]["message"].splitlines()[0]}


def changes(repo, since):
    """The commit subjects after since, newest first, and how many there are."""
    d = json.loads(_get(f"https://api.github.com/repos/{repo}/compare/{since}...main"))
    lines = [f'{c["commit"]["committer"]["date"][:10]}  {c["commit"]["message"].splitlines()[0]}'
             for c in reversed(d.get("commits") or [])]
    return d.get("ahead_by", len(lines)), lines[:30]


def update():
    rel = info()
    repo = rel["repo"]
    new = latest(repo)
    if new["hash"] == rel.get("commit"):
        print("already up to date")
        return 0
    print(f"downloading {repo} ({new['hash'][:7]}: {new['subject']})")
    data = _get(f"https://codeload.github.com/{repo}/zip/{new['hash']}", timeout=120)
    with tempfile.TemporaryDirectory() as tmp:
        zipfile.ZipFile(io.BytesIO(data)).extractall(tmp)
        top = next(Path(tmp).iterdir())         # <repo>-<sha>/
        n = 0
        for src in top.rglob("*"):
            rel_path = src.relative_to(top)
            if rel_path.parts[0] in KEEP or src.is_dir():
                continue
            dst = HERE / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            n += 1
        print(f"{n} files updated")
    req = HERE / "requirements.txt"
    if req.exists():
        print("checking Python packages")
        r = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", str(req)])
        if r.returncode:
            print("pip could not install the packages; the radio may need them")
    rel.update(commit=new["hash"], date=new["date"], subject=new["subject"])
    RELEASE_FILE.write_text(json.dumps(rel, indent=1))
    sys.path.insert(0, str(HERE))
    import platforms
    (platforms.runtime_dir() / "bunker-restart").touch()     # radio_web.py restarts with the new code
    print("updated; the radio restarts in a few seconds")
    return 0


def main():
    if sys.argv[1:] == ["--check"]:
        rel = info()
        new = latest(rel["repo"])
        n, lines = changes(rel["repo"], rel["commit"]) if new["hash"] != rel.get("commit") else (0, [])
        print(json.dumps({"current": rel.get("commit"), "latest": new, "behind": n, "changes": lines}, indent=1))
        return 0
    return update()


if __name__ == "__main__":
    sys.exit(main())
