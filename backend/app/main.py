import asyncio, os, time, json, threading, math
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, UploadFile, File, Form
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from .utils.db import init_db, save_alert
from .config import BROADCAST_STATS_INTERVAL

app = FastAPI()

static_dir = os.path.join(os.path.dirname(__file__), '..', '..', 'frontend')
app.mount("/static", StaticFiles(directory=static_dir), name="static")

# ── shared state ──────────────────────────────────────────────────────────────
_clients: set = set()
_camera_counts: dict = {}
_lock = asyncio.Lock()

# threshold state
_crowd_threshold: int = 30
_auto_threshold: bool = False
_area_sqkm: float = 0.0          # 0 means not set; >0 triggers density-based auto
_threshold_history: list = []

# webcam state
_webcam_thread = None
_webcam_running = False

# missing-person target embedding (set when user uploads a photo)
_missing_embedding = None
_missing_active: bool = False
# Raised from 0.55 — full-body reference photo vs tight crop needs more tolerance
MISSING_DIST_THRESHOLD = 0.80

# ── shared ReID model instance (reused everywhere) ────────────────────────────
_reid_model = None
_reid_model_lock = threading.Lock()

UPLOAD_DIR = os.path.join(os.path.dirname(__file__), '..', 'uploads')
os.makedirs(UPLOAD_DIR, exist_ok=True)

def _get_reid_model():
    global _reid_model
    if _reid_model is None:
        with _reid_model_lock:
            if _reid_model is None:
                from .models.tracker_reid import ReIDModel
                _reid_model = ReIDModel()
    return _reid_model

# ── WHO crowd density standard: 4 people / m² = 4,000,000 / km²
# threshold = area_sqkm * 4_000_000  (capped at 5000 for sanity)
def _density_threshold_from_area(area_sqkm: float) -> int:
    if area_sqkm <= 0:
        return _crowd_threshold
    raw = area_sqkm * 4_000_000
    return max(1, min(5000, int(raw)))


# ── helpers ───────────────────────────────────────────────────────────────────
async def publish_alert(alert_obj: dict):
    msg = json.dumps({"type": "ALERT", "payload": alert_obj})
    for ws in list(_clients):
        try:
            await ws.send_text(msg)
        except Exception:
            _clients.discard(ws)


async def update_camera_count(camera_id: str, count: int):
    async with _lock:
        _camera_counts[camera_id] = count
    # rolling-window auto threshold (only when area not set)
    if _auto_threshold and _area_sqkm <= 0:
        _threshold_history.append(count)
        if len(_threshold_history) > 200:
            _threshold_history.pop(0)
        if len(_threshold_history) >= 10:
            import statistics
            mean = statistics.mean(_threshold_history)
            stdev = statistics.stdev(_threshold_history)
            global _crowd_threshold
            _crowd_threshold = max(5, int(mean + 1.5 * stdev))


def update_camera_count_sync(camera_id: str, count: int):
    _camera_counts[camera_id] = count


def _effective_threshold() -> int:
    if _area_sqkm > 0:
        return _density_threshold_from_area(_area_sqkm)
    return _crowd_threshold


# ── broadcast loop ────────────────────────────────────────────────────────────
# ── main event loop reference (stored at startup for thread-safe alert firing) ─
_main_loop: asyncio.AbstractEventLoop = None

@app.on_event("startup")
async def startup():
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    init_db()
    asyncio.create_task(_broadcast_stats_loop())


async def _broadcast_stats_loop():
    while True:
        async with _lock:
            cameras = [{"camera": k, "count": v} for k, v in _camera_counts.items()]
        total = sum(c["count"] for c in cameras)
        payload = json.dumps({
            "type": "STATS_UPDATE",
            "cameras": cameras,
            "total": total,
            "threshold": _effective_threshold(),
            "auto": _auto_threshold,
            "area_sqkm": _area_sqkm,
            "missing_active": _missing_active,
        })
        for ws in list(_clients):
            try:
                await ws.send_text(payload)
            except Exception:
                _clients.discard(ws)
        await asyncio.sleep(BROADCAST_STATS_INTERVAL)


# ── WebSocket ─────────────────────────────────────────────────────────────────
@app.websocket("/ws/alerts")
async def ws_alerts(ws: WebSocket):
    await ws.accept()
    _clients.add(ws)
    try:
        while True:
            await ws.receive_text()
    except (WebSocketDisconnect, Exception):
        _clients.discard(ws)


# ── threshold API ─────────────────────────────────────────────────────────────
@app.post("/threshold/set")
async def set_threshold(value: int = Form(...)):
    global _crowd_threshold, _auto_threshold, _area_sqkm
    _auto_threshold = False
    _area_sqkm = 0.0
    _crowd_threshold = max(1, value)
    return {"ok": True, "threshold": _crowd_threshold, "auto": False, "area_sqkm": 0}


@app.post("/threshold/auto")
async def set_auto_threshold(enabled: bool = Form(...)):
    global _auto_threshold, _area_sqkm
    _auto_threshold = enabled
    if enabled:
        _area_sqkm = 0.0   # auto-rolling takes over
    return {"ok": True, "auto": _auto_threshold, "threshold": _effective_threshold()}


@app.post("/threshold/area")
async def set_area_threshold(area_sqkm: float = Form(...)):
    """Set threshold automatically based on monitored area in km²."""
    global _area_sqkm, _auto_threshold
    _area_sqkm = max(0.0, area_sqkm)
    _auto_threshold = False
    t = _density_threshold_from_area(_area_sqkm)
    return {"ok": True, "area_sqkm": _area_sqkm, "threshold": t, "auto": "area"}


@app.get("/threshold")
async def get_threshold():
    return {
        "threshold": _effective_threshold(),
        "auto": _auto_threshold,
        "area_sqkm": _area_sqkm,
        "mode": "area" if _area_sqkm > 0 else ("auto" if _auto_threshold else "manual"),
    }


# ── missing person API ────────────────────────────────────────────────────────
@app.post("/missing/set")
async def missing_set(file: UploadFile = File(...)):
    """Upload a reference photo to start tracking a missing person."""
    global _missing_embedding, _missing_active
    import numpy as np, cv2
    contents = await file.read()
    arr = np.frombuffer(contents, dtype='uint8')
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return JSONResponse({"error": "invalid image"}, status_code=400)
    # use shared model instance — same weights as webcam/video tracker
    reid = _get_reid_model()
    emb = reid.embed(img)
    if emb is None:
        return JSONResponse({"error": "could not embed image — check photo quality"}, status_code=400)
    _missing_embedding = emb
    _missing_active = True
    return {"ok": True, "status": "Missing person tracking active"}


@app.post("/missing/clear")
async def missing_clear():
    global _missing_embedding, _missing_active
    _missing_embedding = None
    _missing_active = False
    return {"ok": True}


@app.post("/missing/search")
async def missing_search(file: UploadFile = File(...)):
    """One-shot search against the ReID index."""
    import numpy as np, cv2
    from .inference import reid_index
    contents = await file.read()
    arr = np.frombuffer(contents, dtype='uint8')
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return JSONResponse({"error": "invalid image"}, status_code=400)
    reid = _get_reid_model()
    emb = reid.embed(img)
    res = reid_index.search(emb, top_k=30)
    return {"results": res}


def _check_missing_in_frame(embeddings: list, camera: str, source: str = "webcam"):
    """Called from webcam thread. Fires alert via main event loop if match found."""
    if not _missing_active or _missing_embedding is None:
        return
    import numpy as np
    for emb in embeddings:
        if emb is None:
            continue
        dist = float(np.linalg.norm(_missing_embedding - emb))
        if dist < MISSING_DIST_THRESHOLD:
            alert = {
                "type": "MISSING_PERSON_FOUND",
                "camera": camera,
                "source": source,
                "distance": round(dist, 4),
                "level": "critical",
                "message": f"Missing person detected via {source} (dist={dist:.3f})",
                "timestamp": time.time(),
            }
            save_alert(camera, "MISSING_PERSON_FOUND", alert)
            if _main_loop and _main_loop.is_running():
                asyncio.run_coroutine_threadsafe(publish_alert(alert), _main_loop)
            break


# ── webcam ────────────────────────────────────────────────────────────────────
@app.post("/webcam/start")
async def webcam_start():
    global _webcam_thread, _webcam_running
    if _webcam_running:
        return {"ok": False, "error": "Webcam already running"}
    _webcam_running = True
    _webcam_thread = threading.Thread(target=_run_webcam_thread, daemon=True)
    _webcam_thread.start()
    return {"ok": True, "status": "Webcam started"}


@app.post("/webcam/stop")
async def webcam_stop():
    global _webcam_running
    _webcam_running = False
    _camera_counts.pop("webcam", None)
    return {"ok": True, "status": "Webcam stopped"}


@app.get("/webcam/status")
async def webcam_status():
    return {"running": _webcam_running}


def _run_webcam_thread():
    global _webcam_running
    import cv2
    from .models.detector import Detector
    from .models.tracker_reid import MultiTracker
    from .inference import reid_index

    cap = cv2.VideoCapture(0)
    if not cap.isOpened():
        _webcam_running = False
        return

    # higher resolution capture for better detection
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)   # minimal buffer = freshest frame

    detector = Detector()
    tracker = MultiTracker()

    _last_alert_time = 0.0   # throttle crowd alerts to once per 5s

    while _webcam_running:
        ret, frame = cap.read()
        if not ret:
            time.sleep(0.05)
            continue

        dets = detector.detect(frame)
        tracked = tracker.process(frame, dets)

        # use smoothed count for display and alerting
        smooth = tracked[0]["smooth_count"] if tracked else tracker.smoother.update(0)
        update_camera_count_sync("webcam", smooth)

        ts = time.time()
        embeddings = []
        for t in tracked:
            emb = t.get("embedding")
            if emb is not None:
                reid_index.add(emb, {
                    "camera": "webcam", "timestamp": ts,
                    "track_id": t["track_id"], "bbox": t["bbox"],
                })
                embeddings.append(emb)

        # missing person check
        _check_missing_in_frame(embeddings, "webcam", "webcam")

        # crowd alert — throttled to avoid alert spam
        thr = _effective_threshold()
        if smooth >= thr and (ts - _last_alert_time) > 5.0:
            _last_alert_time = ts
            alert = {
                "type": "CROWD_DENSITY",
                "camera": "webcam",
                "count": smooth,
                "level": "high",
                "message": f"High crowd: {smooth} people (threshold: {thr})",
                "timestamp": ts,
            }
            save_alert("webcam", "CROWD_DENSITY", alert)
            if _main_loop and _main_loop.is_running():
                asyncio.run_coroutine_threadsafe(publish_alert(alert), _main_loop)

        time.sleep(0.05)   # ~20 fps capture rate

    cap.release()
    _webcam_running = False
    _camera_counts.pop("webcam", None)


# ── video upload ──────────────────────────────────────────────────────────────
@app.post("/upload/video")
async def upload_video(file: UploadFile = File(...)):
    filename = f"{int(time.time())}_{file.filename}"
    path = os.path.join(UPLOAD_DIR, filename)
    with open(path, "wb") as f:
        f.write(await file.read())

    # run heavy processing in a thread pool so the event loop stays free
    loop = asyncio.get_event_loop()
    result = await loop.run_in_executor(
        None,
        _process_video_sync,
        path, filename,
        _effective_threshold(),
        _missing_active,
        _missing_embedding,
    )

    # fire any alerts collected during processing
    for alert in result.get("_alerts_to_fire", []):
        await publish_alert(alert)

    result.pop("_alerts_to_fire", None)
    _camera_counts.pop("video_upload", None)
    return result


def _process_video_sync(path, filename, thr, missing_active, missing_emb):
    """
    Runs entirely in a worker thread — no async, no event loop.
    Speed optimisations:
      - imgsz=320 (fast YOLO inference)
      - process every SKIP_N frames, interpolate the rest
      - skip ReID embedding unless missing person tracking is active
      - resize frame to max 640px wide before processing
    """
    import cv2, numpy as np
    from .models.detector import Detector
    from .models.tracker_reid import MultiTracker
    from .models.action_heuristics import update_and_check
    from .inference import reid_index
    from .utils.db import save_alert as _save_alert

    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return {"ok": False, "error": "Could not open video"}

    fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0

    detector = Detector()
    tracker = MultiTracker()

    # process every SKIP_N-th frame — interpolate counts in between
    SKIP_N = 3          # process 1 in 3 frames → ~3x speed boost
    MAX_WIDTH = 640     # resize wide frames before inference

    frame_count = 0
    processed = 0
    total_people = 0
    max_people = 0
    last_count = 0
    sample_every = max(1, int(fps))
    timeline = []
    alerts_fired = []
    _last_alert_ts = 0.0

    while True:
        ret, frame = cap.read()
        if not ret:
            break
        frame_count += 1

        # ── frame skip: use last known count for skipped frames ──────────────
        if frame_count % SKIP_N != 0:
            total_people += last_count
            max_people = max(max_people, last_count)
            if frame_count % sample_every == 0:
                timeline.append({
                    "second": round(frame_count / fps, 1),
                    "frame": frame_count,
                    "count": last_count,
                })
            update_camera_count_sync("video_upload", last_count)
            continue

        processed += 1

        # ── resize for speed ─────────────────────────────────────────────────
        h, w = frame.shape[:2]
        if w > MAX_WIDTH:
            scale = MAX_WIDTH / w
            frame = cv2.resize(frame, (MAX_WIDTH, int(h * scale)),
                               interpolation=cv2.INTER_LINEAR)

        # ── detect + track ───────────────────────────────────────────────────
        dets = detector.detect_fast(frame)
        tracked = tracker.process(frame, dets)
        smooth = tracked[0]["smooth_count"] if tracked else tracker.smoother.update(0)
        last_count = smooth

        total_people += smooth
        max_people = max(max_people, smooth)

        ts = time.time()

        # ── ReID — only when missing person tracking is active ───────────────
        embeddings = []
        if missing_active and missing_emb is not None:
            for t in tracked:
                emb = t.get("embedding")
                if emb is not None:
                    reid_index.add(emb, {
                        "camera": "video_upload",
                        "timestamp": ts,
                        "track_id": t["track_id"],
                        "bbox": t["bbox"],
                        "video": filename,
                        "frame": frame_count,
                    })
                    embeddings.append(emb)

            for emb in embeddings:
                dist = float(np.linalg.norm(missing_emb - emb))
                if dist < MISSING_DIST_THRESHOLD:
                    sec = round(frame_count / fps, 1)
                    alert = {
                        "type": "MISSING_PERSON_FOUND",
                        "camera": "video_upload",
                        "source": "video",
                        "video": filename,
                        "frame": frame_count,
                        "second": sec,
                        "distance": round(dist, 4),
                        "level": "critical",
                        "message": f"Missing person found in video at {sec}s (frame {frame_count})",
                        "timestamp": ts,
                    }
                    _save_alert("video_upload", "MISSING_PERSON_FOUND", alert)
                    alerts_fired.append(alert)
                    break
        else:
            # still store embeddings for future index searches
            for t in tracked:
                emb = t.get("embedding")
                if emb is not None:
                    reid_index.add(emb, {
                        "camera": "video_upload",
                        "timestamp": ts,
                        "track_id": t["track_id"],
                        "bbox": t["bbox"],
                        "video": filename,
                        "frame": frame_count,
                    })

        # ── timeline sample ──────────────────────────────────────────────────
        if frame_count % sample_every == 0:
            timeline.append({
                "second": round(frame_count / fps, 1),
                "frame": frame_count,
                "count": smooth,
            })

        update_camera_count_sync("video_upload", smooth)

        # ── heuristic alerts — throttled ─────────────────────────────────────
        if ts - _last_alert_ts > 5.0:
            alert = update_and_check("video_upload", tracked, threshold=thr)
            if alert:
                _last_alert_ts = ts
                alert["timestamp"] = ts
                alert["frame"] = frame_count
                alert["second"] = round(frame_count / fps, 1)
                _save_alert("video_upload", alert["type"], alert)
                alerts_fired.append(alert)

    cap.release()

    avg = round(total_people / max(frame_count, 1), 1)
    duration_sec = round(frame_count / fps, 1)

    return {
        "ok": True,
        "filename": filename,
        "duration_sec": duration_sec,
        "fps": round(fps, 1),
        "frames": frame_count,
        "frames_processed": processed,
        "total_people_sum": total_people,
        "avg_people": avg,
        "max_people": max_people,
        "timeline": timeline,
        "alerts": alerts_fired,
        "threshold_used": thr,
        "_alerts_to_fire": alerts_fired,   # picked up by async caller
    }


# ── static files ──────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def index():
    return FileResponse(os.path.join(static_dir, "index.html"))

@app.get("/dashboard.js")
async def dashboard_js():
    return FileResponse(os.path.join(static_dir, "dashboard.js"))

@app.get("/style.css")
async def style_css():
    return FileResponse(os.path.join(static_dir, "style.css"))
