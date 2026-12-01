#!/usr/bin/env python3
"""Web UI for yt-pod-rss: manage feeds, run generation, serve feed.xml and media."""
import json
import os
import shutil
import subprocess
import sys
import threading
import uuid
from datetime import datetime, timezone

import yaml
from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, url_for

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

# Ensure Deno is visible to generate_feed.py subprocesses (yt-dlp EJS).
try:
    from generate_feed import _ensure_deno_on_path
    _ensure_deno_on_path()
except Exception:
    pass

CONFIG_PATH = os.path.join(BASE_DIR, "config.yml")
MEDIA_DIR = os.path.join(BASE_DIR, "media")
STATE_DIR = os.path.join(BASE_DIR, ".ui_state")
LOGS_DIR = os.path.join(STATE_DIR, "logs")

app = Flask(__name__)
app.jinja_env.autoescape = True

# ------------------------- job state -------------------------

_jobs = {}
_jobs_lock = threading.Lock()


def _save_job(job):
    os.makedirs(LOGS_DIR, exist_ok=True)
    with open(os.path.join(LOGS_DIR, f"{job['id']}.json"), "w", encoding="utf-8") as f:
        json.dump(job, f)


def _load_jobs():
    if not os.path.isdir(LOGS_DIR):
        return
    for fn in os.listdir(LOGS_DIR):
        if fn.endswith(".json"):
            try:
                with open(os.path.join(LOGS_DIR, fn), "r", encoding="utf-8") as f:
                    job = json.load(f)
                # Jobs from a previous server lifetime are zombies: their
                # subprocess died with the server. Mark them so they can't
                # block new runs.
                if job.get("status") == "running":
                    job["status"] = "failed"
                    job["ended_at"] = _now()
                    job["log"] = (job.get("log") or "") + "\nInterrupted: server restarted or job was canceled."
                    _save_job(job)
                _jobs[job["id"]] = job
            except Exception:
                pass


def get_status():
    with _jobs_lock:
        all_jobs = list(_jobs.values())
    running = [j for j in all_jobs if j["status"] == "running"]
    finished = [j for j in all_jobs if j["status"] != "running"]
    last_finished = sorted(finished, key=lambda j: j.get("ended_at") or j.get("started_at") or "")
    return {
        "running": bool(running),
        "running_job": running[0] if running else None,
        "last": (last_finished[-1] if last_finished else None),
    }


# ------------------------- config helpers -------------------------


def load_feeds():
    if not os.path.exists(CONFIG_PATH):
        return []
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    return cfg.get("feeds") or []


def save_feeds(feeds):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        yaml.safe_dump({"feeds": feeds}, f, sort_keys=False, allow_unicode=True)


# ------------------------- generation runner -------------------------


def run_generation(job_id, feed_name=None):
    with _jobs_lock:
        job = _jobs[job_id]
    cmd = [sys.executable, os.path.join(BASE_DIR, "generate_feed.py")]
    if feed_name:
        cmd += ["--feed", feed_name]
    else:
        cmd += ["-n", str(job.get("num_videos", 20))]
    log_lines = []
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=BASE_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        job["pid"] = proc.pid
        for line in proc.stdout:
            line = line.rstrip("\n")
            log_lines.append(line)
            job["log"] = "\n".join(log_lines[-300:])
            job["updated_at"] = _now()
        rc = proc.wait()
        job["status"] = "success" if rc == 0 else "failed"
        job["log"] = "\n".join(log_lines[-500:])
    except Exception as e:
        job["status"] = "failed"
        job["log"] = "\n".join(log_lines[-500:]) + f"\nUI error: {e}"
    finally:
        job["ended_at"] = _now()
        _save_job(job)


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def start_generation(feed_name=None, num_videos=20):
    with _jobs_lock:
        running = [j for j in _jobs.values() if j["status"] == "running"]
        if running:
            return None, running[0]["id"]
        job_id = uuid.uuid4().hex[:12]
        job = {
            "id": job_id,
            "feed": feed_name,
            "num_videos": num_videos,
            "status": "running",
            "started_at": _now(),
            "ended_at": None,
            "log": "",
        }
        _jobs[job_id] = job
        _save_job(job)
    t = threading.Thread(target=run_generation, args=(job_id, feed_name), daemon=True)
    t.start()
    return job_id, None


# ------------------------- routes -------------------------


@app.route("/")
def index():
    feeds = load_feeds()
    return render_template(
        "index.html",
        feeds=feeds,
        status=get_status(),
        feed_files=_feed_files(),
    )


def _feed_files():
    out = {}
    for fn in os.listdir(BASE_DIR):
        if fn.endswith(".xml"):
            path = os.path.join(BASE_DIR, fn)
            out[fn] = {
                "size": os.path.getsize(path),
                "mtime": datetime.fromtimestamp(os.path.getmtime(path)).strftime("%Y-%m-%d %H:%M"),
            }
    return out


@app.route("/feeds/add", methods=["POST"])
def add_feed():
    form = request.form
    name = (form.get("name") or "").strip()
    channels = [s.strip() for s in (form.get("channels") or "").splitlines() if s.strip()]
    playlists = [s.strip() for s in (form.get("playlists") or "").splitlines() if s.strip()]
    num_videos = int(form.get("num_videos") or 20)
    description = (form.get("description") or "").strip()
    artwork = (form.get("artwork") or "").strip()
    if not name or (not channels and not playlists):
        return "Feed needs a name and at least one channel or playlist URL", 400
    feeds = load_feeds()
    if any(f.get("name") == name for f in feeds):
        return f"A feed named {name!r} already exists", 400
    feed = {"name": name, "num_videos": num_videos}
    if len(channels) == 1 and not playlists:
        feed["channel_url"] = channels[0]
    elif channels:
        feed["channels"] = channels
    if playlists:
        feed["playlists"] = playlists
    if description:
        feed["description"] = description
    if artwork:
        feed["artwork"] = artwork
    feeds.append(feed)
    save_feeds(feeds)
    return redirect(url_for("index"))


@app.route("/feeds/delete", methods=["POST"])
def delete_feed():
    name = request.form.get("name")
    feeds = load_feeds()
    feeds = [f for f in feeds if f.get("name") != name]
    save_feeds(feeds)
    return redirect(url_for("index"))


@app.route("/run", methods=["POST"])
def run_now():
    feed_name = request.form.get("feed") or None
    job_id, running_id = start_generation(feed_name)
    if job_id is None:
        return jsonify({"error": "already_running", "job_id": running_id}), 409
    return jsonify({"job_id": job_id})


@app.route("/status")
def status():
    with _jobs_lock:
        jobs = sorted(_jobs.values(), key=lambda j: j.get("started_at") or "", reverse=True)[:10]
        payload = [
            {k: j.get(k) for k in ("id", "feed", "status", "started_at", "ended_at")}
            for j in jobs
        ]
    return jsonify(payload)


@app.route("/status/<job_id>")
def job_detail(job_id):
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        return jsonify({"error": "not_found"}), 404
    return jsonify(job)


@app.route("/cancel", methods=["POST"])
def cancel():
    job_id = request.form.get("job_id")
    if not job_id:
        with _jobs_lock:
            running = [j for j in _jobs.values() if j["status"] == "running"]
            job_id = running[0]["id"] if running else None
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        return redirect(url_for("index"))
    pid = job.get("pid")
    if job.get("status") == "running":
        try:
            if os.name == "nt" and pid:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
            elif pid:
                import signal
                os.kill(pid, signal.SIGKILL)
        except Exception:
            pass
        job["status"] = "failed"
        job["ended_at"] = _now()
        job["log"] = (job.get("log") or "") + "\nCanceled by user."
        _save_job(job)
    return redirect(url_for("index"))


# Serve generated artifacts (feed xml + audio) so SITE_URL only needs to point here.


@app.route("/<path:filename>")
def serve_static(filename):
    full = os.path.normpath(os.path.join(BASE_DIR, filename))
    if not full.startswith(BASE_DIR) or ".." in filename:
        return "Not found", 404
    if filename.endswith(".xml") and os.path.isfile(full):
        return send_from_directory(BASE_DIR, filename, mimetype="application/rss+xml")
    if filename.startswith("media/") and os.path.isfile(full):
        return send_from_directory(MEDIA_DIR, os.path.relpath(full, MEDIA_DIR))
    return "Not found", 404


_load_jobs()

if __name__ == "__main__":
    os.makedirs(STATE_DIR, exist_ok=True)
    app.run(host="127.0.0.1", port=8000, debug=False)
