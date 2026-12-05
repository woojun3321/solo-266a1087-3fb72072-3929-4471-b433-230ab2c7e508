#!/usr/bin/env python3
"""End-to-end verification + live demo driver for the volume-cache work.

Runs the same two-process topology as ``docker compose`` (api on one port,
ui on another) against a fresh DATA_DIR and drives the whole scenario from
the original page's API:

  1. repeated /api/state refreshes reuse the directory cache (no rescan);
  2. an operator moves a task volume away and back -> verdict + confirmed
     time update through the running page/API;
  3. the volume directory is replaced by another copy with the SAME path and
     mtime -> the watcher re-confirms from the current directory (inode);
  4. injected directory read failure (works as root in Docker too) ->
     unverifiable volumes are ``unknown``; handover and task creation keep
     working; clearing the fault re-confirms;
  5. partial read failure -> only unobserved volumes are unknown;
  6. a real chmod-0300 read failure (non-root local run) and recovery;
  7. create/delete bursts interleaved with concurrent state reads;
  8. the UI page renders the watch panel and status badges.

Local mode (default): spawns ``python -m app.api`` / ``python -m app.ui``
itself and performs filesystem operations on the host DATA_DIR.

Compose mode (``--compose``): talks to an already running
``docker compose`` stack (http://127.0.0.1:5001 / :5000) and performs
filesystem operations inside the api container via ``docker compose exec``.

Only the Python standard library is required.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

PRESENT, ABSENT, UNKNOWN, PENDING = "present", "absent", "unknown", "pending"


class Checker:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.failures = []

    def check(self, name, condition, detail=""):
        if condition:
            self.passed += 1
            print(f"  PASS  {name}")
        else:
            self.failed += 1
            self.failures.append((name, detail))
            print(f"  FAIL  {name}  {detail}")

    def section(self, title):
        print(f"\n=== {title} ===")


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_request(method, url, body=None, form=None, timeout=10):
    headers = {}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw) if raw else None
            except ValueError:
                payload = None
            return resp.status, payload, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw), raw
        except ValueError:
            return exc.code, None, raw


def wait_for(pred, timeout=12.0, interval=0.15, label="condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = pred()
            if last:
                return last
        except Exception as exc:  # transient (server starting, etc.)
            last = exc
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {label}; last={last!r}")


# ---------------------------------------------------------------- filesystem
class LocalFS:
    name = "local"

    def __init__(self, data_dir):
        self.data_dir = Path(data_dir)
        self.volume_dir = self.data_dir / "volumes"
        self.away_dir = self.data_dir / "demo-away"
        self.away_dir.mkdir(parents=True, exist_ok=True)
        self._dir_backup = None

    def volume_path(self, task_id):
        return self.volume_dir / f"{task_id}.volume"

    def move_out(self, task_id):
        src = self.volume_path(task_id)
        dst = self.away_dir / src.name
        os.rename(src, dst)
        return str(dst)

    def move_back(self, task_id):
        src = self.away_dir / f"{task_id}.volume"
        os.rename(src, self.volume_path(task_id))

    def replace_directory_missing(self, keep_id, drop_id):
        """Swap in another copy of volumes/ that lacks drop_id's volume and
        preserves the old directory mtime.  The replacement stays in place
        until :meth:`restore_directory`.  Returns mtime/inode evidence."""
        old_st = os.stat(self.volume_dir)
        old_mtime_ns, old_ino = old_st.st_mtime_ns, old_st.st_ino
        replacement = self.data_dir / "volumes-new"
        backup = self.data_dir / "volumes-backup"
        if replacement.exists():
            shutil.rmtree(replacement)
        if backup.exists():
            shutil.rmtree(backup)
        shutil.copytree(self.volume_dir, replacement)
        drop_file = replacement / f"{drop_id}.volume"
        if drop_file.exists():
            drop_file.unlink()
        os.utime(replacement, ns=(old_st.st_atime_ns, old_mtime_ns))
        new_mtime_ns = os.stat(replacement).st_mtime_ns
        os.rename(self.volume_dir, backup)          # original kept aside
        os.rename(replacement, self.volume_dir)    # replacement at the path
        new_ino = os.stat(self.volume_dir).st_ino
        self._dir_backup = backup
        return old_mtime_ns, new_mtime_ns, old_ino, new_ino

    def restore_directory(self):
        if self._dir_backup is not None and self._dir_backup.exists():
            shutil.rmtree(self.volume_dir, ignore_errors=True)  # replacement copy
            os.rename(self._dir_backup, self.volume_dir)        # original back
            self._dir_backup = None

    def chmod_volumes(self, mode):
        os.chmod(self.volume_dir, mode)


class ComposeFS:
    """Filesystem operations inside the api container via docker compose exec."""

    name = "compose"
    container_data = "/data"
    container_volumes = "/data/volumes"
    container_away = "/data/demo-away"

    def __init__(self, compose_file=None):
        self.compose_file = compose_file or str(REPO / "docker-compose.yml")

    def _exec(self, script):
        proc = subprocess.run(
            ["docker", "compose", "-f", self.compose_file, "exec", "-T", "api",
             "sh", "-c", script],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"compose exec failed: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def move_out(self, task_id):
        self._exec(
            f"mkdir -p {self.container_away} && "
            f"mv {self.container_volumes}/{task_id}.volume {self.container_away}/"
        )

    def move_back(self, task_id):
        self._exec(
            f"mv {self.container_away}/{task_id}.volume {self.container_volumes}/"
        )

    def replace_directory_missing(self, keep_id, drop_id):
        out = self._exec(
            f"set -e; cd {self.container_data}; "
            f"old_m=$(stat -c %Y {self.container_volumes}); "
            f"old_ino=$(stat -c %i {self.container_volumes}); "
            f"rm -rf volumes-new volumes-backup; "
            f"cp -a volumes volumes-new; "
            f"rm -f volumes-new/{drop_id}.volume; "
            f"touch -d \"@$old_m\" volumes-new; "
            f"new_m=$(stat -c %Y volumes-new); new_ino=$(stat -c %i volumes-new); "
            f"mv volumes volumes-backup; mv volumes-new volumes; "
            f"echo \"$old_m $new_m $old_ino $new_ino\""
        )
        old_m, new_m, old_ino, new_ino = out.split()[-4:]
        return int(old_m) * 1_000_000_000, int(new_m) * 1_000_000_000, int(old_ino), int(new_ino)

    def restore_directory(self):
        self._exec(
            f"cd {self.container_data} && rm -rf volumes && "
            f"mv volumes-backup volumes"
        )

    def chmod_volumes(self, mode):  # root in the container bypasses permissions
        return None


# --------------------------------------------------------------------- driver
class Driver:
    def __init__(self, args):
        self.args = args
        self.checks = Checker()
        self.api_base = args.api_base.rstrip("/") if args.api_base else None
        self.ui_base = args.ui_base.rstrip("/") if args.ui_base else None
        self.procs = []
        self.data_dir = None
        if args.compose:
            self.fs = ComposeFS(args.compose_file)
            self.api_base = self.api_base or "http://127.0.0.1:5001"
            self.ui_base = self.ui_base or "http://127.0.0.1:5000"
        else:
            self.data_dir = args.data_dir or tempfile.mkdtemp(
                prefix="volume-cache-verify-", dir="/tmp"
            )
            os.makedirs(self.data_dir, exist_ok=True)
            self.fs = LocalFS(self.data_dir)

    def api(self, method, path, body=None):
        status, payload, _ = http_request(method, f"{self.api_base}{path}", body=body)
        return status, payload

    def state(self):
        _, snap = self.api("GET", "/api/state")
        return snap

    def task_by_name(self, snap, name):
        return next(t for t in snap["tasks"] if t["name"] == name)

    def wait_task_status(self, task_id, status, timeout=12.0):
        def pred():
            snap = self.state()
            row = next((t for t in snap["tasks"] if t["id"] == task_id), None)
            if row is not None and row["volume"]["status"] == status:
                return row
            return None
        return wait_for(pred, timeout=timeout, label=f"task {task_id[:8]} -> {status}")

    def wait_check_readable(self, readable, timeout=8.0):
        return wait_for(
            lambda: (lambda s: s if s["volume_check"]["readable"] is readable else None)(self.state()),
            timeout=timeout, label=f"directory readable={readable}",
        )

    # ------------------------------------------------------------- lifecycle
    def start_stack(self):
        if self.api_base:
            print(f"Using external stack: api={self.api_base} ui={self.ui_base} "
                  f"fs={self.fs.name}")
            wait_for(lambda: http_request("GET", f"{self.api_base}/healthz")[0] == 200,
                     timeout=20, label="api healthz")
            if self.ui_base:
                wait_for(lambda: http_request("GET", f"{self.ui_base}/")[0] == 200,
                         timeout=20, label="ui /")
            return
        api_port = self.args.api_port or free_port()
        ui_port = self.args.ui_port or free_port()
        log_dir = Path(self.data_dir)
        api_log = open(log_dir / "api.log", "wb")
        ui_log = open(log_dir / "ui.log", "wb")
        env = dict(os.environ)
        env.update({
            "DATA_DIR": self.data_dir,
            "SEED_DEMO": "1",
            "VOLUME_CHECK_INTERVAL": "0.2",
            "VOLUME_WATCHER": "1",
            "PORT": str(api_port),
            "PYTHONUNBUFFERED": "1",
        })
        self.api_base = f"http://127.0.0.1:{api_port}"
        self.ui_base = f"http://127.0.0.1:{ui_port}"
        api_proc = subprocess.Popen(
            [sys.executable, "-m", "app.api"], cwd=str(REPO), env=env,
            stdout=api_log, stderr=subprocess.STDOUT,
        )
        ui_env = dict(env)
        ui_env.update({"API_BASE": self.api_base, "PORT": str(ui_port),
                       "SECRET_KEY": "verify-secret"})
        ui_proc = subprocess.Popen(
            [sys.executable, "-m", "app.ui"], cwd=str(REPO), env=ui_env,
            stdout=ui_log, stderr=subprocess.STDOUT,
        )
        self.procs = [(api_proc, api_log), (ui_proc, ui_log)]
        print(f"Started local stack: api={self.api_base} ui={self.ui_base}")
        print(f"  DATA_DIR={self.data_dir}  logs={self.data_dir}/api.log,ui.log")
        wait_for(lambda: http_request("GET", f"{self.api_base}/healthz")[0] == 200,
                 timeout=25, label="api healthz")
        wait_for(lambda: http_request("GET", f"{self.ui_base}/")[0] == 200,
                 timeout=25, label="ui index")

    def stop_stack(self):
        for proc, log in self.procs:
            proc.terminate()
        for proc, log in self.procs:
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            try:
                log.close()
            except Exception:
                pass

    # ------------------------------------------------------------- scenarios
    def run(self):
        c = self.checks
        try:
            self.start_stack()
            self.phase_cache_and_page()
            self.phase_move_away_back()
            self.phase_replace_directory()
            self.phase_fault_injection()
            self.phase_partial_fault()
            if self.fs.name == "local" and os.geteuid() != 0:
                self.phase_real_permission_failure()
            else:
                print("\n=== SKIP real chmod failure (compose/root; use injected fault) ===")
            self.phase_interleave()
            self.phase_ui_forms()
        except Exception as exc:
            c.check("scenario ran without unexpected exception", False, repr(exc))
            import traceback
            traceback.print_exc()
        finally:
            self.stop_stack()
        print("\n" + "=" * 60)
        print(f"RESULT: {c.passed} checks passed, {c.failed} failed")
        if c.failures:
            for name, detail in c.failures:
                print(f"  - {name}: {detail}")
        print("=" * 60)
        return 1 if c.failed else 0

    def phase_cache_and_page(self):
        c = self.checks
        c.section("1. cache warm-up + repeated refreshes")
        snap = wait_for(
            lambda: (lambda s: s if all(t["volume"]["status"] == PRESENT for t in s["tasks"]) else None)(self.state()),
            timeout=15, label="seeded volumes confirmed",
        )
        vc = snap["volume_check"]
        c.check("seeded tasks visible (SEED_DEMO=2)", len(snap["tasks"]) == 2,
                f"tasks={len(snap['tasks'])}")
        c.check("all volumes confirmed present",
                all(t["volume"]["status"] == PRESENT for t in snap["tasks"]))
        c.check("each volume has a last-confirmed time",
                all(bool(t["volume"].get("confirmed_at")) for t in snap["tasks"]))
        c.check("watcher reports zero per-volume probes",
                vc["metrics"]["per_volume_probes"] == 0, str(vc["metrics"]))
        print(f"  info: inotify_active={vc['metrics']['inotify_active']} "
              f"round={vc['round']} scans={vc['metrics']['dir_scans']}")

        scans_before = vc["metrics"]["dir_scans"]
        confirmed = {t["id"]: t["volume"]["confirmed_at"] for t in snap["tasks"]}
        for _ in range(10):
            s = self.state()
        time.sleep(0.6)  # let background safety ticks run (stat-only cache hits)
        snap2 = self.state()
        c.check("10 refreshes + safety ticks caused no extra directory scan",
                snap2["volume_check"]["metrics"]["dir_scans"] == scans_before,
                f"before={scans_before} after={snap2['volume_check']['metrics']['dir_scans']}")
        c.check("cached confirmation times unchanged while directory stable",
                all(t["volume"]["confirmed_at"] == confirmed[t["id"]] for t in snap2["tasks"]))

        status, _, html = http_request("GET", f"{self.ui_base}/")
        c.check("UI page returns 200", status == 200)
        c.check("page contains volume watch panel", "临时卷目录监视" in html)
        c.check("page renders present badges", "vol-badge present" in html)
        c.check("page shows confirmation-time column", "确认" in html)
        c.check("page exposes cache counters", "逐卷探测" in html)

    def phase_move_away_back(self):
        c = self.checks
        c.section("2. operator moves a task volume away then back")
        snap = self.state()
        task = snap["tasks"][0]
        tid = task["id"]
        self.fs.move_out(tid)
        row = self.wait_task_status(tid, ABSENT, timeout=12)
        c.check("move-out -> volume verdict absent", row["volume"]["status"] == ABSENT)
        c.check("absent verdict carries confirmation time", bool(row["volume"].get("confirmed_at")))
        print(f"  info: absent confirmed_at={row['volume']['confirmed_at']}")
        _, _, html = http_request("GET", f"{self.ui_base}/")
        c.check("original page shows 已移除 badge after move-out", "vol-badge absent" in html and "已移除" in html)

        self.fs.move_back(tid)
        row = self.wait_task_status(tid, PRESENT, timeout=12)
        c.check("move-back -> volume verdict present", row["volume"]["status"] == PRESENT)
        _, _, html = http_request("GET", f"{self.ui_base}/")
        c.check("original page shows 存在 badge after move-back", "vol-badge present" in html)
        metrics = self.state()["volume_check"]["metrics"]
        c.check("inotify delivered directory change events", metrics["inotify_events"] >= 2,
                str(metrics))

    def phase_replace_directory(self):
        c = self.checks
        c.section("3. replace volume directory with another copy (same path + mtime)")
        _, t1 = self.api("POST", "/api/tasks", {"name": "replace-keep"})
        _, t2 = self.api("POST", "/api/tasks", {"name": "replace-drop"})
        self.wait_task_status(t1["id"], PRESENT)
        self.wait_task_status(t2["id"], PRESENT)
        old_ino = self.state()["volume_check"]["signature"][1]

        old_m, new_m, old_ino, new_ino = self.fs.replace_directory_missing(t1["id"], t2["id"])
        try:
            c.check("replacement copy preserves the old mtime (ns)", old_m == new_m,
                    f"old={old_m} new={new_m}")
            c.check("replacement directory has a different inode", old_ino != new_ino,
                    f"old_ino={old_ino} new_ino={new_ino}")

            row_drop = self.wait_task_status(t2["id"], ABSENT, timeout=12)
            row_keep = self.wait_task_status(t1["id"], PRESENT, timeout=12)
            c.check("re-confirm from current directory: copied volume present",
                    row_keep["volume"]["status"] == PRESENT)
            c.check("re-confirm from current directory: missing volume absent",
                    row_drop["volume"]["status"] == ABSENT)
            sig_ino = self.state()["volume_check"]["signature"][1]
            c.check("watcher identity now tracks the replacement inode", sig_ino != old_ino,
                    f"old={old_ino} now={sig_ino}")
            _, _, html = http_request("GET", f"{self.ui_base}/")
            c.check("page reflects replacement contents (已移除)", "vol-badge absent" in html)
        finally:
            # Put the original directory (all volumes) back.
            self.fs.restore_directory()
        self.wait_task_status(t2["id"], PRESENT, timeout=12)
        self.wait_task_status(t1["id"], PRESENT, timeout=12)

    def phase_fault_injection(self):
        c = self.checks
        c.section("4. injected whole-directory read failure + recovery")
        status, vc = self.api("POST", "/api/volumes/directory-fault", {"mode": "error"})
        c.check("fault endpoint accepts mode=error", status == 200 and vc["fault_mode"] == "error")
        self.wait_check_readable(False)
        snap = self.state()
        c.check("directory reported unreadable", snap["volume_check"]["readable"] is False)
        c.check("error reason exposed", bool(snap["volume_check"].get("last_error")))
        c.check("every task labeled unknown while directory unreadable",
                all(t["volume"]["status"] == UNKNOWN for t in snap["tasks"]),
                str([(t["name"], t["volume"]["status"]) for t in snap["tasks"]]))
        _, _, html = http_request("GET", f"{self.ui_base}/")
        c.check("page renders 未知 badges", "vol-badge unknown" in html)

        # Handover must not wait for the check round.
        t0 = time.monotonic()
        status, handover = self.api("POST", "/api/handover/start")
        elapsed = time.monotonic() - t0
        c.check("handover starts during directory outage (200)", status == 200, f"status={status}")
        c.check("handover does not wait for checks (<2s)", elapsed < 2.0, f"{elapsed:.2f}s")

        # Create also works; the successful write is an authoritative present.
        status, created = self.api("POST", "/api/tasks", {"name": "created-in-outage"})
        c.check("task creation succeeds during outage", status == 201, f"status={status}")
        row = self.wait_task_status(created["id"], PRESENT, timeout=5)
        c.check("newly created volume shows present immediately", row["volume"]["status"] == PRESENT)

        status, vc = self.api("POST", "/api/volumes/directory-fault", {"mode": "none"})
        c.check("fault cleared", status == 200 and vc["fault_mode"] == "none")
        self.wait_check_readable(True)
        snap = wait_for(
            lambda: (lambda s: s if all(t["volume"]["status"] == PRESENT for t in s["tasks"]) else None)(self.state()),
            timeout=12, label="all volumes re-confirmed after recovery",
        )
        c.check("after recovery all volumes re-confirmed present",
                all(t["volume"]["status"] == PRESENT for t in snap["tasks"]))

    def phase_partial_fault(self):
        c = self.checks
        c.section("5. partial directory read (读不全)")
        self.api("POST", "/api/volumes/directory-fault", {"mode": "partial"})
        self.wait_check_readable(False)
        snap = self.state()
        statuses = {t["volume"]["status"] for t in snap["tasks"]}
        unknown = [t for t in snap["tasks"] if t["volume"]["status"] == UNKNOWN]
        c.check("partial read yields unknown labels", UNKNOWN in statuses)
        c.check("task list remains complete", len(snap["tasks"]) >= 5)
        c.check("some volumes still confirmed from enumerated entries",
                any(t["volume"]["status"] == PRESENT for t in snap["tasks"]))
        print(f"  info: {len(unknown)} unknown of {len(snap['tasks'])} tasks")
        self.api("POST", "/api/volumes/directory-fault", {"mode": "none"})
        wait_for(
            lambda: (lambda s: s if s["volume_check"]["readable"] and all(
                t["volume"]["status"] == PRESENT for t in s["tasks"]) else None)(self.state()),
            timeout=12, label="recovery from partial fault",
        )
        c.check("recovery from partial fault re-confirms all", True)

    def phase_real_permission_failure(self):
        c = self.checks
        c.section("6. real permission read failure (chmod 0300) + recovery")
        try:
            self.fs.chmod_volumes(0o300)  # owner w+x but no r -> scandir EACCES
            self.wait_check_readable(False, timeout=8)
            snap = self.state()
            c.check("chmod 0300 -> watcher reports unreadable",
                    snap["volume_check"]["readable"] is False)
            c.check("existing volumes labeled unknown on real EACCES",
                    all(t["volume"]["status"] in (UNKNOWN, PRESENT) for t in snap["tasks"])
                    and any(t["volume"]["status"] == UNKNOWN for t in snap["tasks"]))
        finally:
            self.fs.chmod_volumes(0o755)
        self.wait_check_readable(True, timeout=8)
        wait_for(
            lambda: (lambda s: s if all(t["volume"]["status"] == PRESENT for t in s["tasks"]) else None)(self.state()),
            timeout=12, label="permission recovery",
        )
        c.check("chmod 0755 restores readable directory and confirmations", True)

    def phase_interleave(self):
        c = self.checks
        c.section("7. create/delete bursts interleaved with state reads")
        errors = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    status, _payload, _raw = http_request(
                        "GET", f"{self.api_base}/api/state", timeout=5)
                    if status != 200:
                        errors.append(f"state HTTP {status}")
                except Exception as exc:
                    errors.append(repr(exc))

        threads = [threading.Thread(target=reader, daemon=True) for _ in range(3)]
        for th in threads:
            th.start()
        kept = []
        try:
            for i in range(6):
                _, task = self.api("POST", "/api/tasks", {"name": f"burst-del-{i}"})
                status, result = self.api("POST", f"/api/tasks/{task['id']}/delete")
                c.check(f"burst task {i} delete succeeds",
                        status == 200 and result.get("deleted") is True, f"status={status}")
            for i in range(3):
                _, task = self.api("POST", "/api/tasks", {"name": f"burst-keep-{i}"})
                kept.append(task["id"])
        finally:
            stop.set()
            for th in threads:
                th.join(timeout=5)
        c.check("concurrent state reads stayed healthy", not errors, errors[:3])

        def converged():
            s = self.state()
            if any(t["name"].startswith("burst-del-") for t in s["tasks"]):
                return None
            if not all(any(t["id"] == kid for t in s["tasks"]) for kid in kept):
                return None
            if not all(
                any(t["id"] == kid and t["volume"]["status"] == PRESENT for t in s["tasks"])
                for kid in kept
            ):
                return None  # a check round may still be settling (待确认)
            if not all(t["volume"]["status"] in (PRESENT, ABSENT, UNKNOWN, PENDING)
                       for t in s["tasks"]):
                return None
            return s

        snap = wait_for(converged, timeout=15, interval=0.15,
                         label="interleave convergence")
        c.check("deleted burst tasks absent from list",
                not any(t["name"].startswith("burst-del-") for t in snap["tasks"]))
        c.check("kept burst tasks present with valid volume status",
                all(any(t["id"] == kid and t["volume"]["status"] == PRESENT for t in snap["tasks"])
                    for kid in kept))
        c.check("no late result reverted create state",
                all(t["volume"]["status"] in (PRESENT, ABSENT, UNKNOWN, PENDING) for t in snap["tasks"]))

    def phase_ui_forms(self):
        c = self.checks
        c.section("8. UI form routes (rescan / fault toggle)")
        status, _, raw = http_request("POST", f"{self.ui_base}/volumes/rescan", form={})
        c.check("UI rescan form posts and redirects (200 after follow)", status == 200)
        status, _, html = http_request("GET", f"{self.ui_base}/")
        c.check("UI still renders watch panel after rescan", "临时卷目录监视" in html)
        status, _, _ = http_request(
            "POST", f"{self.ui_base}/volumes/directory-fault", form={"mode": "partial"})
        c.check("UI fault form accepts partial mode", status == 200)
        self.api("POST", "/api/volumes/directory-fault", {"mode": "none"})
        wait_for(lambda: self.state()["volume_check"]["readable"] is True, timeout=8,
                 label="fault cleared via API after UI form")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", help="host DATA_DIR for local mode (default: temp dir)")
    parser.add_argument("--api-base", help="existing API base URL (external mode)")
    parser.add_argument("--ui-base", help="existing UI base URL")
    parser.add_argument("--api-port", type=int, default=0)
    parser.add_argument("--ui-port", type=int, default=0)
    parser.add_argument("--compose", action="store_true",
                        help="use docker compose stack and exec for filesystem ops")
    parser.add_argument("--compose-file", default=None)
    args = parser.parse_args()
    driver = Driver(args)
    return driver.run()


if __name__ == "__main__":
    sys.exit(main())
