"""HTTP API double for the Kubernetes backup-controller handover.

Run independently from the UI (see ``docker-compose.yml``).  All handover and
volume-cleanup rules are enforced here, not in the page.
"""
import os

from flask import Flask, jsonify, request

from .store import HandoverError, Store


def create_api(data_dir=None):
    app = Flask(__name__)
    store = Store(data_dir or os.environ.get("DATA_DIR", "/data"))
    app.config["STORE"] = store
    if os.environ.get("SEED_DEMO", "1") == "1":
        store.seed_demo()
    # Background volume-directory watcher (cached scans).  Set
    # VOLUME_WATCHER=0 to keep checks fully manual/deterministic in tests.
    if os.environ.get("VOLUME_WATCHER", "1") != "0":
        store.watcher.start()

    def store():
        return app.config["STORE"]

    def error(exc):
        return jsonify({"error": exc.message}), exc.status

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/state")
    def state():
        return jsonify(store().snapshot())

    @app.get("/api/volume-check")
    def volume_check():
        return jsonify(store().watcher.status())

    @app.post("/api/volumes/rescan")
    def volumes_rescan():
        # Async: just wake the watcher; the request never waits for a round.
        store().watcher.request_round("api-rescan")
        return jsonify({"queued": True, "volume_check": store().watcher.status()}), 202

    @app.post("/api/volumes/directory-fault")
    def volume_directory_fault():
        body = request.get_json(silent=True) or {}
        if "mode" in body:
            mode = body.get("mode")
        else:
            mode = "error" if body.get("fail") else "none"
        try:
            store().watcher.set_fault_mode(mode)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(store().watcher.status())

    @app.post("/api/tasks")
    def create_task():
        body = request.get_json(silent=True) or {}
        try:
            task = store().create_task(body.get("name"), body.get("finalizer"))
        except HandoverError as exc:
            return error(exc)
        return jsonify(task), 201

    @app.post("/api/tasks/<task_id>/delete")
    def delete_task(task_id):
        try:
            task = store().delete_task(task_id)
        except HandoverError as exc:
            return error(exc)
        if task is None:
            return jsonify({"deleted": True, "task": task_id})
        return jsonify({"deleted": False, "task": task})

    @app.post("/api/tasks/<task_id>/volume-failure")
    def volume_failure(task_id):
        body = request.get_json(silent=True) or {}
        fail = bool(body.get("fail", True))
        try:
            task = store().set_volume_failure(task_id, fail)
        except HandoverError as exc:
            return error(exc)
        return jsonify(task)

    @app.post("/api/handover/start")
    def handover_start():
        try:
            result = store().start_handover()
        except HandoverError as exc:
            return error(exc)
        return jsonify(result)

    @app.post("/api/handover/complete")
    def handover_complete():
        try:
            handover = store().complete_handover()
        except HandoverError as exc:
            return error(exc)
        return jsonify(handover)

    @app.post("/api/reset")
    def reset():
        store().reset()
        return jsonify({"ok": True})

    return app


if __name__ == "__main__":
    create_api().run(host="0.0.0.0", port=int(os.environ.get("PORT", "5001")))
