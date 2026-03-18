#!/usr/bin/env python3
"""
git_autosync.py — Автоматический push на GitHub при изменении файлов.
Запуск: python3 scripts/git_autosync.py
"""
import subprocess, time, os, sys, hashlib, pathlib, logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [autosync] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("autosync")

REPO = pathlib.Path(__file__).resolve().parent.parent
WATCH_EXTENSIONS = {".py", ".js", ".css", ".html", ".txt", ".md", ".json"}
IGNORE_NAMES = {
    "state.json", "state.json.auto.tmp",
    "catalog_cursor.json", "catalog_cursor.json.corrupt",
    "catalog_pool.json", "nohup.out",
}
IGNORE_DIRS = {".git", ".venv", "venv", "__pycache__", ".vscode"}
PUSH_DELAY = 8  # секунд тишины перед push
REMOTE_BRANCH = "main"


def get_snapshot() -> str:
    """Хэш дерева отслеживаемых файлов."""
    h = hashlib.md5()
    for f in sorted(REPO.rglob("*")):
        if f.is_file() and f.name not in IGNORE_NAMES:
            if not any(d in f.parts for d in IGNORE_DIRS):
                if f.suffix in WATCH_EXTENSIONS:
                    try:
                        h.update(f.name.encode())
                        h.update(f.read_bytes())
                    except Exception:
                        pass
    return h.hexdigest()


def git(*args) -> tuple[int, str]:
    r = subprocess.run(
        ["git", "-C", str(REPO)] + list(args),
        capture_output=True, text=True
    )
    return r.returncode, (r.stdout + r.stderr).strip()


def sync():
    """Добавляет изменения и делает push."""
    code, out = git("status", "--porcelain")
    if not out:
        return  # ничего не изменилось

    git("add", "app.py", "templates/", "static/",
        "requirements.txt", "README.md",
        ".gitignore", ".github/", "scripts/",
        "legacy_flask.py")

    code, out = git("status", "--porcelain")
    if not out:
        return  # только ignorned файлы

    ts = time.strftime("%Y-%m-%d %H:%M")
    code, msg = git("commit", "-m", f"auto: changes at {ts}")
    if code == 0:
        log.info("Committed: %s", msg.split("\n")[0])
    elif "nothing to commit" in msg:
        return
    else:
        log.warning("Commit warn: %s", msg)

    code, msg = git("push", "origin", f"HEAD:{REMOTE_BRANCH}")
    if code == 0:
        log.info("✓ Pushed to %s", REMOTE_BRANCH)
    else:
        log.error("Push failed: %s", msg)


def main():
    log.info("Watching %s → github.com/Gizmoprizmo/--22- (branch: %s)", REPO, REMOTE_BRANCH)
    last_snap = get_snapshot()
    last_change = 0.0

    while True:
        time.sleep(2)
        snap = get_snapshot()
        if snap != last_snap:
            last_snap = snap
            last_change = time.time()
            log.info("Changes detected, waiting %ss...", PUSH_DELAY)

        if last_change and (time.time() - last_change) >= PUSH_DELAY:
            last_change = 0.0
            try:
                sync()
            except Exception as e:
                log.error("Sync error: %s", e)


if __name__ == "__main__":
    main()
