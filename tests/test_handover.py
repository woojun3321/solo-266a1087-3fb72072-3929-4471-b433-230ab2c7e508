import json
import os
import threading

import pytest
from werkzeug.serving import make_server

import app.api as api_mod
import app.ui as ui_mod
from app.store import NEW_FINALIZER, OLD_FINALIZER, Store


@pytest.fixture()
def store(tmp_path):
    return Store(str(tmp_path))


@pytest.fixture()
def client(store, tmp_path):
    application = api_mod.create_api(str(tmp_path))
    application.config["STORE"] = store
    return application.test_client()


def post(client, url, **json_body):
    resp = client.post(url, json=json_body or None)
    return resp.status_code, resp.get_json()


def test_new_tasks_use_old_then_new_finalizer(store, client):
    status, task = post(client, "/api/tasks", name="alpha")
    assert status == 201
    assert task["finalizer"] == OLD_FINALIZER
    assert store.volume_exists(task["id"])

    post(client, "/api/handover/start")
    status, task2 = post(client, "/api/tasks", name="beta")
    assert status == 201
    assert task2["finalizer"] == NEW_FINALIZER

    # Old finalizer is refused for new tasks after handover starts.
    status, body = post(client, "/api/tasks", finalizer=OLD_FINALIZER)
    assert status == 400


def test_handover_swaps_only_tasks_that_have_not_started_deleting(store, client):
    _, started = post(client, "/api/tasks", name="started")
    _, waiting = post(client, "/api/tasks", name="waiting")

    # Deletion of ``started`` begins before handover; it gets blocked so it
    # stays alive and visible while handover runs.
    post(client, f"/api/tasks/{started['id']}/volume-failure", fail=True)
    status, result = post(client, f"/api/tasks/{started['id']}/delete")
    assert status == 200 and result["deleted"] is False
    assert result["task"]["delete_owner"] == OLD_FINALIZER

    status, result = post(client, "/api/handover/start")
    assert status == 200
    assert result["swapped"] == 1  # only the task not yet deleting

    snap = store.snapshot()
    by_name = {t["name"]: t for t in snap["tasks"]}
    assert by_name["started"]["finalizer"] == OLD_FINALIZER
    assert by_name["waiting"]["finalizer"] == NEW_FINALIZER
    assert snap["handover"]["old_remaining"] == 1
    assert snap["handover"]["can_stop_old"] is False


def test_completion_blocked_until_old_owned_task_cleanup(store, client):
    _, task = post(client, "/api/tasks", name="t")
    post(client, f"/api/tasks/{task['id']}/volume-failure", fail=True)
    post(client, f"/api/tasks/{task['id']}/delete")
    post(client, "/api/handover/start")

    status, body = post(client, "/api/handover/complete")
    assert status == 409
    assert "still owned" in body["error"]

    post(client, f"/api/tasks/{task['id']}/volume-failure", fail=False)
    status, result = post(client, f"/api/tasks/{task['id']}/delete")
    assert status == 200 and result["deleted"] is True
    assert not store.volume_exists(task["id"])
    with pytest.raises(Exception):
        store.get_task(task["id"])
    assert task["id"] not in store.data["tasks"]

    status, handover = post(client, "/api/handover/complete")
    assert status == 200 and handover["status"] == "complete"
    state = store.handover_state()
    assert state["status"] == "complete" and state["old_remaining"] == 0


def test_failed_volume_delete_is_retried_by_the_original_owner(store, client):
    _, task = post(client, "/api/tasks", name="retry-me")
    post(client, f"/api/tasks/{task['id']}/volume-failure", fail=True)
    status, result = post(client, f"/api/tasks/{task['id']}/delete")
    assert status == 200 and result["deleted"] is False
    assert result["task"]["phase"] == "blocked"
    assert result["task"]["delete_owner"] == OLD_FINALIZER
    assert store.volume_exists(task["id"])

    # A retry that fails again stays with the original owner.
    status, result = post(client, f"/api/tasks/{task['id']}/delete")
    assert result["task"]["delete_owner"] == OLD_FINALIZER
    assert result["task"]["attempts"] == 2

    # Simulated failure lifted: retry succeeds and only then removes the task.
    post(client, f"/api/tasks/{task['id']}/volume-failure", fail=False)
    status, result = post(client, f"/api/tasks/{task['id']}/delete")
    assert result["deleted"] is True
    assert not store.volume_exists(task["id"])
    assert task["id"] not in store.data["tasks"]


def test_deletion_and_handover_interleaved(store, client):
    """Old task mid-delete, handover, new task deleted, then old retry."""
    _, old_task = post(client, "/api/tasks", name="old-a")
    post(client, f"/api/tasks/{old_task['id']}/volume-failure", fail=True)
    post(client, f"/api/tasks/{old_task['id']}/delete")

    post(client, "/api/handover/start")
    _, new_task = post(client, "/api/tasks", name="new-b")
    assert new_task["finalizer"] == NEW_FINALIZER

    # New task's deletion is owned by the new finalizer and completes.
    status, r = post(client, f"/api/tasks/{new_task['id']}/delete")
    assert status == 200 and r["deleted"] is True

    # Old task is still blocked and still owned by old; old-only remaining.
    assert not store.volume_exists(new_task["id"])
    assert store.handover_state()["old_remaining"] == 1

    # A new task created after handover cannot be owned by the old controller.
    post(client, f"/api/tasks/{old_task['id']}/volume-failure", fail=False)
    status, r = post(client, f"/api/tasks/{old_task['id']}/delete")
    assert r["deleted"] is True
    assert not store.volume_exists(old_task["id"])

    snap = store.snapshot()
    assert snap["handover"]["old_remaining"] == 0
    assert snap["handover"]["can_stop_old"] is True


def test_state_survives_reload(tmp_path):
    s1 = Store(str(tmp_path))
    _, task = s1.snapshot(), s1.create_task("persist")
    s1.start_handover()
    s2 = Store(str(tmp_path))
    assert s2.handover_state()["status"] == "open"
    assert task["id"] in s2.data["tasks"]
    assert s2.get_task(task["id"])["finalizer"] == NEW_FINALIZER


def test_volume_file_is_one_per_task(tmp_path):
    s = Store(str(tmp_path))
    a = s.create_task("a")
    b = s.create_task("b")
    assert set(os.listdir(s.volume_dir)) == {f"{a['id']}.volume", f"{b['id']}.volume"}
    with open(s.volume_path(a["id"]), encoding="utf-8") as f:
        assert a["id"] in f.read()


@pytest.fixture()
def live_api(tmp_path):
    application = api_mod.create_api(str(tmp_path))
    server = make_server("127.0.0.1", 0, application)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    thread.join(timeout=5)


def test_ui_posts_through_api_double(live_api, monkeypatch):
    monkeypatch.setattr(ui_mod, "API_BASE", live_api)
    ui = ui_mod.create_ui().test_client()

    def page():
        r = ui.get("/")
        assert r.status_code == 200
        return r.get_data(as_text=True)

    assert "未开始" in page()
    ui.post("/tasks", data={"name": "via-ui"})
    html = page()
    assert "via-ui" in html
    ui.post("/handover/start")
    html = page()
    assert "进行中" in html

    # Create after handover and check the finalizer shown in the page.
    ui.post("/tasks", data={"name": "after-ui"})
    html = page()
    assert NEW_FINALIZER in html

    # Trigger a blocked delete via the page and assert the UI reports it.
    import requests
    snap = requests.get(f"{live_api}/api/state", timeout=5).json()
    task = next(t for t in snap["tasks"] if t["name"] == "via-ui")
    requests.post(
        f"{live_api}/api/tasks/{task['id']}/volume-failure", json={"fail": True}, timeout=5
    )
    r = ui.post(f"/tasks/{task['id']}/delete", follow_redirects=True)
    assert "删卷失败" in r.get_data(as_text=True)
    requests.post(
        f"{live_api}/api/tasks/{task['id']}/volume-failure", json={"fail": False}, timeout=5
    )
    r = ui.post(f"/tasks/{task['id']}/delete", follow_redirects=True)
    assert "卷已删除" in r.get_data(as_text=True)
