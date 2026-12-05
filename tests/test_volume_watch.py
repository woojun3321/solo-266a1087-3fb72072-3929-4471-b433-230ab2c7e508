"""Tests for the cached, asynchronous volume-directory verification.

Covers the handover-page disk-read optimization and its semantics:

* unchanged directory -> repeated snapshots/ticks never rescan or probe;
* external move away/back is observed with a fresh confirmation time;
* replacing the directory with another copy (same path and mtime) is
  re-confirmed via directory identity;
* unreadable / partially readable directory -> unverifiable volumes unknown,
  while task list and handover keep working;
* unfinished round -> volumes marked pending; state/handover calls do not
  wait for the round;
* create shows present immediately, delete removes the row immediately, and
  late scan results are fenced by newer revisions.
"""
import threading
import time

import pytest
from werkzeug.serving import make_server

import app.api as api_mod
import app.ui as ui_mod
from app.store import Store
from app.volumes import ABSENT, PENDING, PRESENT, UNKNOWN


def wait_until(predicate, timeout=5.0, interval=0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


@pytest.fixture()
def task_store(tmp_path):
    return Store(str(tmp_path))


@pytest.fixture()
def api_ctx(tmp_path, monkeypatch):
    # Deterministic: no background poller; tests drive rounds explicitly.
    monkeypatch.setenv("VOLUME_WATCHER", "0")
    application = api_mod.create_api(str(tmp_path))
    return application.test_client(), application.config["STORE"]


# ----------------------------------------------------------------- caching
def test_repeated_refresh_with_unchanged_dir_never_rescans_or_probes(task_store):
    w = task_store.watcher
    task_store.create_task("a")
    task_store.create_task("b")
    w.run_round("initial")

    assert w.metrics["dir_scans"] == 1
    assert w.metrics["per_volume_probes"] == 0
    snap = task_store.snapshot()
    assert {t["volume"]["status"] for t in snap["tasks"]} == {PRESENT}
    assert all(t["volume"]["confirmed_at"] for t in snap["tasks"])

    # Repeated page-state reads (each kicks the watcher) and cheap polls.
    for _ in range(6):
        task_store.snapshot()
        w.tick()

    assert w.metrics["dir_scans"] == 1          # no rescan
    assert w.metrics["per_volume_probes"] == 0  # no per-volume stat
    assert w.metrics["cache_hits"] >= 6
    # Back-compat boolean remains accurate.
    assert all(t["volume_exists"] is True for t in task_store.snapshot()["tasks"])
    summary = task_store.snapshot()["volume_check"]
    assert summary["metrics"]["dir_scans"] == 1


def test_external_move_away_and_back_updates_verdict_and_time(task_store, tmp_path):
    import os

    w = task_store.watcher
    w.interval = 0.05  # fast background polling for the test
    task = task_store.create_task("movable")
    w.run_round()
    assert w.view(task["id"])["status"] == PRESENT
    confirmed_first = w.view(task["id"])["confirmed_at"]

    w.start()
    try:
        away = tmp_path / "moved-away"
        away.mkdir()
        moved = away / f"{task['id']}.volume"

        # Operator moves the volume out of the directory.
        os.rename(task_store.volume_path(task["id"]), str(moved))
        assert wait_until(lambda: w.view(task["id"])["status"] == ABSENT)
        assert w.view(task["id"])["confirmed_at"]
        scans_after_away = w.metrics["dir_scans"]
        assert scans_after_away >= 2

        # Operator puts the volume back.
        os.rename(str(moved), task_store.volume_path(task["id"]))
        assert wait_until(lambda: w.view(task["id"])["status"] == PRESENT)
        assert w.view(task["id"])["confirmed_at"] >= confirmed_first
        assert w.metrics["dir_scans"] > scans_after_away
    finally:
        w.stop()

    # The state payload handed to the page carries the new verdict/time.
    snap = task_store.snapshot()
    row = next(t for t in snap["tasks"] if t["id"] == task["id"])
    assert row["volume_status"] == PRESENT
    assert row["volume_checked_at"] == w.view(task["id"])["confirmed_at"]


def test_replaced_directory_same_path_and_mtime_is_reconfirmed(task_store, tmp_path):
    import os

    w = task_store.watcher
    keep = task_store.create_task("keep")
    drop = task_store.create_task("drop")
    w.run_round()
    old_ino = w.dir_signature[1]
    old_st = os.stat(task_store.volume_dir)

    # Build "another copy" of the directory that preserves mtime but omits
    # the drop task's volume.
    replacement = tmp_path / "volumes-replacement"
    replacement.mkdir()
    with open(task_store.volume_path(keep["id"]), "rb") as src, \
            open(replacement / f"{keep['id']}.volume", "wb") as dst:
        dst.write(src.read())
    os.utime(replacement, ns=(old_st.st_atime_ns, old_st.st_mtime_ns))

    old_dir = tmp_path / "volumes-old"
    os.rename(task_store.volume_dir, old_dir)
    os.rename(replacement, task_store.volume_dir)

    new_st = os.stat(task_store.volume_dir)
    assert new_st.st_mtime_ns == old_st.st_mtime_ns  # 修改时间相同
    assert new_st.st_ino != old_ino                 # 目录身份已换

    w.tick()
    assert w.dir_signature[1] != old_ino
    assert w.view(keep["id"])["status"] == PRESENT
    assert w.view(drop["id"])["status"] == ABSENT

    # An explicit rescan also re-confirms even with an identical signature.
    scans = w.metrics["dir_scans"]
    w.request_round()
    w.tick()
    assert w.metrics["dir_scans"] == scans + 1
    assert w.view(drop["id"])["status"] == ABSENT


# ------------------------------------------------------- read failures
def test_whole_directory_read_failure_marks_unknown_and_work_continues(task_store):
    w = task_store.watcher
    task = task_store.create_task("healthy-before-fault")
    w.run_round()

    w.set_fault_mode("error")
    w.tick()

    status = w.status()
    assert status["readable"] is False
    assert "read failure" in status["last_error"]
    assert w.view(task["id"])["status"] == UNKNOWN

    snap = task_store.snapshot()
    assert snap["tasks"][0]["volume"]["status"] == UNKNOWN
    assert snap["volume_check"]["fault_mode"] == "error"

    # Task list and handover remain fully usable during the outage.
    result = task_store.start_handover()
    assert result["swapped"] == 1
    created = task_store.create_task("created-during-outage")
    # The create write itself succeeded -> authoritative present immediately.
    assert w.view(created["id"])["status"] == PRESENT

    # Recovery: fault cleared forces re-confirmation against the current dir.
    w.set_fault_mode("none")
    w.tick()
    assert w.status()["readable"] is True
    assert w.status()["last_error"] is None
    assert w.view(task["id"])["status"] == PRESENT
    assert w.view(created["id"])["status"] == PRESENT


def test_partial_directory_read_marks_only_unobserved_volumes_unknown(task_store):
    w = task_store.watcher
    tasks = [task_store.create_task(f"partial-{i}") for i in range(4)]
    w.run_round()
    assert all(w.view(t["id"])["status"] == PRESENT for t in tasks)

    w.set_fault_mode("partial")
    w.tick()  # scan enumerates two entries then aborts

    statuses = [w.view(t["id"])["status"] for t in tasks]
    assert sorted(statuses) == sorted([PRESENT, PRESENT, UNKNOWN, UNKNOWN])
    # The task list is still complete.
    assert len(task_store.snapshot()["tasks"]) == 4

    w.set_fault_mode("none")
    w.tick()
    assert all(w.view(t["id"])["status"] == PRESENT for t in tasks)


# --------------------------------------------- pending / interleaving / fence
def test_pending_while_round_runs_and_create_delete_interleave(task_store):
    w = task_store.watcher
    a = task_store.create_task("round-a")
    d = task_store.create_task("round-d")

    gate = threading.Event()
    w.set_round_hook(lambda _round_no: gate.wait(10))
    worker = threading.Thread(target=w.run_round, args=("gated",), daemon=True)
    worker.start()
    try:
        assert wait_until(lambda: w.status()["checking"])

        t0 = time.monotonic()
        snap = task_store.snapshot()  # must return immediately, not wait
        assert time.monotonic() - t0 < 2.0
        by_name = {t["name"]: t for t in snap["tasks"]}
        assert by_name["round-a"]["volume_status"] == PENDING
        assert by_name["round-d"]["volume_status"] == PENDING

        # Create succeeds -> row and volume shown present right away.
        c = task_store.create_task("round-c")
        assert w.view(c["id"])["status"] == PRESENT

        # Delete succeeds -> task removed from the list immediately.
        deleted = task_store.delete_task(d["id"])
        assert deleted is None
        assert d["id"] not in task_store.data["tasks"]

        snap = task_store.snapshot()
        assert {t["name"] for t in snap["tasks"]} == {"round-a", "round-c"}
        c_row = next(t for t in snap["tasks"] if t["name"] == "round-c")
        assert c_row["volume"]["status"] == PRESENT
        a_row = next(t for t in snap["tasks"] if t["name"] == "round-a")
        assert a_row["volume"]["status"] == PENDING
    finally:
        gate.set()
        worker.join(timeout=5)
        w.set_round_hook(None)

    assert not worker.is_alive()
    assert w.view(a["id"])["status"] == PRESENT
    assert w.view(c["id"])["status"] == PRESENT
    # Deleted id has no cached verdict anymore.
    assert w.view(d["id"])["status"] == PENDING  # absent entry -> initial pending view
    assert d["id"] not in task_store.snapshot()["tasks"]


def test_late_scan_result_cannot_revert_newer_local_confirmation(task_store):
    w = task_store.watcher
    task = task_store.create_task("fenced")
    w.run_round()
    assert w.view(task["id"])["status"] == PRESENT
    base_rev = w._rev

    # An older round has published its pending marker and is about to read...
    w.round_seq += 1
    w.current_round = w.round_seq
    with w._lock:
        w.round_active = True
        w.results[task["id"]]["status"] = PENDING
        w.results[task["id"]]["round"] = w.round_seq

    # ...meanwhile a newer authoritative local confirmation lands.
    w.note_local_present(task["id"], detail="volume rewritten by writer")
    assert w.view(task["id"])["status"] == PRESENT

    # The old round's late scan outcome claims the volume is absent.
    w._publish(
        ids=[task["id"]],
        current_ids={task["id"]},
        entries={},  # stale scan saw nothing
        read_error=None,
        dir_stat=None,
        round_no=w.round_seq,
        base_rev=base_rev,
        reason="late-stale",
    )

    assert w.view(task["id"])["status"] == PRESENT  # not reverted to absent
    assert w.metrics["late_results_skipped"] == 1
    with w._lock:
        w.round_active = False


# ----------------------------------------------------------------- HTTP API
def test_reset_clears_cached_verdicts_and_injected_fault(task_store):
    w = task_store.watcher
    task_store.create_task("reset-me")
    w.run_round()
    w.set_fault_mode("error")
    w.tick()
    assert w.status()["readable"] is False

    task_store.reset()

    assert w.results == {}
    assert w.fault_mode == "none"
    assert w.dir_signature is None
    snap = task_store.snapshot()
    assert snap["tasks"] == []
    assert snap["volume_check"]["readable"] is True


def test_state_and_volume_endpoints_over_http(api_ctx):
    client, store = api_ctx
    store.watcher.run_round()  # settle the seeded demo tasks deterministically

    body = client.get("/api/state").get_json()
    assert "volume_check" in body
    assert len(body["tasks"]) == 2  # SEED_DEMO default on
    assert all(t["volume_status"] == PRESENT for t in body["tasks"])
    assert body["volume_check"]["metrics"]["dir_scans"] == 1

    resp = client.post("/api/volumes/rescan")
    assert resp.status_code == 202
    assert resp.get_json()["queued"] is True

    bad = client.post("/api/volumes/directory-fault", json={"mode": "nope"})
    assert bad.status_code == 400

    fault = client.post("/api/volumes/directory-fault", json={"fail": True})
    assert fault.status_code == 200
    assert fault.get_json()["fault_mode"] == "error"
    store.watcher.tick()  # the endpoint only queues the forced round

    body = client.get("/api/state").get_json()
    assert body["volume_check"]["readable"] is False
    assert all(t["volume"]["status"] == UNKNOWN for t in body["tasks"])

    client.post("/api/volumes/directory-fault", json={"mode": "none"})
    store.watcher.tick()
    body = client.get("/api/state").get_json()
    assert body["volume_check"]["readable"] is True
    assert all(t["volume"]["status"] == PRESENT for t in body["tasks"])

    check = client.get("/api/volume-check")
    assert check.status_code == 200
    assert check.get_json()["path"] == store.volume_dir


def test_state_and_handover_return_immediately_while_round_blocked(api_ctx):
    client, store = api_ctx
    task = store.create_task("blocked-round-task")

    gate = threading.Event()
    store.watcher.set_round_hook(lambda _r: gate.wait(10))
    worker = threading.Thread(target=store.watcher.run_round, daemon=True)
    worker.start()
    try:
        assert wait_until(lambda: store.watcher.status()["checking"])

        started = time.monotonic()
        resp = client.get("/api/state")
        assert resp.status_code == 200
        assert time.monotonic() - started < 2.0
        body = resp.get_json()
        row = next(t for t in body["tasks"] if t["id"] == task["id"])
        assert row["volume"]["status"] == PENDING

        started = time.monotonic()
        resp = client.post("/api/handover/start")
        assert resp.status_code == 200
        assert time.monotonic() - started < 2.0
        assert resp.get_json()["swapped"] >= 1
    finally:
        gate.set()
        worker.join(timeout=5)
        store.watcher.set_round_hook(None)


# ----------------------------------------------------------------------- UI
@pytest.fixture()
def live_ui(tmp_path, monkeypatch):
    monkeypatch.setenv("VOLUME_CHECK_INTERVAL", "0.2")
    application = api_mod.create_api(str(tmp_path))  # background watcher on
    server = make_server("127.0.0.1", 0, application)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    old_base = ui_mod.API_BASE
    ui_mod.API_BASE = base
    ui_client = ui_mod.create_ui().test_client()
    store = application.config["STORE"]
    try:
        yield ui_client, base, store
    finally:
        ui_mod.API_BASE = old_base
        server.shutdown()
        thread.join(timeout=5)
        store.watcher.stop()


def test_ui_page_renders_watch_panel_badges_and_fault_recovery(live_ui):
    ui, _base, store = live_ui
    store.create_task("ui-volume-demo")
    assert wait_until(
        lambda: all(t["volume"]["status"] == PRESENT for t in store.snapshot()["tasks"]),
        timeout=8.0,
    )

    # The page is server-rendered from the cached verdict; poll the HTML so a
    # legitimate in-flight re-check (待确认) settles before asserting badges.
    def page_has_present_badge():
        return "vol-badge present" in ui.get("/").get_data(as_text=True)

    assert wait_until(page_has_present_badge, timeout=8.0)
    html = ui.get("/").get_data(as_text=True)
    assert "临时卷目录监视" in html
    assert "确认" in html
    assert 'id="auto-refresh"' in html

    # Page form: inject the read failure -> flash + unknown badges render.
    resp = ui.post(
        "/volumes/directory-fault", data={"mode": "error"}, follow_redirects=True
    )
    page = resp.get_data(as_text=True)
    assert "未知" in page
    assert wait_until(lambda: store.watcher.status()["readable"] is False)

    # Block a round and reload the page: unfinished volumes render 待确认.
    gate = threading.Event()
    store.watcher.set_round_hook(lambda _r: gate.wait(10))
    store.watcher.request_round("ui-gated")
    try:
        assert wait_until(lambda: store.watcher.status()["checking"])
        pending_html = ui.get("/").get_data(as_text=True)
        assert "待确认" in pending_html
    finally:
        gate.set()
        store.watcher.set_round_hook(None)
        assert wait_until(lambda: not store.watcher.status()["checking"])

    # Recovery through the original page.
    resp = ui.post(
        "/volumes/directory-fault", data={"mode": "none"}, follow_redirects=True
    )
    assert "已恢复卷目录读取" in resp.get_data(as_text=True)
    assert wait_until(lambda: store.watcher.status()["readable"] is True)

    resp = ui.post("/volumes/rescan", follow_redirects=True)
    assert "已请求按当前卷目录重新确认" in resp.get_data(as_text=True)
