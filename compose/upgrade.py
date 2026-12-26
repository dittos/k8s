#!/usr/bin/env python3
import argparse
import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parent
APPS_DIR = ROOT / "apps"
VERSIONS_DIR = ROOT / "versions"
STATE_PATH = ROOT / "state.json"
LOCK_PATH = ROOT / "state.json.lock"
LOCK_TIMEOUT = 300
GATEWAY_TEMPLATE = APPS_DIR / "animeta-gateway" / "config" / "nginx.conf.template"
GATEWAY_CONFIG = APPS_DIR / "animeta-gateway" / "config" / "nginx.conf"
GATEWAY_CONTAINER = "animeta-gateway-animeta-gateway-1"
VALID_APPS = ("animeta-backend", "animeta-frontend")


class UpgradeError(Exception):
    pass


def log(message):
    print(message, flush=True)


def run(args, *, cwd=ROOT, check=True, capture=False):
    log("+ " + " ".join(args))
    kwargs = {
        "cwd": str(cwd),
        "text": True,
    }
    if capture:
        kwargs.update({"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT})
    result = subprocess.run(args, **kwargs)
    if check and result.returncode != 0:
        output = ""
        if capture and result.stdout:
            output = "\n" + result.stdout.rstrip()
        raise UpgradeError(f"command failed with exit {result.returncode}: {' '.join(args)}{output}")
    return result


@contextlib.contextmanager
def state_lock(timeout=LOCK_TIMEOUT):
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("w") as lock_file:
        deadline = time.monotonic() + timeout
        waiting = False
        while True:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if not waiting:
                    log("waiting for another rollout to finish...")
                    waiting = True
                if time.monotonic() >= deadline:
                    raise UpgradeError(
                        f"timed out after {timeout}s waiting for another rollout to finish"
                    ) from exc
                time.sleep(0.5)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def default_state():
    return {
        "next_versions": {
            "animeta-backend": 1,
            "animeta-frontend": 1,
        },
        "active": {
            "animeta-backend": {"version": 0, "project": "v0-animeta-backend", "path": None},
            "animeta-frontend": {"version": 0, "project": "v0-animeta-frontend", "path": None},
        },
        "config_version": "",
    }


def load_state():
    if not STATE_PATH.exists():
        return default_state()
    with STATE_PATH.open() as f:
        state = json.load(f)

    base = default_state()
    for key, value in state.items():
        if key not in ("active", "next_versions", "next_version"):
            base[key] = value
    base["active"].update(state.get("active", {}))
    base["next_versions"].update(state.get("next_versions", {}))
    if "next_versions" not in state and "next_version" in state:
        migrated = int(state["next_version"])
        for app in VALID_APPS:
            base["next_versions"][app] = max(migrated, active_version(base, app) + 1)
    base.pop("next_version", None)
    return base


def save_state(state):
    fd, tmp_name = tempfile.mkstemp(prefix=".state.", suffix=".json", dir=str(ROOT))
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp_name, STATE_PATH)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def copy_app_version(app, version):
    source = APPS_DIR / app
    dest = VERSIONS_DIR / f"v{version}-{app}"
    if dest.exists():
        raise UpgradeError(f"version directory already exists: {dest}")
    if not source.exists():
        raise UpgradeError(f"app directory does not exist: {source}")

    VERSIONS_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source,
        dest,
        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".DS_Store"),
    )
    return dest


def active_version(state, app):
    entry = state["active"].get(app) or {}
    return entry.get("version", 0)


def render_gateway_config(state):
    frontend_version = active_version(state, "animeta-frontend")
    backend_version = active_version(state, "animeta-backend")
    config_version = state["config_version"]

    rendered = GATEWAY_TEMPLATE.read_text()
    rendered = rendered.replace("${FRONTEND_VERSION}", f"v{frontend_version}")
    rendered = rendered.replace("${BACKEND_VERSION}", f"v{backend_version}")
    rendered = rendered.replace("${CONFIG_VERSION}", config_version)

    GATEWAY_CONFIG.write_text(rendered)


def reload_nginx():
    run(["docker", "kill", "-s", "HUP", GATEWAY_CONTAINER])


def ensure_reloaded(expected_config_version, timeout=30):
    deadline = time.monotonic() + timeout
    wanted = f"Config-Version: {expected_config_version}".lower()
    last = ""
    while time.monotonic() < deadline:
        result = run(
            ["docker", "exec", GATEWAY_CONTAINER, "curl", "-i", "http://localhost/healthz"],
            check=False,
            capture=True,
        )
        last = result.stdout or ""
        if result.returncode == 0 and wanted in last.lower():
            return
        time.sleep(1)
    raise UpgradeError(
        f"nginx did not expose Config-Version {expected_config_version!r} within {timeout}s\n"
        f"last /healthz output:\n{last.rstrip()}"
    )


def compose_up(app_dir, project):
    run(["docker", "compose", "-p", project, "up", "-d", "--wait"], cwd=app_dir)


def compose_down(path, project):
    if path:
        cwd = ROOT / path
    else:
        cwd = APPS_DIR / project.removeprefix("v0-")
    if not cwd.exists():
        log(f"skip down: compose directory missing for {project}: {cwd}")
        return
    run(["docker", "compose", "-p", project, "down"], cwd=cwd)


def issue_version(state, app):
    version = int(state["next_versions"].get(app, 1))
    state["next_versions"][app] = version + 1
    state["pending"] = {"app": app, "version": version}
    save_state(state)
    return version


def upgrade(app):
    with state_lock():
        state = load_state()
        if state.get("pending"):
            raise UpgradeError(f"state has pending rollout: {state['pending']}")

        version = issue_version(state, app)
        project = f"v{version}-{app}"
        old_entry = dict(state["active"].get(app) or {})
        old_config_version = state.get("config_version", "")
        config_version = f"{int(time.time())}-v{version}-{app}"

        log(f"issued version v{version} for {app}")
        app_dir = copy_app_version(app, version)

        try:
            compose_up(app_dir, project)

            state["active"][app] = {
                "version": version,
                "project": project,
                "path": str(app_dir.relative_to(ROOT)),
            }
            state["config_version"] = config_version
            save_state(state)

            render_gateway_config(state)
            reload_nginx()
            ensure_reloaded(config_version)

            old_project = old_entry.get("project")
            if old_project and old_project != project:
                compose_down(old_entry.get("path"), old_project)

            state.pop("pending", None)
            save_state(state)
            log(f"rollout complete: {app} is now v{version}")
        except Exception:
            state = load_state()
            if old_entry:
                state["active"][app] = old_entry
            state["config_version"] = old_config_version
            state.pop("pending", None)
            save_state(state)
            render_gateway_config(state)
            raise


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Rolling deploy animeta compose services.")
    parser.add_argument("app", choices=VALID_APPS)
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    try:
        upgrade(args.app)
    except UpgradeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
