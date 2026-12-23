"""Compare the exported build context with tracked service files, including runtime assets."""

from pathlib import Path
import subprocess
import sys


def expected_inputs():
    # Keep this independent of .dockerignore: a new module must not disappear silently.
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "--", "Agent", "backend", "shared"]
    ).decode("utf-8")
    excluded = (
        "Agent/docs/", "Agent/tests/", "Agent/data/",
        "backend/tests/", "backend/media/",
    )
    for path in tracked.split("\0"):
        if not path or path.startswith(excluded):
            continue
        if path.count("/") == 1 and path.endswith((".md", ".example")):
            continue
        yield path


def main(destination, web=False):
    if web:
        tracked = subprocess.check_output(["git", "ls-files", "-z", "--",
            "frontend/index.html", "frontend/pages", "frontend/css", "frontend/js",
            "frontend/lib", "docker/nginx/html/50x.html",
            "docker/nginx/default.conf", "docker/nginx/locations.conf"]).decode("utf-8")
        expected = {p for p in tracked.split("\0") if p}
        expected.update(p.as_posix() for p in Path("backend/admin_static").rglob("*") if p.is_file())
        if "backend/admin_static/index.html" not in expected:
            raise SystemExit("Build the admin frontend before checking web inputs.")
    else:
        expected = set(expected_inputs())
    actual = {
        item.relative_to(destination).as_posix()
        for item in destination.rglob("*") if item.is_file()
    }
    missing = expected - actual
    unexpected = actual - expected
    if missing or unexpected:
        for label, paths in (("Missing", missing), ("Unexpected", unexpected)):
            for name in sorted(paths):
                print(f"{label}: {name!r}")
        return 1
    print(f"Verified {len(expected)} runtime files.")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), web="--web" in sys.argv[2:]))
