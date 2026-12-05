import json
import os
import threading
import uuid
from datetime import datetime, timezone

from .volumes import PRESENT as VOL_PRESENT, VolumeWatcher

OLD_FINALIZER = "backup-old-controller"
NEW_FINALIZER = "backup-new-controller"

PENDING = "pending"
DELETING = "deleting"
BLOCKED = "blocked"

STATE_FILE = "state.json"


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class HandoverError(Exception):
    """Raised for a rule violation reported back to the UI."""

    def __init__(self, message, status=409):
        super().__init__(message)
        self.message = message
        self.status = status


class Store:
    """Task/volume lifecycle plus handover state.

    ``volume_dir`` holds one file per temporary volume.  ``fail_volume``
    simulates the volume delete failing; it is a set of task ids.
    """

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.volume_dir = os.path.join(data_dir, "volumes")
        os.makedirs(self.volume_dir, exist_ok=True)
        self.state_path = os.path.join(data_dir, STATE_FILE)
        self.lock = threading.RLock()
        self.data = self._load()
        # Directory-level cached/async volume verification.  The background
        # thread is started by the API factory (``create_api``); direct users
        # (tests, scripts) can call ``watcher.run_round()`` deterministically.
        self.watcher = VolumeWatcher(
            self.volume_dir, known_ids_provider=self._watcher_known_ids
        )

    def _watcher_known_ids(self):
        """Current task ids, safe to call from the watcher thread."""
        with self.lock:
            return list(self.data["tasks"].keys())

    # ---------------------------------------------------------------- persistence
    def _load(self):
        if os.path.exists(self.state_path):
            with open(self.state_path, encoding="utf-8") as f:
                data = json.load(f)
        else:
            data = {}
        data.setdefault("tasks", {})
        # handover: None | "open" | "complete"; old controller considered stopped
        # only when handover is "open" and no task is still owned by the old one.
        data.setdefault("handover", {"status": "idle", "started_at": None, "completed_at": None})
        data.setdefault("fail_volume", [])
        data.setdefault("events", [])
        return data

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)

    def _event(self, kind, message, task=None):
        self.data["events"].append(
            {"at": now(), "kind": kind, "message": message, "task": task}
        )
        # keep the log bounded for a long-running demo
        del self.data["events"][:-200]

    # ---------------------------------------------------------------- volumes
    def volume_path(self, task_id):
        return os.path.join(self.volume_dir, f"{task_id}.volume")

    def volume_exists(self, task_id):
        return os.path.exists(self.volume_path(task_id))

    def _create_volume(self, task_id):
        with open(self.volume_path(task_id), "w", encoding="utf-8") as f:
            f.write(f"temporary volume for task {task_id}\n")

    def _delete_volume(self, task_id):
        try:
            os.remove(self.volume_path(task_id))
        except FileNotFoundError:
            pass

    # ---------------------------------------------------------------- tasks
    def create_task(self, name=None, finalizer=None):
        with self.lock:
            task_id = str(uuid.uuid4())
            handover = self.data["handover"]["status"]
            if finalizer is None:
                finalizer = NEW_FINALIZER if handover != "idle" else OLD_FINALIZER
            if finalizer not in (OLD_FINALIZER, NEW_FINALIZER):
                raise HandoverError(f"unknown finalizer {finalizer!r}", 400)
            if handover != "idle" and finalizer == OLD_FINALIZER:
                raise HandoverError(
                    "new tasks must use the new finalizer once handover started", 400
                )
            task = {
                "id": task_id,
                "name": (name or "").strip() or f"task-{task_id.split('-')[0]}",
                "finalizer": finalizer,
                "delete_started": None,
                "delete_owner": None,
                "phase": PENDING,
                "created_at": now(),
                "attempts": 0,
                "last_error": None,
            }
            self._create_volume(task_id)
            # The create-time write is an authoritative confirmation: the
            # page must show the volume immediately even before the next
            # directory scan finishes, and a late scan must not revert it.
            self.watcher.note_local_present(task_id)
            self.data["tasks"][task_id] = task
            self._event("create", f"created with {finalizer}", task_id)
            self._save()
            return task

    def delete_task(self, task_id):
        """Start (or retry) deletion.  Never removes an undeleted-volume task."""
        with self.lock:
            task = self._task(task_id)
            if task["delete_started"] is None:
                # Owner is fixed here, at deletion start, and never changes.
                task["delete_started"] = now()
                task["delete_owner"] = task["finalizer"]
                task["phase"] = DELETING
                self._event(
                    "delete-start",
                    f"deletion started by {task['delete_owner']}",
                    task_id,
                )
                self._save()
                return self._attempt_cleanup(task)

            # Already started: a retry stays with the original owner.
            if task["phase"] == BLOCKED or task["phase"] == DELETING:
                self._event(
                    "delete-retry",
                    f"retry still handled by {task['delete_owner']}",
                    task_id,
                )
                return self._attempt_cleanup(task)
            raise HandoverError("task is not deletable", 409)

    def _attempt_cleanup(self, task):
        task["attempts"] += 1
        task_id = task["id"]
        if task_id in self.data["fail_volume"]:
            task["phase"] = BLOCKED
            task["last_error"] = "volume delete failed (simulated)"
            self._event(
                "volume-delete-failed",
                f"attempt {task['attempts']} failed; owner {task['delete_owner']}",
                task_id,
            )
            self._save()
            return task
        if not self.volume_exists(task_id):
            # Volume already gone (e.g. retry after a partial step).
            pass
        self._delete_volume(task_id)
        if self.volume_exists(task_id):  # pragma: no cover - defensive
            task["phase"] = BLOCKED
            task["last_error"] = "volume still present after delete"
            self._save()
            return task
        task["last_error"] = None
        # Only now is the task removed.
        del self.data["tasks"][task_id]
        # The list row is gone immediately; drop the cached volume verdict so
        # a late check round cannot resurrect or contradict the removal.
        self.watcher.forget(task_id)
        self.data["fail_volume"] = [t for t in self.data["fail_volume"] if t != task_id]
        self._event(
            "task-removed",
            f"volume deleted; task removed (attempt {task['attempts']})",
            task_id,
        )
        self._save()
        return None

    def set_volume_failure(self, task_id, fail):
        with self.lock:
            task = self._task(task_id)
            if task["delete_started"] is not None and task["phase"] != BLOCKED:
                raise HandoverError(
                    "volume failure is only useful before cleanup or on a blocked task"
                )
            fails = set(self.data["fail_volume"])
            if fail:
                fails.add(task_id)
            else:
                fails.discard(task_id)
            self.data["fail_volume"] = sorted(fails)
            self._event(
                "volume-failure-toggle",
                f"simulated volume failure {'on' if fail else 'off'}",
                task_id,
            )
            self._save()
            return task

    def _task(self, task_id):
        task = self.data["tasks"].get(task_id)
        if task is None:
            raise HandoverError("task not found", 404)
        return task

    def get_task(self, task_id):
        with self.lock:
            return self._task(task_id)

    # ---------------------------------------------------------------- handover
    def start_handover(self):
        with self.lock:
            h = self.data["handover"]
            if h["status"] == "open":
                raise HandoverError("handover already in progress")
            if h["status"] == "complete":
                raise HandoverError("old controller has already been stopped")
            swapped = 0
            for task in self.data["tasks"].values():
                if task["delete_started"] is None and task["finalizer"] == OLD_FINALIZER:
                    task["finalizer"] = NEW_FINALIZER
                    swapped += 1
            h["status"] = "open"
            h["started_at"] = now()
            h["completed_at"] = None
            self._event(
                "handover-start",
                f"handover open; switched {swapped} not-yet-deleting task(s)",
            )
            self._save()
            return {"swapped": swapped, "handover": dict(h)}

    def old_owned_tasks(self):
        """Tasks the old controller still has to finish cleaning up."""
        with self.lock:
            return [
                t
                for t in self.data["tasks"].values()
                if t["delete_started"] is not None and t["delete_owner"] == OLD_FINALIZER
            ]

    def handover_state(self):
        with self.lock:
            h = dict(self.data["handover"])
            remaining = len(self.old_owned_tasks())
            h["old_remaining"] = remaining
            # "old controller draining": still finishing deletions it owns.
            h["draining"] = h["status"] == "open" and remaining > 0
            h["can_stop_old"] = h["status"] == "open" and remaining == 0
            return h

    def complete_handover(self):
        with self.lock:
            h = self.data["handover"]
            if h["status"] != "open":
                raise HandoverError("no handover in progress")
            remaining = self.old_owned_tasks()
            if remaining:
                raise HandoverError(
                    f"{len(remaining)} task(s) still owned by the old controller; "
                    "finish their volume cleanup first"
                )
            h["status"] = "complete"
            h["completed_at"] = now()
            self._event("handover-complete", "old controller may be stopped")
            self._save()
            return dict(h)

    def reset(self):
        """Demo-only: clear everything and go back to the old controller."""
        with self.lock:
            for task_id in list(self.data["tasks"]):
                self._delete_volume(task_id)
            self.data["tasks"] = {}
            self.data["handover"] = {"status": "idle", "started_at": None, "completed_at": None}
            self.data["fail_volume"] = []
            self.data["events"] = []
            self._save()
            # Drop cached volume verdicts and any injected read fault so the
            # next page render starts from a clean, re-confirmed inventory.
            self.watcher.reset_cache()
            self._event("reset", "demo reset to old controller")
            self._save()

    def seed_demo(self):
        """Create sample tasks on a pristine store (one volume file each)."""
        with self.lock:
            if self.data["tasks"] or self.data["handover"]["status"] != "idle":
                return []
            return [
                self.create_task("sample-backup-a"),
                self.create_task("sample-backup-b"),
            ]

    # ---------------------------------------------------------------- views
    def snapshot(self):
        with self.lock:
            # Nudge the background watcher for an immediate cheap directory
            # poll.  This only sets an event; the response is built from the
            # latest cached verdict and never waits for a check round.
            self.watcher.kick()
            tasks = []
            for t in sorted(self.data["tasks"].values(), key=lambda x: x["created_at"]):
                t = dict(t)
                volume = self.watcher.view(t["id"])
                t["volume"] = volume
                # Back-compat boolean: True only when the latest definitive
                # verdict says the volume is present.  Use the new
                # ``volume.status`` for pending/unknown distinctions.
                t["volume_exists"] = volume["status"] == VOL_PRESENT
                t["volume_status"] = volume["status"]
                t["volume_checked_at"] = volume.get("confirmed_at")
                t["delete_sim_fails"] = t["id"] in self.data["fail_volume"]
                tasks.append(t)
            volume_check = self.watcher.status()
            return {
                "tasks": tasks,
                "old_controller_tasks": [
                    t for t in tasks if t["delete_owner"] == OLD_FINALIZER
                ],
                "handover": self.handover_state(),
                "volume_check": volume_check,
                "events": list(reversed(self.data["events"]))[:30],
                "finalizers": {"old": OLD_FINALIZER, "new": NEW_FINALIZER},
            }
