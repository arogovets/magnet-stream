"""Watch a torrent (magnet link) while it downloads, with libtorrent.

Each magnet link becomes a Movie Night movie. Only the biggest video file in the torrent is fetched,
into that movie's own folder. Pieces a reader (the TV, ffmpeg) is waiting for get deadlines so peers
send them first; otherwise pieces arrive roughly in order, so playback can start after a few MB.
On a phone hotspot every MB is mobile data: upload is capped, and sharing stops once the film is here.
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


def uid_for(info_hash: str) -> str:
    return hashlib.sha1(f"bt:{info_hash.lower()}".encode()).hexdigest()[:16]


def _best_hash(hashes) -> str:
    v1 = hashes.v1
    return str(v1) if not v1.is_all_zeros() else str(hashes.v2)


def parse_magnet(text: str):
    text = (text or "").strip()
    if not text.lower().startswith("magnet:?") or not re.search(r"xt=urn:bt(ih|mh):", text, re.I):
        raise ValueError("That isn't a magnet link (it should start with magnet:?xt=urn:btih:)")
    params = lt.parse_magnet_uri(text)
    return params, _best_hash(params.info_hashes), params.name or ""


class Job:
    def __init__(self, uid: str, info_hash: str, magnet: str, name: str, save: Path):
        self.uid, self.info_hash, self.magnet, self.name, self.save = uid, info_hash, magnet, name, save
        self.handle = None
        self.file_index: int | None = None
        self.rel = ""                 # the video file, relative to `save`
        self.size = 0
        self.file_offset = 0
        self.piece_len = 0
        self.first_piece = self.last_piece = 0
        self.state = "metadata"       # metadata -> downloading -> done | error
        self.error = None
        self.started = time.time()
        self.final: dict | None = None  # last status, kept after the torrent stops

    @property
    def path(self) -> Path:
        return self.save / self.rel


class Engine:
    """hooks: on_metadata(job, have_ranges), on_pieces(job, start, end), on_done(job), on_error(job, message)."""

    def __init__(self, state_dir: Path, movies_dir: Path, hooks, upload_kbps: int = 48, keep_sharing: bool = False):
        self.state_dir, self.movies_dir, self.hooks = state_dir, movies_dir, hooks
        self.keep_sharing = keep_sharing
        state_dir.mkdir(parents=True, exist_ok=True)
        self.jobs: dict[str, Job] = {}
        self.lock = threading.RLock()
        cat = lt.alert.category_t
        self.ses = lt.session({
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
            "enable_dht": True, "enable_lsd": True, "enable_upnp": False, "enable_natpmp": False,
            "dht_bootstrap_nodes": BOOTSTRAP,
            "upload_rate_limit": max(1, upload_kbps) * 1024,
            "announce_to_all_trackers": True, "announce_to_all_tiers": True,
            "request_queue_time": 2,   # short request queues: a jump on the TV isn't stuck behind old requests
            "user_agent": "MovieNight/1.3",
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
                params = lt.read_resume_data(resume.read_bytes()) if resume.exists() else parse_magnet(j["magnet"])[0]
                job = Job(uid, j["info_hash"], j["magnet"], j.get("name", ""), self.movies_dir / uid / "torrent")
                with self.lock:
                    self.jobs[uid] = job
                    self._start(job, params)
                log.info("torrent resumed: %s", job.name or uid)
            except Exception as e:  # noqa: BLE001
                log.warning("could not resume torrent %s: %s", uid, e)

    def _save_jobs(self):
        data = {u: {"info_hash": j.info_hash, "magnet": j.magnet, "name": j.name, "done": j.state == "done"}
                for u, j in self.jobs.items() if j.state != "error"}
        tmp = self.state_dir / "jobs.json.tmp"
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(self.state_dir / "jobs.json")

    # ---------------------------------------------------------------- what to fetch first
    def prioritize(self, uid: str, offset: int, length: int = 12 << 20):
        """A reader waits at `offset` of the video file: ask peers for the next `length` bytes first."""
        job = self.jobs.get(uid)
        if not job or job.file_index is None or job.state != "downloading":
            return
        a, b = max(0, offset), min(job.size, offset + length)
        if b <= a:
            return
        p0 = (job.file_offset + a) // job.piece_len
        p1 = (job.file_offset + b - 1) // job.piece_len
        try:
            # A jump (not the next part): drop the old urgent pieces so this one comes first.
            last = getattr(job, "last_wanted", None)
            if last is not None and abs(offset - last) > (32 << 20):
                job.handle.clear_piece_deadlines()
            job.last_wanted = offset
            for i, p in enumerate(range(p0, p1 + 1)):
                if not job.handle.have_piece(p):
                    job.handle.set_piece_deadline(p, 150 * i)
        except RuntimeError:
            pass  # handle went away (removed)

    def _piece_range(self, job: Job, p: int, ti) -> tuple[int, int]:
        start = p * job.piece_len - job.file_offset
        return max(0, start), min(job.size, start + ti.piece_size(p))

    def have_ranges(self, job: Job) -> list:
        ti = job.handle.torrent_file()
        out = []
        for p in range(job.first_piece, job.last_piece + 1):
            if job.handle.have_piece(p):
                a, b = self._piece_range(job, p, ti)
                if out and out[-1][1] >= a:
                    out[-1][1] = max(out[-1][1], b)
                else:
                    out.append([a, b])
        return out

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
            if job.file_index is None and job.handle.status().has_metadata:
                self._got_metadata(job)
        elif isinstance(a, lt.piece_finished_alert):
            if job.file_index is not None and job.first_piece <= a.piece_index <= job.last_piece:
                s, e = self._piece_range(job, a.piece_index, job.handle.torrent_file())
                self.hooks.on_pieces(job, s, e)
        elif isinstance(a, lt.file_completed_alert):
            if a.index == job.file_index:
                self._finish(job)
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
        best = None
        for i in range(fs.num_files()):
            if fs.file_path(i).lower().endswith(VIDEO_EXT) and (best is None or fs.file_size(i) > fs.file_size(best)):
                best = i
        if best is None:
            job.state, job.error = "error", "There is no video file in this torrent"
            job.handle.pause()
            self.hooks.on_error(job, job.error)
            return
        rel = fs.file_path(best)
        if rel.startswith(("/", "\\")) or ".." in re.split(r"[\\/]", rel):
            job.state, job.error = "error", "Unsafe file name in this torrent"
            job.handle.pause()
            self.hooks.on_error(job, job.error)
            return
        job.handle.prioritize_files([4 if i == best else 0 for i in range(fs.num_files())])
        job.file_index, job.rel, job.size = best, rel, fs.file_size(best)
        job.file_offset, job.piece_len = fs.file_offset(best), ti.piece_length()
        job.first_piece = job.file_offset // job.piece_len
        job.last_piece = (job.file_offset + job.size - 1) // job.piece_len
        job.name = job.name or ti.name()
        job.state = "downloading"
        job.path.parent.mkdir(parents=True, exist_ok=True)
        job.path.touch(exist_ok=True)  # so a reader can open it before the first piece lands
        self.prioritize(job.uid, 0, 3 << 20)                    # the start of the film
        job.last_wanted = None                                   # (both are wanted, not a jump)
        self.prioritize(job.uid, max(0, job.size - (2 << 20)), 2 << 20)  # MP4 index / MKV cues at the end
        job.last_wanted = 0                                     # anything more is fetched when a reader asks
        job.handle.save_resume_data(lt.torrent_handle.save_info_dict)
        with self.lock:
            self._save_jobs()
        log.info("torrent %s: playing %s (%.0f MB, pieces of %d KB)", job.name, rel, job.size / 1e6,
                 job.piece_len // 1024)
        self.hooks.on_metadata(job, self.have_ranges(job))

    def _finish(self, job: Job):
        if job.state == "done":
            return
        job.final = self.status(job.uid)
        job.state = "done"
        with self.lock:
            self._save_jobs()
        self.hooks.on_done(job)
        if not self.keep_sharing:  # save mobile data: stop sharing; the file stays where it is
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
                    if n % 15 == 0:
                        job.handle.save_resume_data(lt.torrent_handle.save_info_dict)
                    # missed a file_completed alert? finish anyway once every piece is here
                    if n % 5 == 0 and all(job.handle.have_piece(p) for p in (job.first_piece, job.last_piece)):
                        done = job.handle.file_progress()[job.file_index]
                        if done >= job.size:
                            self._finish(job)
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
        except RuntimeError:
            return {"uid": uid, "state": job.state, "name": job.name, "error": job.error}
        got = job.handle.file_progress()[job.file_index] if job.file_index is not None else 0
        return {"uid": uid, "state": job.state, "name": job.name or st.name, "error": job.error,
                "peers": st.num_peers, "seeds": st.num_seeds, "down": st.download_payload_rate,
                "up": st.upload_payload_rate, "size": job.size, "received": got,
                "progress": (got / job.size) if job.size else 0.0, "has_metadata": st.has_metadata,
                "dht_nodes": self.ses.status().dht_nodes, "since": job.started}

    def remove(self, uid: str, delete_files: bool = True):
        with self.lock:
            job = self.jobs.pop(uid, None)
            if job is None:
                return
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
