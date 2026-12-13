"""Watch a torrent (magnet link) while it downloads, with libtorrent.

A film becomes one Movie Night movie: only its biggest video file is fetched. A season pack (several
episode files) becomes one entry per episode: only the episode being watched is fetched, plus the
next one in the background so the TV can go straight on; the others wait until someone picks them.
Pieces a reader (the TV, ffmpeg) is waiting for get deadlines so peers send them first; otherwise
pieces arrive roughly in order, so playback can start after a few MB.
On a phone hotspot every MB is mobile data: upload is capped, a torrent pauses (no sharing) while
nothing of it is wanted, and it is removed once everything in it has arrived.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from pathlib import Path

import libtorrent as lt

log = logging.getLogger("movienight.torrent")

VIDEO_EXT = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".flv")
BOOTSTRAP = "router.bittorrent.com:6881,dht.transmissionbt.com:6881,router.utorrent.com:6881,dht.libtorrent.org:25401"
EXTRA_TRACKERS = ["udp://tracker.opentrackr.org:1337/announce", "udp://open.stealth.si:80/announce",
                  "udp://tracker.torrent.eu.org:451/announce", "udp://explodie.org:6969/announce"]
TOP, LOW, SKIP = 4, 1, 0   # file priorities: being watched, next in line, not now


def uid_for(info_hash: str) -> str:
    return hashlib.sha1(f"bt:{info_hash.lower()}".encode()).hexdigest()[:16]


def item_uid(info_hash: str, index: int) -> str:
    """The movie id of one episode file of a season pack (a film keeps the torrent's own id)."""
    return hashlib.sha1(f"bt:{info_hash.lower()}:{index}".encode()).hexdigest()[:16]


def _best_hash(hashes) -> str:
    v1 = hashes.v1
    return str(v1) if not v1.is_all_zeros() else str(hashes.v2)


def parse_magnet(text: str):
    text = (text or "").strip()
    if not text.lower().startswith("magnet:?") or not re.search(r"xt=urn:bt(ih|mh):", text, re.I):
        raise ValueError("That isn't a magnet link (it should start with magnet:?xt=urn:btih:)")
    params = lt.parse_magnet_uri(text)
    return params, _best_hash(params.info_hashes), params.name or ""


def safe_rel(rel: str) -> bool:
    return bool(rel) and not rel.startswith(("/", "\\")) and ".." not in re.split(r"[\\/]", rel)


class Item:
    """One video file of a torrent: the film, or one episode of a season pack."""

    def __init__(self, job: "Job", index: int, rel: str, size: int, offset: int, piece_len: int, mid: str,
                 info: dict | None):
        self.job, self.index, self.rel, self.size, self.offset, self.mid = job, index, rel, size, offset, mid
        self.info = info or {}          # what the hooks know about it (series, season, episode…)
        self.piece_len = piece_len
        self.first_piece = offset // piece_len
        self.last_piece = (offset + max(size, 1) - 1) // piece_len
        self.prio = SKIP                # file priority last set
        self.wanted_at = 0.0
        self.ready = False              # its bytes are being reported (only once it's wanted: see _mark_ready)
        self.done = False
        self.last_wanted = None         # where a reader last asked

    @property
    def path(self) -> Path:
        return self.job.save / self.rel


class Job:
    def __init__(self, uid: str, info_hash: str, magnet: str, name: str, save: Path):
        self.uid, self.info_hash, self.magnet, self.name, self.save = uid, info_hash, magnet, name, save
        self.handle = None
        self.items: list[Item] = []     # in watching order
        self.focus: str | None = None   # the item being watched (its movie id)
        self.state = "metadata"         # metadata -> downloading -> done | error
        self.paused = False
        self.error = None
        self.started = time.time()
        self.final: dict | None = None  # last status, kept after the torrent stops


class Engine:
    """hooks:
        pick_files(job, files) -> [(index, info)]   video files to offer, in watching order (optional;
                                                      files are [(index, rel, size)]; default: the biggest)
        on_metadata(job, items)                     the files are known (items that are complete have .done)
        on_ready(job, item, have_ranges)            an item is being fetched; the ranges it already has
        on_pieces(job, item, start, end)            bytes [start, end) of an item arrived
        on_item_done(job, item)                     all of an item is here
        on_error(job, message)
    """

    def __init__(self, state_dir: Path, movies_dir: Path, hooks, upload_kbps: int = 48, keep_sharing: bool = False):
        self.state_dir, self.movies_dir, self.hooks = state_dir, movies_dir, hooks
        self.keep_sharing = keep_sharing
        state_dir.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, Job] = {}
        self.items: dict[str, Item] = {}   # movie id -> item
        self.lock = threading.RLock()
        cat = lt.alert.category_t
        self.ses = lt.session({
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
            "enable_dht": True, "enable_lsd": True, "enable_upnp": False, "enable_natpmp": False,
            "dht_bootstrap_nodes": BOOTSTRAP,
            "upload_rate_limit": max(1, upload_kbps) * 1024,
            "announce_to_all_trackers": True, "announce_to_all_tiers": True,
            "request_queue_time": 2,   # short request queues: a jump on the TV isn't stuck behind old requests
            "user_agent": "MovieNight/1.6",
            "alert_mask": (cat.error_notification | cat.status_notification | cat.storage_notification
                           | cat.piece_progress_notification | cat.file_progress_notification),
        })
        threading.Thread(target=self._alert_loop, daemon=True, name="torrent-alerts").start()
        threading.Thread(target=self._keep_loop, daemon=True, name="torrent-keep").start()

    # ---------------------------------------------------------------- adding
    def add(self, magnet: str) -> Job:
        params, ih, dn = parse_magnet(magnet)
        uid = uid_for(ih)
        with self.lock:
            job = self.jobs.get(uid)
            if job and job.state != "error":
                return job
            save = self.movies_dir / uid / "torrent"
            save.mkdir(parents=True, exist_ok=True)
            job = Job(uid, ih, magnet.strip(), dn, save)
            self.jobs[uid] = job
            self._start(job, params)
            self._save_jobs()
        log.info("torrent added: %s (%s)", dn or ih, uid)
        return job

    def _start(self, job: Job, params):
        params.save_path = str(job.save)
        params.trackers = list(params.trackers) + [t for t in EXTRA_TRACKERS if t not in params.trackers]
        params.flags |= lt.torrent_flags.sequential_download
        params.flags &= ~lt.torrent_flags.auto_managed   # never queued behind another torrent
        params.flags &= ~lt.torrent_flags.paused
        job.handle = self.ses.add_torrent(params)

    def restore(self):
        """After a restart: pick up torrents that hadn't finished (from their saved resume data)."""
        try:
            saved = json.loads((self.state_dir / "jobs.json").read_text())
        except Exception:  # noqa: BLE001
            saved = {}
        for uid, j in saved.items():
            if j.get("done"):
                continue
            try:
                resume = self.state_dir / f"{j['info_hash']}.fastresume"
                from_link = parse_magnet(j["magnet"])[0]
                params = lt.read_resume_data(resume.read_bytes()) if resume.exists() else from_link
                if params is not from_link:  # saved state doesn't keep the link's own peers (x.pe=) and trackers
                    params.peers = list(params.peers) + [x for x in from_link.peers if x not in params.peers]
                    params.trackers = list(params.trackers) + [t for t in from_link.trackers if t not in params.trackers]
                job = Job(uid, j["info_hash"], j["magnet"], j.get("name", ""), self.movies_dir / uid / "torrent")
                job.focus = j.get("focus")
                with self.lock:
                    self.jobs[uid] = job
                    self._start(job, params)
                log.info("torrent resumed: %s", job.name or uid)
            except Exception as e:  # noqa: BLE001
                log.warning("could not resume torrent %s: %s", uid, e)

    def _save_jobs(self):
        data = {u: {"info_hash": j.info_hash, "magnet": j.magnet, "name": j.name, "done": j.state == "done",
                    "focus": j.focus}
                for u, j in self.jobs.items() if j.state != "error"}
        tmp = self.state_dir / "jobs.json.tmp"
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(self.state_dir / "jobs.json")

    # ---------------------------------------------------------------- what to fetch
    def focus(self, mid: str) -> bool:
        """Someone picked this item to watch: fetch it first and the next one after it, nothing else."""
        with self.lock:
            it = self.items.get(mid)
            if not it or it.job.state != "downloading":
                return False
            if it.job.focus != mid:
                it.job.focus = mid
                self._save_jobs()
            self._apply(it.job)
            return True

    def _apply(self, job: Job):
        """File priorities from the focus: the watched item TOP; the next one LOW, TOP once the watched one
        is here; everything else SKIP, complete items too (their bytes stay; nothing is fetched again).
        Pause while nothing is left to fetch."""
        with self.lock:
            if job.state != "downloading" or not job.items:
                return
            order = job.items
            k = next((i for i, it in enumerate(order) if it.mid == job.focus), 0)
            want = {order[k].mid: TOP}
            if k + 1 < len(order):
                want[order[k + 1].mid] = TOP if order[k].done else LOW
            try:
                prios = [SKIP] * job.handle.torrent_file().num_files()
            except RuntimeError:
                return
            newly = []
            for it in order:
                p = SKIP if it.done else want.get(it.mid, SKIP)
                if p > SKIP and it.prio == SKIP and not it.done:
                    newly.append(it)
                    it.wanted_at = time.time()
                it.prio = p
                prios[it.index] = p
            try:
                job.handle.prioritize_files(prios)
                for it in newly:
                    it.path.parent.mkdir(parents=True, exist_ok=True)
                    it.path.touch(exist_ok=True)  # so a reader can open it before the first piece lands
                    self._deadlines(it, 0, 3 << 20)                                  # the start
                    self._deadlines(it, max(0, it.size - (2 << 20)), 2 << 20)       # MP4 index / MKV cues
                    it.last_wanted = 0
                busy = any(it.prio > SKIP and not it.done for it in order)
                if busy and job.paused:
                    job.handle.resume()
                    job.paused = False
                    log.info("torrent %s: fetching again", job.name)
                elif not busy and not job.paused and not self.keep_sharing:
                    job.handle.pause()
                    job.paused = True
                    log.info("torrent %s: nothing more wanted now; paused (no sharing)", job.name)
                job.handle.save_resume_data(lt.torrent_handle.save_info_dict)  # what's here now, for a restart
            except RuntimeError:
                pass  # handle went away (removed)

    def mark_complete(self, mid: str):
        """Movie Night already has all of this item: libtorrent's saved state was older than the file."""
        with self.lock:
            it = self.items.get(mid)
            if it and not it.done:
                it.done = it.ready = True

    def prioritize(self, mid: str, offset: int, length: int = 12 << 20):
        """A reader waits at `offset` of an item: ask peers for the next `length` bytes first."""
        with self.lock:
            it = self.items.get(mid)
            if not it or it.job.state != "downloading" or it.done:
                return
            if it.prio == SKIP:  # someone is watching an episode that wasn't being fetched
                it.job.focus = mid
                self._apply(it.job)
            a, b = max(0, offset), min(it.size, offset + length)
            if b <= a:
                return
            try:
                # A jump (not the next part): drop the old urgent pieces so this one comes first.
                if it.last_wanted is not None and abs(offset - it.last_wanted) > (32 << 20):
                    it.job.handle.clear_piece_deadlines()
                it.last_wanted = offset
                self._deadlines(it, a, b - a)
            except RuntimeError:
                pass

    def _deadlines(self, it: Item, start: int, length: int):
        p0 = (it.offset + start) // it.piece_len
        p1 = (it.offset + min(it.size, start + length) - 1) // it.piece_len
        h = it.job.handle
        for i, p in enumerate(range(p0, p1 + 1)):
            if not h.have_piece(p):
                h.set_piece_deadline(p, 150 * i)

    def _piece_range(self, it: Item, p: int, ti) -> tuple[int, int]:
        start = p * it.piece_len - it.offset
        return max(0, start), min(it.size, start + ti.piece_size(p))

    def have_ranges(self, it: Item) -> list:
        h = it.job.handle
        ti = h.torrent_file()
        out = []
        for p in range(it.first_piece, it.last_piece + 1):
            if h.have_piece(p):
                a, b = self._piece_range(it, p, ti)
                if out and out[-1][1] >= a:
                    out[-1][1] = max(out[-1][1], b)
                else:
                    out.append([a, b])
        return out

    def _mark_ready(self, job: Job):
        """Wanted items start reporting their bytes once libtorrent has applied the new priorities: until
        then the part of a piece shared with the previous file may still sit in libtorrent's part file.
        (The hook runs outside the lock: a reader holds its file's lock while it asks for bytes here.)"""
        with self.lock:
            todo = [it for it in job.items if it.prio > SKIP and not it.ready and not it.done]
            for it in todo:
                it.ready = True
        for it in todo:
            try:
                have = self.have_ranges(it)
            except RuntimeError:
                continue
            self.hooks.on_ready(job, it, have)

    # ---------------------------------------------------------------- events
    def _job_for(self, handle) -> Job | None:
        try:
            return self.jobs.get(uid_for(_best_hash(handle.info_hashes())))
        except Exception:  # noqa: BLE001
            return None

    def _alert_loop(self):
        while True:
            self.ses.wait_for_alert(1000)
            for a in self.ses.pop_alerts():
                try:
                    self._on_alert(a)
                except Exception:  # noqa: BLE001
                    log.exception("torrent alert %s", type(a).__name__)

    def _on_alert(self, a):
        handle = getattr(a, "handle", None)
        job = self._job_for(handle) if handle is not None else None
        if job is None:
            return
        if job.handle is None:  # the alert can beat add() storing the handle
            job.handle = handle
        if isinstance(a, (lt.metadata_received_alert, lt.add_torrent_alert)):
            if not job.items and job.state == "metadata" and job.handle.status().has_metadata:
                self._got_metadata(job)
        elif isinstance(a, lt.piece_finished_alert):
            ti = None
            for it in job.items:
                if it.ready and not it.done and it.first_piece <= a.piece_index <= it.last_piece:
                    ti = ti or job.handle.torrent_file()
                    s, e = self._piece_range(it, a.piece_index, ti)
                    self.hooks.on_pieces(job, it, s, e)
        elif isinstance(a, lt.file_prio_alert):
            self._mark_ready(job)
        elif isinstance(a, lt.file_completed_alert):
            it = next((x for x in job.items if x.index == a.index), None)
            if it:
                self._item_done(job, it)
        elif isinstance(a, lt.save_resume_data_alert):
            (self.state_dir / f"{job.info_hash}.fastresume").write_bytes(lt.write_resume_data_buf(a.params))
        elif isinstance(a, (lt.torrent_error_alert, lt.file_error_alert)):
            job.error = a.message()
            log.warning("torrent %s: %s", job.name, job.error)
            if job.state in ("metadata", "downloading") and isinstance(a, lt.torrent_error_alert):
                job.state = "error"
                self.hooks.on_error(job, f"Torrent problem: {job.error}")

    def _got_metadata(self, job: Job):
        ti = job.handle.torrent_file()
        fs = ti.files()
        files = [(i, fs.file_path(i), fs.file_size(i)) for i in range(fs.num_files())
                 if fs.file_path(i).lower().endswith(VIDEO_EXT)]
        unsafe = [f for f in files if not safe_rel(f[1])]
        files = [f for f in files if safe_rel(f[1]) and f[2] > 0]
        if not files:
            job.state = "error"
            job.error = "Unsafe file name in this torrent" if unsafe else "There is no video file in this torrent"
            job.handle.pause()
            self.hooks.on_error(job, job.error)
            return
        job.name = job.name or ti.name()
        picks = None
        if hasattr(self.hooks, "pick_files"):
            try:
                picks = self.hooks.pick_files(job, files)
            except Exception:  # noqa: BLE001
                log.exception("choosing the files of %s", job.name)
        by_index = {f[0]: f for f in files}
        picks = [(i, info) for i, info in (picks or []) if i in by_index] or [(max(files, key=lambda f: f[2])[0], {})]
        progress = job.handle.file_progress()
        with self.lock:
            job.items = []
            for index, info in picks:
                _, rel, size = by_index[index]
                mid = job.uid if len(picks) == 1 else item_uid(job.info_hash, index)
                it = Item(job, index, rel, size, fs.file_offset(index), ti.piece_length(), mid, info)
                it.done = it.ready = progress[index] >= size
                job.items.append(it)
                self.items[mid] = it
            if job.focus not in {it.mid for it in job.items}:
                job.focus = next((it.mid for it in job.items if not it.done), job.items[0].mid)
            job.state = "downloading"
        if len(job.items) == 1:
            log.info("torrent %s: playing %s (%.0f MB, pieces of %d KB)", job.name, job.items[0].rel,
                     job.items[0].size / 1e6, ti.piece_length() // 1024)
        else:
            log.info("torrent %s: %d episodes (%.1f GB); fetching only the one being watched and the next",
                     job.name, len(job.items), sum(it.size for it in job.items) / 1e9)
        self.hooks.on_metadata(job, job.items)
        if all(it.done for it in job.items):
            self._finish(job)
            return
        self._apply(job)
        try:
            job.handle.save_resume_data(lt.torrent_handle.save_info_dict)
        except RuntimeError:
            pass
        with self.lock:
            self._save_jobs()

    def _item_done(self, job: Job, it: Item):
        with self.lock:
            if it.done:
                return
            it.done = it.ready = True
        log.info("torrent %s: %s complete", job.name, it.rel)
        self.hooks.on_item_done(job, it)
        if all(x.done for x in job.items):
            self._finish(job)
        else:
            self._apply(job)  # the next episode moves up

    def _finish(self, job: Job):
        if job.state == "done":
            return
        job.final = self.status(job.uid)
        job.state = "done"
        with self.lock:
            self._save_jobs()
        if not self.keep_sharing:  # save mobile data: stop sharing; the files stay where they are
            try:
                self.ses.remove_torrent(job.handle)
            except Exception:  # noqa: BLE001
                pass
        log.info("torrent %s: complete", job.name)

    def _keep_loop(self):
        n = 0
        while True:
            time.sleep(2)
            n += 1
            for job in list(self.jobs.values()):
                if job.state != "downloading":
                    continue
                try:
                    if n % 15 == 0 and not job.paused:
                        job.handle.save_resume_data(lt.torrent_handle.save_info_dict)
                    # no file_prio_alert after a few seconds: libtorrent is done with the priorities anyway
                    if any(it.prio > SKIP and not it.ready and time.time() - it.wanted_at > 4 for it in job.items):
                        self._mark_ready(job)
                    # a missed file_completed alert: finish anyway once every byte is here
                    if n % 5 == 0:
                        wanted = [it for it in job.items if it.prio > SKIP and not it.done]
                        if wanted and any(job.handle.have_piece(it.last_piece) for it in wanted):
                            progress = job.handle.file_progress()
                            for it in wanted:
                                if progress[it.index] >= it.size:
                                    self._item_done(job, it)
                except RuntimeError:
                    pass

    # ---------------------------------------------------------------- reporting / removing
    def status(self, uid: str) -> dict | None:
        job = self.jobs.get(uid)
        if not job:
            return None
        if job.state == "done" and job.final:
            return dict(job.final, state="done", progress=1.0)
        try:
            st = job.handle.status()
            progress = job.handle.file_progress() if job.items else []
        except RuntimeError:
            return {"uid": uid, "state": job.state, "name": job.name, "error": job.error}
        focus = self.items.get(job.focus or "") or (job.items[0] if job.items else None)
        got = progress[focus.index] if focus else 0
        size = focus.size if focus else 0
        items = [{"mid": it.mid, "rel": it.rel, "size": it.size, "received": progress[it.index], "done": it.done,
                  "wanted": it.prio > SKIP, "info": it.info} for it in job.items] if len(job.items) > 1 else []
        return {"uid": uid, "state": job.state, "name": job.name or st.name, "error": job.error,
                "peers": st.num_peers, "seeds": st.num_seeds, "down": st.download_payload_rate,
                "up": st.upload_payload_rate, "size": size, "received": got,
                "progress": (got / size) if size else 0.0, "has_metadata": st.has_metadata, "paused": job.paused,
                "dht_nodes": self.ses.status().dht_nodes, "since": job.started, "focus": job.focus, "items": items}

    def item_status(self, mid: str) -> dict | None:
        """How the torrent behind one item is doing (speed and peers are the whole torrent's)."""
        it = self.items.get(mid)
        if not it:
            return None
        job = it.job
        if it.done or job.state == "done":
            return {"state": "done", "down": 0, "peers": 0, "seeds": 0, "wanted": True}
        try:
            st = job.handle.status()
        except RuntimeError:
            return {"state": job.state, "down": 0, "peers": 0, "seeds": 0, "wanted": False}
        wanted = it.prio > SKIP and not job.paused
        return {"state": job.state if wanted else "waiting", "down": st.download_payload_rate if wanted else 0,
                "peers": st.num_peers, "seeds": st.num_seeds, "wanted": wanted}

    def job_of(self, mid: str) -> Job | None:
        it = self.items.get(mid)
        return it.job if it else self.jobs.get(mid)

    def drop(self, mid: str):
        """An episode was deleted: stop fetching it. (Its bytes go when the whole torrent does; deleting a
        file libtorrent believes it has would break the torrent for the other episodes.)"""
        with self.lock:
            it = self.items.pop(mid, None)
            if not it:
                return
            job = it.job
            job.items = [x for x in job.items if x is not it]
            if not job.items:
                self.remove(job.uid, delete_files=True)
                return
            if job.focus == mid:
                job.focus = next((x.mid for x in job.items if not x.done), job.items[0].mid)
            self._save_jobs()
        self._apply(job)

    def remove(self, uid: str, delete_files: bool = True):
        with self.lock:
            job = self.jobs.pop(uid, None)
            if job is None:
                return
            for it in job.items:
                self.items.pop(it.mid, None)
            try:
                self.ses.remove_torrent(job.handle, lt.session.delete_files if delete_files else 0)
            except Exception:  # noqa: BLE001
                pass
            (self.state_dir / f"{job.info_hash}.fastresume").unlink(missing_ok=True)
            self._save_jobs()
        if delete_files:  # libtorrent deletes in the background; tidy the empty folders it leaves
            def tidy(folder=self.movies_dir / uid):
                if folder.exists() and not (folder / "meta.json").exists():
                    import shutil
                    shutil.rmtree(folder, ignore_errors=True)
            threading.Timer(5.0, tidy).start()


def network_check(timeout: float = 5.0) -> tuple[bool, str]:
    """Can this network reach the torrent world (DHT bootstrap nodes and a tracker)?"""
    import os
    import random
    import socket
    import struct
    ok_dht = ok_tr = 0
    for host, port in [("router.bittorrent.com", 6881), ("dht.transmissionbt.com", 6881), ("dht.libtorrent.org", 25401)]:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(timeout)
            s.sendto(b"d1:ad2:id20:" + os.urandom(20) + b"e1:q4:ping1:t2:aa1:y1:qe", (socket.gethostbyname(host), port))
            ok_dht += b"1:r" in s.recvfrom(1500)[0]
        except Exception:  # noqa: BLE001
            pass
    for host, port in [("tracker.opentrackr.org", 1337), ("open.stealth.si", 80)]:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(timeout)
            tid = random.getrandbits(32)
            s.sendto(struct.pack(">QII", 0x41727101980, 0, tid), (socket.gethostbyname(host), port))
            ok_tr += struct.unpack(">II", s.recvfrom(64)[0][:8]) == (0, tid)
        except Exception:  # noqa: BLE001
            pass
    return ok_dht > 0, f"{ok_dht}/3 DHT bootstrap nodes and {ok_tr}/2 trackers answer from this network"
