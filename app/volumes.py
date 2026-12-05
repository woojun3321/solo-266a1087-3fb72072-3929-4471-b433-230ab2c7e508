"""Cached, asynchronous verification of the temporary-volume directory.

The handover page used to call ``os.path.exists`` once per task volume on
every ``/api/state`` request (one syscall per volume, every refresh).  This
module replaces that with a directory-level inventory:

* a background watcher polls the volume directory with a single ``stat`` and
  compares a directory identity signature (device/inode/mtime/ctime);
* only when the directory identity changes, a previous read failed, a fault
  is injected, or an explicit rescan is requested is the directory scanned
  once with :func:`os.scandir` -- the whole inventory comes from that one
  scan, never from per-volume probes;
* every per-volume result carries the last confirmation time and a monotonic
  revision fence: a check round that started before a newer local
  confirmation (task create/delete) can never publish a stale result that
  reverts the optimistic state;
* while a round is unfinished the affected volumes are reported as
  ``pending`` (待确认);
* if the directory cannot be read completely, volumes that could not be
  verified are reported as ``unknown`` (未知) instead of guessing; the task
  list and handover keep working because state reads never block on a round.

The watcher is deliberately framework-free: ``Store`` owns one instance and
registers a ``known_ids_provider`` so a round only publishes results for
tasks the store currently knows.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import errno
import os
import select
import threading
from datetime import datetime, timezone

PRESENT = "present"
ABSENT = "absent"
UNKNOWN = "unknown"
PENDING = "pending"

FAULT_NONE = "none"
FAULT_ERROR = "error"  # whole directory read fails (e.g. EACCES/EIO)
FAULT_PARTIAL = "partial"  # directory iteration is truncated mid-scan

FAULT_MODES = (FAULT_NONE, FAULT_ERROR, FAULT_PARTIAL)

VOLUME_SUFFIX = ".volume"

# inotify masks for direct children of the volume directory.
_IN_ACCESS = 0x00000001
_IN_MODIFY = 0x00000002
_IN_ATTRIB = 0x00000004
_IN_CREATE = 0x00000100
_IN_DELETE = 0x00000200
_IN_MOVED_FROM = 0x00000040
_IN_MOVED_TO = 0x00000080
_IN_WATCH_MASK = (
    _IN_CREATE | _IN_DELETE | _IN_MOVED_FROM | _IN_MOVED_TO | _IN_ATTRIB
)


def now_iso():
    """Seconds-precision UTC timestamp, same shape as ``store.now()``."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def volume_file_name(task_id):
    return f"{task_id}{VOLUME_SUFFIX}"


def task_id_from_volume_name(name):
    if name.endswith(VOLUME_SUFFIX):
        return name[: -len(VOLUME_SUFFIX)]
    return None


class VolumeWatcher:
    """Keeps a cached inventory of one volume directory.

    All public read methods are non-blocking; filesystem checks happen in
    :meth:`tick` / :meth:`run_round`, normally driven by a daemon thread.
    """

    def __init__(self, volume_dir, interval=1.0, known_ids_provider=None, clock=now_iso):
        self.volume_dir = os.path.abspath(volume_dir)
        try:
            self.interval = max(0.05, float(os.environ.get("VOLUME_CHECK_INTERVAL", interval)))
        except (TypeError, ValueError):
            self.interval = float(interval)
        self._provider = known_ids_provider
        self._clock = clock

        self._lock = threading.RLock()       # guards result/status fields
        self._round_lock = threading.Lock()  # serializes check rounds
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._thread = None

        # Event-driven change detection (inotify) with a stat-poll fallback.
        # The wake pipe lets kick()/request_round() interrupt a select() wait.
        self._wake_r = None
        self._wake_w = None
        self._inotify_fd = None
        self._inotify_wd = None
        self._libc = None

        # Monotonic revision: bumped whenever a definitive result is applied
        # (scan publication or a local create confirmation).  A round captures
        # ``base_rev`` and refuses to overwrite entries whose revision moved
        # past it while the round was in flight.
        self._rev = 0
        self.round_seq = 0
        self.current_round = 0
        self.round_active = False
        self.round_started_at = None
        self.last_round_at = None
        self.last_poll_at = None
        self.started_at = self._clock()

        # Identity of the directory represented by ``dir_signature``.  Using
        # (dev, ino, mtime_ns, ctime_ns) catches a directory replacement even
        # when the replacement copy preserves the path and mtime.
        self.dir_signature = None
        self.dir_readable = True
        self.dir_error = None
        self.fault_mode = FAULT_NONE
        self._force_next = False

        # task_id -> view dict (see ``view``)
        self.results = {}
        # file name -> metadata from the last complete/partial scan
        self.inventory = {}

        self.metrics = {
            "dir_stats": 0,          # cheap directory stat() polls
            "dir_scans": 0,          # actual os.scandir attempts/round reads
            "rounds": 0,             # check rounds started
            "cache_hits": 0,         # polls that reused the signature cache
            "per_volume_probes": 0,  # explicit per-file stat/exists calls
            "local_confirms": 0,     # create-time optimistic confirmations
            "late_results_skipped": 0,
            "inotify_events": 0,     # directory change events drained
            "inotify_active": 0,     # 1 when an inotify watch is installed
        }

        # Optional test hook invoked inside a round after pending markers are
        # published and before the directory is read (may block).
        self.round_hook = None

    # ------------------------------------------------------------- lifecycle
    def set_known_ids_provider(self, provider):
        self._provider = provider

    def start(self):
        """Start the background watcher (idempotent).

        Prefers an inotify watch on the volume directory (event-driven, works
        even when directory mtime/ctime metadata is coarse); falls back to the
        stat-signature poll loop when inotify is unavailable.
        """
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop_evt.clear()
        self._wake_evt.clear()
        self._open_wake_pipe()
        self._init_inotify()
        self.metrics["inotify_active"] = 1 if self._inotify_fd is not None else 0
        self._thread = threading.Thread(
            target=self._run_loop, name="volume-dir-watcher", daemon=True
        )
        self._thread.start()
        # Kick immediately so the first round does not wait one interval.
        self.kick()
        return self

    def stop(self, timeout=5.0):
        self._stop_evt.set()
        self.kick()  # interrupt a select()/wait() so the thread exits promptly
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        self._thread = None
        for fd in (self._inotify_fd, self._wake_r, self._wake_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        self._inotify_fd = None
        self._inotify_wd = None
        self._wake_r = None
        self._wake_w = None
        self.metrics["inotify_active"] = 0

    def kick(self):
        """Wake the watcher for an immediate cheap re-check (never blocks)."""
        self._wake_evt.set()
        if self._wake_w is not None:
            try:
                os.write(self._wake_w, b"x")
            except OSError:
                pass

    def _open_wake_pipe(self):
        try:
            r, w = os.pipe()
            os.set_blocking(r, False)
            os.set_blocking(w, False)
            self._wake_r, self._wake_w = r, w
        except OSError:
            self._wake_r = self._wake_w = None

    def _drain_wake_pipe(self):
        if self._wake_r is None:
            return
        try:
            while os.read(self._wake_r, 4096):
                pass
        except (BlockingIOError, OSError):
            pass

    def _init_inotify(self):
        """Install an inotify watch; leave ``_inotify_fd=None`` on failure."""
        try:
            libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
            flags = os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
            fd = libc.inotify_init1(flags)
            if fd < 0:
                return
            wd = libc.inotify_add_watch(
                fd, os.fsencode(self.volume_dir), _IN_WATCH_MASK
            )
            if wd < 0:
                os.close(fd)
                return
            self._libc = libc
            self._inotify_fd = fd
            self._inotify_wd = wd
        except Exception:
            self._inotify_fd = None

    def _rearm_inotify(self):
        """Re-watch the current directory inode after a directory replacement."""
        if self._inotify_fd is None or self._libc is None:
            return
        try:
            new_wd = self._libc.inotify_add_watch(
                self._inotify_fd, os.fsencode(self.volume_dir), _IN_WATCH_MASK
            )
            if new_wd >= 0:
                if self._inotify_wd is not None and new_wd != self._inotify_wd:
                    self._libc.inotify_rm_watch(self._inotify_fd, self._inotify_wd)
                self._inotify_wd = new_wd
        except Exception:
            pass

    def _drain_inotify(self):
        """Drain all pending inotify events; return True if any were read."""
        if self._inotify_fd is None:
            return False
        got = False
        while True:
            try:
                data = os.read(self._inotify_fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                break
            if not data:
                break
            got = True
            self.metrics["inotify_events"] += 1
        return got

    def request_round(self, reason="api-rescan"):
        """Ask for a full re-confirmation on the next tick (async)."""
        with self._lock:
            self._force_next = True
        self.kick()
        return reason

    def set_fault_mode(self, mode):
        if mode not in FAULT_MODES:
            raise ValueError(f"unknown volume directory fault mode: {mode!r}")
        with self._lock:
            self.fault_mode = mode
            # Any fault change must be observed now; clearing the fault forces
            # a re-confirmation against the current directory even when the
            # path and mtime/signature are unchanged.
            self._force_next = True
        self.kick()
        return mode

    def set_round_hook(self, hook):
        self.round_hook = hook

    # ------------------------------------------------------------- reads
    def known_ids(self):
        if self._provider is not None:
            try:
                ids = self._provider()
            except Exception:  # pragma: no cover - provider is store-backed
                ids = ()
            return list(ids or [])
        return list(self.results.keys())

    def view(self, task_id):
        """Non-blocking per-task volume view for ``/api/state``."""
        with self._lock:
            entry = self.results.get(task_id)
            if entry is None:
                return {
                    "task_id": task_id,
                    "status": PENDING,
                    "confirmed_at": None,
                    "checked_at": None,
                    "round": self.current_round or None,
                    "source": "initial",
                    "detail": "首轮卷目录确认尚未完成",
                }
            return {k: v for k, v in entry.items() if k != "rev"}

    def status(self):
        """Non-blocking watcher/directory summary for the page/API."""
        with self._lock:
            confirmed_times = [
                e.get("confirmed_at")
                for e in self.results.values()
                if e.get("confirmed_at")
            ]
            return {
                "path": self.volume_dir,
                "readable": self.dir_readable,
                "checking": self.round_active,
                "round": self.current_round,
                "round_started_at": self.round_started_at,
                "last_round_at": self.last_round_at,
                "last_poll_at": self.last_poll_at,
                "started_at": self.started_at,
                "last_error": self.dir_error,
                "fault_mode": self.fault_mode,
                "interval_seconds": self.interval,
                "signature": list(self.dir_signature) if self.dir_signature else None,
                "inventory_entries": len(self.inventory),
                "pending_tasks": sum(1 for e in self.results.values() if e.get("status") == PENDING),
                "last_confirmed_at": max(confirmed_times) if confirmed_times else None,
                "metrics": dict(self.metrics),
            }

    # ------------------------------------------------------- local mutations
    def note_local_present(self, task_id, detail="volume file created"):
        """Record an authoritative create-time confirmation (write succeeded)."""
        ts = self._clock()
        with self._lock:
            self._rev += 1
            self.metrics["local_confirms"] += 1
            self.results[task_id] = {
                "task_id": task_id,
                "status": PRESENT,
                "confirmed_at": ts,
                "checked_at": ts,
                "round": self.current_round,
                "source": "local",
                "detail": detail,
                "rev": self._rev,
            }

    def forget(self, task_id):
        """Drop a task that was deleted from the store."""
        with self._lock:
            self.results.pop(task_id, None)

    def reset_cache(self):
        """Clear all cached verdicts (demo reset) and force a fresh round."""
        with self._lock:
            self.results.clear()
            self.inventory.clear()
            self.dir_signature = None
            self.dir_readable = True
            self.dir_error = None
            self.fault_mode = FAULT_NONE
            self._force_next = True
        self.kick()

    # ------------------------------------------------------------- loop
    def _run_loop(self):
        if self._inotify_fd is not None:
            self._run_loop_inotify()
        else:
            self._run_loop_poll()

    def _run_loop_poll(self):
        """Fallback loop: wake event + periodic cheap stat poll."""
        while not self._stop_evt.is_set():
            # Wait first: a kick during a tick makes the next wait return at
            # once; the initial kick from start() triggers the first round.
            self._wake_evt.wait(self.interval)
            self._wake_evt.clear()
            if self._stop_evt.is_set():
                break
            self._safe_tick()

    def _run_loop_inotify(self):
        """Event-driven loop: inotify wakes immediate rounds; the stat tick
        remains as a safety net and re-arms the watch after directory swaps."""
        watch_fds = [self._inotify_fd]
        if self._wake_r is not None:
            watch_fds.append(self._wake_r)
        while not self._stop_evt.is_set():
            try:
                ready, _, _ = select.select(watch_fds, [], [], self.interval)
            except OSError:
                ready = []
            if self._stop_evt.is_set():
                break

            event_seen = False
            wake_seen = False
            for fd in ready:
                if fd == self._inotify_fd:
                    if self._drain_inotify():
                        event_seen = True
                elif fd == self._wake_r:
                    self._drain_wake_pipe()
                    wake_seen = True

            if event_seen:
                # Kernel-reported directory change: re-confirm now, without
                # waiting for the stat signature or the poll interval.
                self._safe_run_round("inotify")
            if wake_seen or not ready:
                # Explicit kick/force/fault change, or the periodic safety
                # poll timeout.
                self._safe_tick()

    def _safe_tick(self):
        try:
            self.tick()
        except Exception as exc:  # never let the watcher thread die
            self._record_watch_error(exc)

    def _safe_run_round(self, reason):
        try:
            self.run_round(reason=reason)
        except Exception as exc:  # never let the watcher thread die
            self._record_watch_error(exc)

    def _record_watch_error(self, exc):
        with self._lock:
            self.dir_readable = False
            self.dir_error = f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------- poll
    def tick(self):
        """One cheap poll: stat the directory; scan only when needed."""
        with self._lock:
            force = self._force_next
            self._force_next = False
            fault = self.fault_mode
        self.metrics["dir_stats"] += 1
        self.last_poll_at = self._clock()

        try:
            st = os.stat(self.volume_dir)
        except OSError as exc:
            # Directory missing/un-stat-able: a round records the failure and
            # labels every known volume unknown.
            self.run_round(reason="directory-stat-failed")
            return

        signature = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)
        if (
            self._inotify_fd is not None
            and self.dir_signature is not None
            and self.dir_signature[1] != signature[1]
        ):
            # The path now points at a different directory inode (the volume
            # directory was replaced); move the inotify watch onto it.
            self._rearm_inotify()
        with self._lock:
            unchanged = (
                not force
                and fault == FAULT_NONE
                and self.dir_readable
                and self.dir_signature == signature
            )
        if unchanged:
            # Fast path: directory identity unchanged -> reuse the inventory
            # and per-volume confirmations.  No scandir, no per-volume stat.
            self.metrics["cache_hits"] += 1
            return

        reason = "forced" if force else "directory-changed"
        if fault != FAULT_NONE:
            reason = f"fault-{fault}"
        if self.dir_signature is None:
            reason = "startup"
        self.run_round(reason=reason)

    # ------------------------------------------------------------- round
    def run_round(self, reason="poll"):
        """Execute one full confirmation round (serialized, blocking).

        Called by the background loop or directly by tests/drivers.  The
        HTTP layer never calls this synchronously from a request handler.
        """
        with self._round_lock:
            return self._run_round(reason)

    def _run_round(self, reason):
        round_no = self.round_seq + 1
        self.round_seq = round_no
        started_at = self._clock()

        with self._lock:
            # Capture the fence revision before fetching task ids; the id
            # provider takes the store lock and may wait for a create/delete
            # in progress, but the revision fence must cover that mutation.
            base_rev = self._rev
            self.current_round = round_no
            self.round_active = True
            self.round_started_at = started_at
            self.metrics["rounds"] += 1

        # Fetch known ids without holding the watcher lock (the provider takes
        # the store lock; holding the watcher lock here would invert the
        # store->watcher lock order used by create/delete).
        ids = self.known_ids()

        with self._lock:
            # Everything in this round starts as 待确认; the previous definitive
            # confirmation (status/time/source) is retained for display and for
            # the weak-read publication rule.
            for task_id in ids:
                old = self.results.get(task_id)
                self.results[task_id] = {
                    "task_id": task_id,
                    "status": PENDING,
                    "confirmed_at": old.get("confirmed_at") if old else None,
                    "checked_at": started_at,
                    "round": round_no,
                    "source": old.get("source", "check") if old else "initial",
                    "detail": "本轮卷目录检查尚未完成",
                    "rev": old.get("rev", 0) if old else 0,
                }

        try:
            hook = self.round_hook
            if hook is not None:
                hook(round_no)

            entries, read_error, dir_stat = self._read_directory()
            current_ids = set(self.known_ids())
            self._publish(
                ids=ids,
                current_ids=current_ids,
                entries=entries,
                read_error=read_error,
                dir_stat=dir_stat,
                round_no=round_no,
                base_rev=base_rev,
                reason=reason,
            )
        except Exception as exc:  # defensive: a round must not kill the loop
            self._record_watch_error(exc)
        finally:
            with self._lock:
                self.round_active = False
                self.last_round_at = self._clock()
        return self.status()

    def _read_directory(self):
        """One directory scan.

        Returns ``(entries, error, dir_stat)`` where ``entries`` maps file
        name -> metadata for every entry enumerated before the read ended.
        A simulated/real failure is returned as ``error``; a partial scan
        returns the entries gathered so far together with the error.
        """
        with self._lock:
            mode = self.fault_mode
        self.metrics["dir_scans"] += 1

        dir_stat = None
        try:
            dir_stat = os.stat(self.volume_dir)
        except OSError:
            dir_stat = None

        entries = {}
        try:
            if mode == FAULT_ERROR:
                raise PermissionError(
                    errno.EACCES, "simulated volume directory read failure"
                )
            with os.scandir(self.volume_dir) as iterator:
                for index, entry in enumerate(iterator):
                    if mode == FAULT_PARTIAL and index >= 2:
                        raise OSError(errno.EIO, "simulated truncated directory read")
                    try:
                        st = entry.stat(follow_symlinks=False)
                        meta = {
                            "ino": st.st_ino,
                            "mtime_ns": st.st_mtime_ns,
                            "size": st.st_size,
                            "stat_error": False,
                        }
                    except OSError:
                        # The name was enumerated but its inode cannot be
                        # inspected: the volume is not fully verifiable.
                        meta = {
                            "ino": None,
                            "mtime_ns": None,
                            "size": None,
                            "stat_error": True,
                        }
                    entries[entry.name] = meta
            return entries, None, dir_stat
        except OSError as exc:
            return entries, exc, dir_stat

    def _publish(self, ids, current_ids, entries, read_error, dir_stat,
                round_no, base_rev, reason):
        ts = self._clock()
        with self._lock:
            if read_error is None:
                self.dir_readable = True
                self.dir_error = None
            else:
                self.dir_readable = False
                self.dir_error = f"{type(read_error).__name__}: {read_error}"
            if dir_stat is not None:
                self.dir_signature = (
                    dir_stat.st_dev,
                    dir_stat.st_ino,
                    dir_stat.st_mtime_ns,
                    dir_stat.st_ctime_ns,
                )
            self.inventory = dict(entries)

            for task_id in ids:
                if task_id not in current_ids:
                    # Task was deleted while the round was running; the store
                    # no longer lists it and its list row is already gone.
                    self.results.pop(task_id, None)
                    continue

                existing = self.results.get(task_id)
                # Fencing: while this round was in flight a successful local
                # create/write may have replaced the round's pending marker
                # with a fresh definitive ``local`` confirmation (note that the
                # id snapshot is taken through the store lock, so a create can
                # land inside the round's id set).  The round's scan result
                # must not revert that newer state; the replacement entry is
                # already the correct answer, so just leave it.  A pending
                # marker owned by this very round is published normally below.
                if (
                    existing is not None
                    and existing.get("status") != PENDING
                    and existing.get("source") == "local"
                    and existing.get("round") == round_no
                ):
                    self.metrics["late_results_skipped"] += 1
                    continue

                file_name = volume_file_name(task_id)
                meta = entries.get(file_name)
                retained_local = False

                if read_error is None:
                    if meta is None:
                        status = ABSENT
                        detail = "目录扫描完成，未发现该任务卷文件"
                    elif meta.get("stat_error"):
                        status = UNKNOWN
                        detail = "卷条目存在但元数据读取失败，无法核实"
                    else:
                        status = PRESENT
                        detail = f"目录扫描确认存在（第 {round_no} 轮，{reason}）"
                else:
                    # Read did not complete.  A volume is only confirmed when
                    # its own entry was safely enumerated; everything else
                    # is unknown rather than guessed absent/present.
                    if meta is not None and not meta.get("stat_error"):
                        status = PRESENT
                        detail = f"部分目录读取中已确认存在（第 {round_no} 轮）"
                    elif meta is not None and meta.get("stat_error"):
                        status = UNKNOWN
                        detail = "卷条目元数据读取失败，无法核实"
                    elif existing is not None and existing.get("source") == "local" and existing.get("confirmed_at"):
                        # The store just created/wrote this volume successfully
                        # (an authoritative local confirmation) and no scan
                        # has ever contradicted it.  An incomplete directory
                        # read must not flip a freshly created volume to 未知.
                        status = PRESENT
                        retained_local = True
                        detail = "创建写入已确认；目录读取不完整，暂保留新建确认"
                    else:
                        status = UNKNOWN
                        detail = f"卷目录读取不完整（{self.dir_error}），该卷无法核实"

                self._rev += 1
                self.results[task_id] = {
                    "task_id": task_id,
                    "status": status,
                    "confirmed_at": existing.get("confirmed_at") if retained_local and existing else ts,
                    "checked_at": ts,
                    "round": round_no,
                    "source": "local" if retained_local else "scan",
                    "detail": detail,
                    "rev": self._rev,
                }
