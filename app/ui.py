"""Flask UI for the finalizer handover page.

The UI holds no lifecycle rules of its own; every action is delegated to the
API double over HTTP.  ``API_BASE`` points at that service.
"""
import os

import requests
from flask import Flask, flash, redirect, render_template, request, url_for

API_BASE = os.environ.get("API_BASE", "http://127.0.0.1:5001")
TIMEOUT = 10


class ApiError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


def api(method, path, json=None):
    try:
        resp = requests.request(method, f"{API_BASE}{path}", json=json, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise ApiError(f"API double unreachable: {exc}") from exc
    try:
        body = resp.json()
    except ValueError:
        body = {"error": f"non-JSON response ({resp.status_code})"}
    if resp.status_code >= 400:
        raise ApiError(body.get("error", f"HTTP {resp.status_code}"))
    return body


def create_ui():
    app = Flask(__name__)
    app.secret_key = os.environ.get("SECRET_KEY", "demo-only-secret")
    app.config["API"] = api

    def state():
        return app.config["API"]("GET", "/api/state")

    def act(fn, success):
        try:
            result = fn()
        except ApiError as exc:
            flash(exc.message, "error")
            return None
        flash(success(result), "ok")
        return result

    @app.get("/")
    def index():
        try:
            snap = state()
        except ApiError as exc:
            return render_template("error.html", message=exc.message), 502
        return render_template("index.html", snap=snap)

    @app.post("/tasks")
    def create_task():
        act(
            lambda: app.config["API"](
                "POST", "/api/tasks", {"name": request.form.get("name", "")}
            ),
            lambda t: f"已创建 {t['name']}，终结器 {t['finalizer']}",
        )
        return redirect(url_for("index"))

    @app.post("/tasks/<task_id>/delete")
    def delete_task(task_id):
        act(
            lambda: app.config["API"]("POST", f"/api/tasks/{task_id}/delete"),
            lambda r: "卷已删除，任务已移除"
            if r.get("deleted")
            else f"删卷失败，仍由 {r['task']['delete_owner']} 负责重试",
        )
        return redirect(url_for("index"))

    @app.post("/tasks/<task_id>/volume-failure")
    def volume_failure(task_id):
        fail = request.form.get("fail") == "on"
        act(
            lambda: app.config["API"](
                "POST", f"/api/tasks/{task_id}/volume-failure", {"fail": fail}
            ),
            lambda t: "已开启删卷失败模拟" if fail else "已关闭删卷失败模拟",
        )
        return redirect(url_for("index"))

    @app.post("/handover/start")
    def handover_start():
        act(
            lambda: app.config["API"]("POST", "/api/handover/start"),
            lambda r: f"交接已开始，{r['swapped']} 个未开始删除的任务换用新终结器",
        )
        return redirect(url_for("index"))

    @app.post("/handover/complete")
    def handover_complete():
        act(
            lambda: app.config["API"]("POST", "/api/handover/complete"),
            lambda h: "旧控制器已可停止，交接完成",
        )
        return redirect(url_for("index"))

    @app.post("/volumes/rescan")
    def volume_rescan():
        act(
            lambda: app.config["API"]("POST", "/api/volumes/rescan"),
            lambda r: "已请求按当前卷目录重新确认（后台异步检查，无需等待）",
        )
        return redirect(url_for("index"))

    @app.post("/volumes/directory-fault")
    def volume_directory_fault():
        mode = request.form.get("mode", "error")
        messages = {
            "error": "已模拟卷目录整体读取失败：无法核实的卷标为未知，任务与交接仍可操作",
            "partial": "已模拟卷目录读取不完整：未核实的卷标为未知",
            "none": "已恢复卷目录读取，并按当前目录重新确认",
        }
        act(
            lambda: app.config["API"](
                "POST", "/api/volumes/directory-fault", {"mode": mode}
            ),
            lambda s: messages.get(s.get("fault_mode"), "卷目录读取故障设置已更新"),
        )
        return redirect(url_for("index"))

    @app.post("/reset")
    def reset():
        act(
            lambda: app.config["API"]("POST", "/api/reset"),
            lambda r: "已重置演示环境",
        )
        return redirect(url_for("index"))

    return app


app = create_ui()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
