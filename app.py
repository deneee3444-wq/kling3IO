import json
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, Response, jsonify, render_template_string, request, send_from_directory

import kling3IO

app = Flask(__name__)
BASE_DIR = Path(__file__).resolve().parent

JOBS = {}
JOBS_LOCK = threading.Lock()
MAX_JOBS_KEPT = 200


# ---------------------------------------------------------------------------
# JOB STATE HELPERS
# ---------------------------------------------------------------------------
def update_job(job_id, **kwargs):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        job.update(kwargs)


def append_log(job_id, message):
    ts = time.strftime("%H:%M:%S")
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        job["logs"].append(f"[{ts}] {message}")


def serialize_job(job):
    payload = dict(job)
    payload["logs"] = list(job["logs"])

    if job["status"] in ("completed", "failed") and job.get("finished_at"):
        payload["elapsed"] = int(job["finished_at"] - job["started_at"])
    else:
        payload["elapsed"] = int(time.time() - job["started_at"])

    if job.get("poll_started_at"):
        end_t = job.get("poll_finished_at") or time.time()
        payload["poll_elapsed"] = int(end_t - job["poll_started_at"])
    else:
        payload["poll_elapsed"] = 0

    payload.pop("start_file_data", None)
    payload.pop("end_file_data", None)
    return payload


# ---------------------------------------------------------------------------
# WORKER
# ---------------------------------------------------------------------------
def run_generation_job(job_id, prompt, resolution, duration, ratio, use_proxy, start_file_data, end_file_data):
    try:
        kling3IO.PROXY_MODE = bool(use_proxy)
        update_job(job_id, status="running", step="auth", step_label="Hesap & OTP alınıyor")
        append_log(job_id, f"Proxy Mode: {'AÇIK (socks5h -rotate)' if use_proxy else 'KAPALI'}")

        ua, sec_ch_ua = kling3IO.random_chrome_profile()
        device_id = kling3IO.secrets.token_hex(32)
        fingerprint = kling3IO.secrets.token_hex(32)

        mail_session = kling3IO.create_session()
        kling_session = kling3IO.create_session()
        kling3IO.init_kling_cookies(kling_session)

        headers = kling3IO.build_kling_headers(ua, sec_ch_ua)
        tz_headers = kling3IO.build_kling_headers(ua, sec_ch_ua, extra={"x-browser-time-zone": "Europe/Istanbul"})

        email = kling3IO.get_new_email(mail_session, ua)
        update_job(job_id, email=email)
        append_log(job_id, f"Mail oluşturuldu: {email}")

        otp_req = kling_session.post(
            f"{kling3IO.KLING_API_BASE}/api/auth/otp/request",
            headers=headers,
            json={
                "email": email,
                "deviceId": device_id,
                "locale": "en",
                "browserRisk": {"fingerprint": fingerprint, "privateMode": "not_detected"},
            },
            timeout=30,
        )
        if not otp_req.ok:
            append_log(job_id, f"OTP yanıtı ({otp_req.status_code}): {otp_req.text}")
        otp_req.raise_for_status()
        append_log(job_id, "OTP kodu istendi, gelen kutusu bekleniyor...")

        otp_code = kling3IO.wait_for_otp_code(mail_session, ua)
        append_log(job_id, f"OTP kodu alındı: {otp_code}")

        verify_res = kling_session.post(
            f"{kling3IO.KLING_API_BASE}/api/auth/otp/verify",
            headers=headers,
            json={"email": email, "code": otp_code, "redirectTo": f"{kling3IO.KLING_WEB_BASE}/?auth=success"},
            timeout=30,
        )
        verify_res.raise_for_status()

        no_cache_headers = kling3IO.build_kling_headers(
            ua, sec_ch_ua, content_type=None, extra={"cache-control": "no-cache", "pragma": "no-cache"}
        )
        session_res = kling_session.get(
            f"{kling3IO.KLING_API_BASE}/api/auth/session", headers=no_cache_headers, timeout=30
        )
        session_res.raise_for_status()
        user_id = session_res.json().get("data", {}).get("user", {}).get("id")

        credits_res = kling_session.get(
            f"{kling3IO.KLING_API_BASE}/api/credits/me",
            params={"sessionUserId": user_id, "verify": 1, "refresh": 1, "_": int(time.time() * 1000)},
            headers=tz_headers,
            timeout=30,
        )
        credits_res.raise_for_status()
        credits_val = credits_res.json().get("credits")
        update_job(job_id, credits=credits_val)
        append_log(job_id, f"Oturum açıldı | Kredi: {credits_val}")

        first_frame_url = None
        last_frame_url = None
        if start_file_data or end_file_data:
            update_job(job_id, step="upload", step_label="Görsel yükleniyor")
            if start_file_data:
                fname, ftype, fbytes = start_file_data
                first_frame_url = kling3IO.upload_image(kling_session, headers, fname, ftype, fbytes)
                append_log(job_id, f"Start frame yüklendi: {fname}")
            if end_file_data:
                fname, ftype, fbytes = end_file_data
                last_frame_url = kling3IO.upload_image(kling_session, headers, fname, ftype, fbytes)
                append_log(job_id, f"End frame yüklendi: {fname}")

        update_job(job_id, step="submit", step_label="Render başlatılıyor")
        gen_payload = {
            "variant": "standard",
            "model": "w3.0-video",
            "resolution": resolution,
            "ratio": ratio,
            "duration": int(duration),
            "audio": True,
            "prompt": prompt,
        }
        if first_frame_url:
            gen_payload["first_frame"] = first_frame_url
        if last_frame_url:
            gen_payload["last_frame"] = last_frame_url

        create_res = kling3IO.submit_wan30_generation(kling_session, ua, sec_ch_ua, gen_payload)
        if create_res.get("error"):
            raise RuntimeError(f"Oluşturma hatası: {create_res}")

        task_id = create_res.get("taskId") or create_res.get("id")
        update_job(
            job_id,
            task_id=task_id,
            step="polling",
            step_label="Video oluşturuluyor",
            poll_started_at=time.time(),
        )
        append_log(job_id, f"Task oluşturuldu: {task_id} ({resolution}, {duration}sn, {ratio})")

        final_task = kling3IO.poll_video_task(kling_session, tz_headers, task_id=task_id, poll_interval=5)
        result_urls = final_task.get("resultUrls") or []
        if not result_urls:
            raise RuntimeError(f"Video sonucu boş döndü: {json.dumps(final_task, ensure_ascii=False)}")

        update_job(
            job_id,
            step="download",
            step_label="Video indiriliyor",
            poll_finished_at=time.time(),
            result_urls=result_urls,
        )
        append_log(job_id, f"Video hazır: {result_urls[0]}")

        local_videos = []
        for idx, u in enumerate(result_urls, start=1):
            suffix = f"_{idx}" if len(result_urls) > 1 else ""
            out_name = f"{task_id}{suffix}.mp4"
            out_file = BASE_DIR / out_name
            kling3IO.download_video(kling_session, ua, u, out_file)
            local_videos.append(f"/videos/{out_name}")
            append_log(job_id, f"Dosya indirildi: {out_name}")

        try:
            cr = kling_session.get(
                f"{kling3IO.KLING_API_BASE}/api/credits/me",
                params={"sessionUserId": user_id, "verify": 1, "refresh": 1, "_": int(time.time() * 1000)},
                headers=tz_headers,
                timeout=20,
            )
            if cr.ok:
                update_job(job_id, credits=cr.json().get("credits"))
        except Exception:
            pass

        update_job(
            job_id,
            status="completed",
            step="done",
            step_label="Tamamlandı",
            finished_at=time.time(),
            local_videos=local_videos,
        )
    except Exception as exc:
        append_log(job_id, f"HATA: {exc}")
        update_job(
            job_id,
            status="failed",
            step="error",
            step_label="Hata oluştu",
            finished_at=time.time(),
            error=str(exc),
        )


# ---------------------------------------------------------------------------
# TEK KAYNAK İKON
# ---------------------------------------------------------------------------
APP_ICON_SVG = r"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">
  <defs>
    <linearGradient id="k1" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#2b2b31"/>
      <stop offset="1" stop-color="#0b0b0d"/>
    </linearGradient>
    <linearGradient id="k2" x1="0" y1="1" x2="1" y2="0">
      <stop offset="0" stop-color="#ff7a59"/>
      <stop offset="1" stop-color="#ffcc66"/>
    </linearGradient>
  </defs>
  <rect width="256" height="256" rx="64" fill="url(#k1)"/>
  <rect x="1.5" y="1.5" width="253" height="253" rx="62.5" fill="none"
        stroke="#ffffff" stroke-opacity="0.08" stroke-width="3"/>
  <path d="M84 70v116" stroke="url(#k2)" stroke-width="20" stroke-linecap="round"/>
  <path d="M108 128 170 74" stroke="url(#k2)" stroke-width="20" stroke-linecap="round"/>
  <path d="M108 128 174 182" stroke="url(#k2)" stroke-width="20" stroke-linecap="round"/>
</svg>"""

MANIFEST = {
    "id": "k3l",
    "name": "Kling 3",
    "short_name": "K3",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#0e0e12",
    "theme_color": "#0e0e12",
    "orientation": "any",
    "icons": [
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"},
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"},
    ],
}

_PNG_CACHE = {}


def render_icon_png(size=180):
    if size in _PNG_CACHE:
        return _PNG_CACHE[size]
    try:
        from io import BytesIO

        from PIL import Image, ImageDraw

        sc = 8
        s = size * sc
        img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)

        for y in range(s):
            t = y / s
            d.line(
                [(0, y), (s, y)],
                fill=(
                    int(43 + (11 - 43) * t),
                    int(43 + (11 - 43) * t),
                    int(49 + (13 - 49) * t),
                    255,
                ),
            )

        mask = Image.new("L", (s, s), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, s - 1, s - 1], radius=int(s * 0.25), fill=255)
        img.putalpha(mask)

        warm = (255, 140, 96, 255)
        w = int(s * 0.078)
        d.line([(int(s * 0.328), int(s * 0.273)), (int(s * 0.328), int(s * 0.727))], fill=warm, width=w)
        d.line([(int(s * 0.422), int(s * 0.5)), (int(s * 0.664), int(s * 0.289))], fill=(255, 170, 110, 255), width=w)
        d.line([(int(s * 0.422), int(s * 0.5)), (int(s * 0.68), int(s * 0.711))], fill=warm, width=w)

        out = img.resize((size, size), Image.LANCZOS)
        buf = BytesIO()
        out.save(buf, format="PNG")
        data = buf.getvalue()
        _PNG_CACHE[size] = data
        return data
    except Exception:
        _PNG_CACHE[size] = None
        return None


# ---------------------------------------------------------------------------
# ROUTES
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template_string(HTML_PAGE, proxy_default=kling3IO.PROXY_MODE)


@app.route("/icon.svg")
def app_icon_svg():
    return Response(APP_ICON_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=604800"})


@app.route("/favicon.ico")
def favicon():
    png = render_icon_png(64)
    if png:
        return Response(png, mimetype="image/png", headers={"Cache-Control": "public, max-age=604800"})
    return Response(APP_ICON_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=604800"})


@app.route("/apple-touch-icon.png")
@app.route("/icon-192.png")
def icon_png():
    size = 192 if request.path.endswith("192.png") else 180
    png = render_icon_png(size)
    if png:
        return Response(png, mimetype="image/png", headers={"Cache-Control": "public, max-age=604800"})
    return Response(APP_ICON_SVG, mimetype="image/svg+xml", headers={"Cache-Control": "public, max-age=604800"})


@app.route("/manifest.webmanifest")
def manifest():
    return Response(json.dumps(MANIFEST), mimetype="application/manifest+json")


@app.route("/api/generate", methods=["POST"])
def api_generate():
    prompt = (request.form.get("prompt") or "hello").strip()
    resolution = request.form.get("resolution", "480P")
    try:
        duration = int(request.form.get("duration", 6))
    except ValueError:
        duration = 6
    ratio = request.form.get("ratio", "adaptive")
    use_proxy = request.form.get("proxy_mode", "1") == "1"

    start_file_data = None
    if "start_image" in request.files and request.files["start_image"].filename:
        f = request.files["start_image"]
        start_file_data = (f.filename, f.mimetype or "image/png", f.read())

    end_file_data = None
    if "end_image" in request.files and request.files["end_image"].filename:
        f = request.files["end_image"]
        end_file_data = (f.filename, f.mimetype or "image/png", f.read())

    if start_file_data and end_file_data:
        mode_label = "Start + End"
    elif start_file_data:
        mode_label = "Start Frame"
    elif end_file_data:
        mode_label = "End Frame"
    else:
        mode_label = "Text to Video"

    job_id = str(uuid.uuid4())
    now = time.time()
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "step": "auth",
            "step_label": "Başlatılıyor...",
            "mode_label": mode_label,
            "prompt": prompt,
            "resolution": resolution,
            "duration": duration,
            "ratio": ratio,
            "created_at": now,
            "started_at": now,
            "finished_at": None,
            "poll_started_at": None,
            "poll_finished_at": None,
            "email": None,
            "credits": None,
            "task_id": None,
            "result_urls": [],
            "local_videos": [],
            "logs": [],
            "error": None,
        }
        if len(JOBS) > MAX_JOBS_KEPT:
            ordered = sorted(JOBS.values(), key=lambda x: x["created_at"])
            for old in ordered[: len(JOBS) - MAX_JOBS_KEPT]:
                if old["status"] in ("running", "queued"):
                    continue
                _delete_job_files(old)
                JOBS.pop(old["id"], None)

    threading.Thread(
        target=run_generation_job,
        args=(job_id, prompt, resolution, duration, ratio, use_proxy, start_file_data, end_file_data),
        daemon=True,
    ).start()
    return jsonify({"job_id": job_id})


@app.route("/api/jobs")
def api_jobs_list():
    with JOBS_LOCK:
        items = [serialize_job(j) for j in JOBS.values()]
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return jsonify({"jobs": items[:MAX_JOBS_KEPT]})


@app.route("/api/jobs/<job_id>")
def api_job_status(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Job bulunamadı"}), 404
        return jsonify(serialize_job(job))


def _delete_job_files(job):
    for rel in job.get("local_videos") or []:
        name = rel.rsplit("/", 1)[-1]
        fpath = BASE_DIR / name
        try:
            if fpath.is_file():
                fpath.unlink()
        except OSError:
            pass


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
def api_job_delete(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Job bulunamadı"}), 404
        if job["status"] in ("running", "queued"):
            return jsonify({"error": "Görev devam ediyor, şimdi kaldırılamaz"}), 409
        removed = JOBS.pop(job_id)
    _delete_job_files(removed)
    return jsonify({"ok": True, "deleted": job_id})


@app.route("/api/jobs", methods=["DELETE"])
def api_jobs_clear():
    removed_ids = []
    with JOBS_LOCK:
        for jid, job in list(JOBS.items()):
            if job["status"] in ("running", "queued"):
                continue
            removed_ids.append(jid)
            _delete_job_files(JOBS.pop(jid))
    return jsonify({"ok": True, "deleted": removed_ids})


@app.route("/videos/<path:filename>")
def serve_video(filename):
    return send_from_directory(BASE_DIR, filename)


# ---------------------------------------------------------------------------
# ARAYÜZ  (TAM RESPONSIVE — mobil + tablet + masaüstü)
# ---------------------------------------------------------------------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="dark">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, maximum-scale=5" />
<meta name="theme-color" content="#0e0e12" />
<meta name="color-scheme" content="dark light" />
<title>Kling 3</title>

<link rel="icon" type="image/svg+xml" href="/icon.svg" />
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png" />
<link rel="shortcut icon" href="/favicon.ico" />
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png" />
<link rel="manifest" href="/manifest.webmanifest" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-title" content="K3" />
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />

<script>try{var t=localStorage.getItem('k3t');if(t)document.documentElement.setAttribute('data-theme',t);else if(matchMedia('(prefers-color-scheme:light)').matches)document.documentElement.setAttribute('data-theme','light')}catch(e){}</script>

<style>
  /* ===================================================================
     TASARIM TOKENLARI
     =================================================================== */
  :root {
    --bg: #0e0e12;
    --bg-2: #17171d;
    --bg-3: #1f1f27;
    --bg-glass: rgba(23, 23, 29, 0.72);
    --ln: rgba(255, 255, 255, 0.07);
    --ln-2: rgba(255, 255, 255, 0.14);
    --tx: #f5f5f7;
    --tx-2: #a1a1ad;
    --tx-3: #6a6a78;
    --ac: #ff8a5b;
    --ac-2: #ffc46b;
    --ac-ink: #1a0f08;
    --ok: #34d399;
    --err: #ff6b6b;
    --glow: 0 18px 50px color-mix(in srgb, var(--ac) 30%, transparent);
    --sb: env(safe-area-inset-bottom, 0px);
    --st: env(safe-area-inset-top, 0px);
    --sl: env(safe-area-inset-left, 0px);
    --sr: env(safe-area-inset-right, 0px);
    --gut: clamp(12px, 3.6vw, 20px);
    --r-card: clamp(18px, 4.2vw, 24px);
    --r-in: clamp(13px, 3.4vw, 17px);
    --tap: 44px;
    --sans: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Inter', 'Segoe UI', Roboto, system-ui, sans-serif;
    --mono: ui-monospace, 'SF Mono', 'JetBrains Mono', Menlo, monospace;
  }
  html[data-theme="light"] {
    --bg: #f2f3f7;
    --bg-2: #ffffff;
    --bg-3: #eaecf2;
    --bg-glass: rgba(255, 255, 255, 0.78);
    --ln: rgba(10, 10, 20, 0.08);
    --ln-2: rgba(10, 10, 20, 0.16);
    --tx: #0c0c14;
    --tx-2: #5b5b6b;
    --tx-3: #9595a6;
    --ac: #f4692f;
    --ac-2: #f7a53d;
    --ac-ink: #ffffff;
    --ok: #0f9d58;
    --err: #e5484d;
    --glow: 0 18px 40px color-mix(in srgb, var(--ac) 26%, transparent);
  }

  /* ===================================================================
     RESET + TAŞMA KONTROLÜ
     =================================================================== */
  *, *::before, *::after { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html { -webkit-text-size-adjust: 100%; }

  html, body {
    margin: 0; padding: 0;
    width: 100%;
    max-width: 100%;
    overflow-x: hidden;
    overflow-x: clip;
  }
  html { overflow-y: auto; scroll-behavior: auto; }

  body {
    min-height: 100vh;
    min-height: 100dvh;
    min-height: -webkit-fill-available;
    background: var(--bg);
    color: var(--tx);
    font-family: var(--sans);
    font-size: clamp(13.5px, 3.6vw, 16px);
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    overscroll-behavior-y: none;
    background-image:
      radial-gradient(60vw 60vw at 8% -10%, color-mix(in srgb, var(--ac) 14%, transparent), transparent 70%),
      radial-gradient(50vw 50vw at 100% 0%, color-mix(in srgb, var(--ac-2) 10%, transparent), transparent 72%);
    background-repeat: no-repeat;
    -webkit-overflow-scrolling: touch;
  }
  /* Her eleman kendi alanına hapsolur — dışarı taşma imkânsız */
  body * { min-width: 0; max-width: 100%; }

  button, input, textarea, select { font: inherit; color: inherit; }
  button { touch-action: manipulation; cursor: pointer; }
  a { color: inherit; text-decoration: none; }
  img, video, svg { display: block; max-width: 100%; }
  ::selection { background: var(--ac); color: var(--ac-ink); }
  ::-webkit-scrollbar { width: 0; height: 0; }

  /* Uzun kelimeler asla taşmaz */
  .brand b, .jp, .jm, .smsg .h, .smsg .p, .logs, .tg, .empty .h, .empty .p {
    overflow-wrap: anywhere;
    word-break: break-word;
  }

  /* ===================================================================
     SHELL
     =================================================================== */
  .app {
    min-height: 100vh;
    min-height: 100dvh;
    min-height: -webkit-fill-available;
    width: 100%;
    display: flex;
    flex-direction: column;
    padding-left: var(--sl);
    padding-right: var(--sr);
  }

  /* ===================================================================
     HEADER
     =================================================================== */
  .bar {
    position: sticky; top: 0; z-index: 50;
    padding-top: var(--st);
    background: var(--bg-glass);
    backdrop-filter: saturate(180%) blur(26px);
    -webkit-backdrop-filter: saturate(180%) blur(26px);
    border-bottom: 1px solid var(--ln);
  }
  .bar-in {
    width: 100%;
    max-width: 1180px;
    margin: 0 auto;
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 9px var(--gut);
    min-height: 54px;
  }
  .mark {
    width: clamp(28px, 8vw, 34px);
    height: clamp(28px, 8vw, 34px);
    border-radius: 27%;
    flex: 0 0 auto;
    box-shadow: 0 6px 18px color-mix(in srgb, var(--ac) 26%, transparent);
  }
  .brand {
    display: flex; flex-direction: column;
    flex: 1 1 auto;
    min-width: 0;
  }
  .brand b {
    font-size: clamp(13.5px, 3.9vw, 15px);
    font-weight: 700; letter-spacing: -0.02em; line-height: 1.15;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .brand span {
    font-family: var(--mono);
    font-size: clamp(8px, 2.4vw, 9.5px);
    color: var(--tx-3);
    letter-spacing: 0.06em;
    text-transform: uppercase;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .bar-right {
    display: flex; align-items: center; gap: 8px;
    flex: 0 0 auto;
  }

  .pill {
    display: inline-flex; align-items: center; gap: 6px;
    height: 34px;
    padding: 0 11px;
    border-radius: 11px;
    background: var(--bg-2);
    border: 1px solid var(--ln);
    font-family: var(--mono);
    font-size: clamp(10.5px, 2.9vw, 12px);
    font-weight: 500;
    color: var(--tx-2);
    max-width: 44vw;
  }
  .pill b {
    color: var(--tx); font-weight: 600;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .led { width: 7px; height: 7px; border-radius: 50%; background: var(--tx-3); flex: 0 0 auto; }
  .led.live { background: var(--ac); animation: blink 1.3s ease-in-out infinite; }
  .led.ok { background: var(--ok); }
  .led.bad { background: var(--err); }
  @keyframes blink { 50% { opacity: .25; } }

  .btn-i {
    width: 40px; height: 40px;
    flex: 0 0 auto;
    display: grid; place-items: center;
    border-radius: 12px;
    border: 1px solid var(--ln);
    background: var(--bg-2);
    color: var(--tx-2);
    transition: transform .14s cubic-bezier(.3,1.3,.5,1), color .15s ease,
                border-color .15s ease, background .15s ease;
  }
  .btn-i svg { width: 18px; height: 18px; }
  .btn-i:active { transform: scale(.9); }
  @media (hover: hover) {
    .btn-i:hover { color: var(--tx); border-color: var(--ln-2); }
    .btn-i.bad:hover { color: var(--err); border-color: var(--err); }
    .btn-i.good:hover { color: var(--ac); border-color: var(--ac); }
  }

  /* Desktop rail (tablet+) */
  .rail { display: none; }
  @media (min-width: 760px) {
    .rail {
      display: flex; align-items: center; gap: 4px;
      margin-left: 10px; padding: 4px;
      border-radius: 15px;
      background: var(--bg-2);
      border: 1px solid var(--ln);
      flex: 0 0 auto;
    }
    .rail button {
      position: relative;
      width: 44px; height: 36px;
      display: grid; place-items: center;
      border: 0; border-radius: 11px;
      background: transparent; color: var(--tx-3);
      transition: background .18s ease, color .18s ease;
    }
    .rail button svg { width: 18px; height: 18px; }
    .rail button:hover { color: var(--tx-2); }
    .rail button.on { background: var(--tx); color: var(--bg); }
    .rail button .n {
      position: absolute; top: 2px; right: 4px;
      min-width: 15px; height: 15px; padding: 0 4px;
      border-radius: 99px;
      background: var(--ac); color: var(--ac-ink);
      font: 700 9px/15px var(--mono); text-align: center;
    }
  }

  /* ===================================================================
     WRAP / VIEW
     =================================================================== */
  .wrap {
    flex: 1 1 auto;
    width: 100%;
    max-width: 1180px;
    margin: 0 auto;
    padding: var(--gut);
    padding-bottom: calc(96px + var(--sb));
    min-width: 0;
  }
  @media (min-width: 760px) {
    .wrap { padding-bottom: 36px; }
  }

  .view { display: none; }
  .view.on { display: block; animation: enter .26s cubic-bezier(.2,.8,.3,1); }
  @keyframes enter { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }

  /* ===================================================================
     CARD + ROW
     =================================================================== */
  .card {
    background: var(--bg-2);
    border: 1px solid var(--ln);
    border-radius: var(--r-card);
    overflow: hidden;
    box-shadow: 0 10px 34px rgba(0,0,0,.22);
    width: 100%;
  }
  html[data-theme="light"] .card { box-shadow: 0 8px 26px rgba(16,24,40,.07); }

  .row {
    padding: clamp(13px, 3.6vw, 16px);
    border-bottom: 1px solid var(--ln);
    width: 100%;
  }
  .row:last-child { border-bottom: 0; }

  .label {
    display: block;
    margin-bottom: 9px;
    font-family: var(--mono);
    font-size: clamp(9.5px, 2.6vw, 10.5px);
    font-weight: 600;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--tx-3);
  }

  /* ===================================================================
     TEXTAREA
     =================================================================== */
  .ta-wrap { position: relative; width: 100%; }
  textarea {
    display: block;
    width: 100%;
    min-height: clamp(104px, 26vw, 124px);
    max-height: 40vh;
    resize: vertical;
    padding: 14px 14px 28px;
    border-radius: var(--r-in);
    border: 1px solid var(--ln);
    background: var(--bg-3);
    font-size: 16px;            /* iOS'ta otomatik zoom'u engeller */
    line-height: 1.58;
    outline: none;
    transition: border-color .18s ease, box-shadow .18s ease, background .18s ease;
  }
  @media (max-width: 380px) { textarea { font-size: 15px; } }
  textarea::placeholder { color: var(--tx-3); }
  textarea:focus {
    border-color: var(--ac);
    background: var(--bg-2);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--ac) 18%, transparent);
  }
  .ta-n {
    position: absolute; right: 12px; bottom: 8px;
    font-family: var(--mono);
    font-size: 10.5px;
    color: var(--tx-3);
    pointer-events: none;
  }

  /* ===================================================================
     SEGMENTED — 3 kolon ızgarada asla taşmaz
     =================================================================== */
  .seg {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 4px;
    padding: 4px;
    border-radius: var(--r-in);
    background: var(--bg-3);
    width: 100%;
  }
  .seg button {
    width: 100%;
    min-width: 0;
    min-height: var(--tap);
    padding: 6px 4px;
    border: 0;
    border-radius: calc(var(--r-in) - 4px);
    background: transparent;
    color: var(--tx-2);
    font-size: clamp(12px, 3.4vw, 13.5px);
    font-weight: 600;
    letter-spacing: -0.01em;
    line-height: 1.2;
    text-align: center;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    transition: background .18s ease, color .18s ease, transform .12s ease, box-shadow .2s ease;
  }
  .seg button:active { transform: scale(.96); }
  .seg button.on {
    background: var(--bg-2);
    color: var(--tx);
    box-shadow: 0 2px 12px rgba(0,0,0,.35);
  }
  html[data-theme="light"] .seg button.on { box-shadow: 0 2px 8px rgba(0,0,0,.09); }
  @media (hover: hover) {
    .seg button:hover:not(.on) { color: var(--tx); }
  }
  @media (max-width: 340px) {
    .seg button { font-size: 11.5px; padding: 6px 2px; }
  }

  /* ===================================================================
     RANGE — mobilde taşma düzeltildi
     =================================================================== */
  .dur {
    display: flex;
    align-items: center;
    gap: clamp(10px, 3vw, 15px);
    width: 100%;
  }
  .dur b {
    flex: 0 0 auto;
    min-width: clamp(44px, 12vw, 54px);
    font-size: clamp(24px, 8vw, 34px);
    font-weight: 700;
    letter-spacing: -0.045em;
    font-variant-numeric: tabular-nums;
    line-height: 1;
    white-space: nowrap;
  }
  .dur b i {
    font-family: var(--mono);
    font-style: normal;
    font-size: clamp(10px, 2.8vw, 12px);
    font-weight: 500;
    color: var(--tx-3);
    margin-left: 1px;
  }
  input[type=range] {
    -webkit-appearance: none; appearance: none;
    flex: 1 1 auto;
    width: 100%;
    min-width: 0;
    height: 34px;
    background: transparent;
    outline: none;
    touch-action: pan-y;
    margin: 0;
  }
  input[type=range]::-webkit-slider-runnable-track {
    height: 4px; border-radius: 99px;
    background: linear-gradient(90deg, var(--ac) var(--p,30%), var(--ln-2) var(--p,30%));
  }
  input[type=range]::-webkit-slider-thumb {
    -webkit-appearance: none; appearance: none;
    width: 26px; height: 26px; margin-top: -11px;
    border-radius: 50%;
    background: var(--bg-2);
    border: 3px solid var(--ac);
    box-shadow: 0 3px 12px color-mix(in srgb, var(--ac) 45%, transparent);
  }
  input[type=range]::-moz-range-track { height: 4px; border-radius: 99px; background: var(--ln-2); }
  input[type=range]::-moz-range-progress { height: 4px; border-radius: 99px; background: var(--ac); }
  input[type=range]::-moz-range-thumb {
    width: 26px; height: 26px; border-radius: 50%;
    background: var(--bg-2);
    border: 3px solid var(--ac);
  }

  /* ===================================================================
     DROPS
     =================================================================== */
  .drops {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: clamp(8px, 2.6vw, 10px);
    width: 100%;
  }
  .drop {
    position: relative;
    overflow: hidden;
    height: clamp(104px, 30vw, 130px);
    border-radius: var(--r-in);
    border: 1.5px dashed var(--ln-2);
    background: var(--bg-3);
    display: grid;
    place-items: center;
    cursor: pointer;
    transition: border-color .18s ease, background .18s ease, transform .12s ease;
  }
  .drop:active { transform: scale(.98); }
  @media (hover: hover) {
    .drop:hover, .drop.over {
      border-color: var(--ac);
      background: color-mix(in srgb, var(--ac) 7%, var(--bg-3));
    }
  }
  .drop.over {
    border-color: var(--ac);
    background: color-mix(in srgb, var(--ac) 7%, var(--bg-3));
  }
  .drop input { display: none; }
  .drop .plus {
    width: clamp(34px, 10vw, 38px);
    height: clamp(34px, 10vw, 38px);
    border-radius: 34%;
    display: grid; place-items: center;
    background: var(--bg-2);
    color: var(--tx-3);
    border: 1px solid var(--ln);
    transition: color .18s ease, border-color .18s ease;
  }
  .drop:hover .plus, .drop.over .plus { color: var(--ac); border-color: var(--ac); }
  .drop .plus svg { width: 18px; height: 18px; }
  .drop img {
    position: absolute; inset: 0;
    width: 100%; height: 100%;
    object-fit: cover;
  }
  .drop .cap {
    position: absolute; left: 8px; bottom: 7px; z-index: 3;
    padding: 3px 7px;
    border-radius: 7px;
    background: rgba(11,11,13,.78);
    color: #fff;
    font-family: var(--mono);
    font-size: clamp(8.5px, 2.4vw, 9.5px);
    letter-spacing: .05em;
    backdrop-filter: blur(8px);
    max-width: calc(100% - 16px);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .drop .x {
    position: absolute; top: 6px; right: 6px; z-index: 4;
    width: 28px; height: 28px;
    border-radius: 50%;
    display: grid; place-items: center;
    border: 0;
    background: rgba(11,11,13,.82);
    color: #fff;
    backdrop-filter: blur(8px);
  }
  .drop .x svg { width: 13px; height: 13px; }

  /* ===================================================================
     SWITCH ROW — dar ekranda yazı sıkışmaz
     =================================================================== */
  .sw-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: clamp(10px, 3vw, 14px);
    width: 100%;
  }
  .sw-row .lb {
    display: flex;
    align-items: center;
    gap: 10px;
    color: var(--tx-2);
    flex: 1 1 auto;
    min-width: 0;
  }
  .sw-row .lb > svg {
    width: 19px; height: 19px;
    color: var(--tx-3);
    flex: 0 0 auto;
  }
  .sw-row .lb > span { min-width: 0; }
  .sw-row .lb b {
    display: block;
    font-size: clamp(13px, 3.5vw, 13.5px);
    font-weight: 600;
    color: var(--tx);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .sw-row .lb small {
    display: block;
    font-size: clamp(10.5px, 2.9vw, 11px);
    color: var(--tx-3);
    font-weight: 400;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .sw { position: relative; width: 50px; height: 30px; flex: 0 0 auto; }
  .sw input { opacity: 0; width: 0; height: 0; position: absolute; }
  .sw i {
    position: absolute; inset: 0;
    border-radius: 99px;
    background: var(--ln-2);
    cursor: pointer;
    transition: background .22s ease;
  }
  .sw i::after {
    content: "";
    position: absolute; top: 3px; left: 3px;
    width: 24px; height: 24px;
    border-radius: 50%;
    background: #fff;
    box-shadow: 0 1px 4px rgba(0,0,0,.35);
    transition: transform .22s cubic-bezier(.3,1.35,.55,1);
  }
  .sw input:checked + i { background: linear-gradient(135deg, var(--ac), var(--ac-2)); }
  .sw input:checked + i::after { transform: translateX(20px); }

  /* ===================================================================
     CTA
     =================================================================== */
  .cta {
    width: 100%;
    min-height: 58px;
    display: flex; align-items: center; justify-content: center; gap: 10px;
    padding: 12px 18px;
    border: 0;
    border-radius: clamp(16px, 4.4vw, 20px);
    background: linear-gradient(135deg, var(--ac), var(--ac-2));
    color: var(--ac-ink);
    font-size: clamp(15px, 4.2vw, 16px);
    font-weight: 700;
    letter-spacing: -0.01em;
    box-shadow: var(--glow);
    transition: transform .15s cubic-bezier(.3,1.2,.5,1), box-shadow .2s ease, opacity .2s ease;
  }
  .cta span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .cta svg { width: 19px; height: 19px; flex: 0 0 auto; }
  .cta:disabled { opacity: .45; cursor: not-allowed; box-shadow: none; }
  @media (hover: hover) {
    .cta:hover:not(:disabled) { transform: translateY(-2px); }
  }
  .cta:active:not(:disabled) { transform: scale(.98); }

  /* ===================================================================
     ANA IZGARA — mobil tek kolon, desktop 2 kolon
     =================================================================== */
  .cols {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: clamp(12px, 3.2vw, 20px);
    align-items: start;
    width: 100%;
  }
  @media (min-width: 860px) {
    .cols { grid-template-columns: minmax(0, 1fr) minmax(340px, 400px); }
  }
  .stack {
    display: flex;
    flex-direction: column;
    gap: clamp(12px, 3vw, 14px);
    min-width: 0;
    width: 100%;
  }

  /* ===================================================================
     SCREEN (video önizleme)
     =================================================================== */
  .screen {
    position: relative;
    overflow: hidden;
    border-radius: var(--r-card);
    background: #050506;
    border: 1px solid var(--ln);
    width: 100%;
    aspect-ratio: 16 / 10;
    display: grid;
    place-items: center;
    min-height: 0;
  }
  @media (min-width: 860px) { .screen { aspect-ratio: 4 / 3; } }

  .screen video {
    position: absolute; inset: 0;
    width: 100%; height: 100%;
    object-fit: contain;
    background: #000;
  }
  .ring {
    width: 44px; height: 44px; margin: 0 auto 14px;
    border-radius: 50%;
    border: 3px solid rgba(255,255,255,.09);
    border-top-color: var(--ac);
    animation: spin .8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  .smsg {
    text-align: center;
    padding: clamp(16px, 4vw, 22px);
    max-width: 100%;
    width: 100%;
  }
  .smsg .h {
    font-size: clamp(14px, 3.9vw, 16px);
    font-weight: 700;
    color: #fafafa;
    letter-spacing: -0.02em;
    padding: 0 4px;
  }
  .smsg .p {
    font-size: clamp(11.5px, 3.1vw, 12px);
    color: rgba(250,250,250,.5);
    margin-top: 4px;
    padding: 0 4px;
  }
  .idle {
    width: clamp(50px, 14vw, 58px);
    height: clamp(50px, 14vw, 58px);
    margin: 0 auto 14px;
    border-radius: 32%;
    display: grid; place-items: center;
    background: rgba(255,255,255,.05);
    border: 1px solid rgba(255,255,255,.09);
    color: rgba(255,255,255,.42);
  }
  .idle svg { width: 24px; height: 24px; }

  /* ===================================================================
     STEP TRACK
     =================================================================== */
  .track { display: flex; gap: 6px; width: 100%; }
  .track i {
    flex: 1 1 0;
    min-width: 0;
    height: 3px;
    border-radius: 99px;
    background: var(--ln);
    transition: background .35s ease;
  }
  .track i.ok { background: var(--ac); }
  .track i.on {
    background: linear-gradient(90deg, var(--ac), var(--ac-2));
    animation: blink 1.1s ease-in-out infinite;
  }

  /* ===================================================================
     JOB KARTLARI
     =================================================================== */
  .jlist {
    display: flex;
    flex-direction: column;
    gap: clamp(9px, 2.6vw, 10px);
    width: 100%;
  }
  .jcard {
    display: flex;
    align-items: center;
    gap: clamp(9px, 2.8vw, 11px);
    padding: clamp(11px, 3.2vw, 13px);
    border-radius: clamp(15px, 4vw, 18px);
    border: 1px solid var(--ln);
    background: var(--bg-2);
    width: 100%;
    min-width: 0;
    transition: border-color .16s ease, background .16s ease, transform .12s ease;
  }
  .jcard:active { transform: scale(.99); }
  .jcard.on {
    border-color: var(--ac);
    background: color-mix(in srgb, var(--ac) 7%, var(--bg-2));
  }
  .jmain { flex: 1 1 auto; min-width: 0; }

  .jtagrow {
    display: flex;
    align-items: center;
    gap: 5px;
    margin-bottom: 5px;
    flex-wrap: wrap;          /* mobilde alt satıra geçer, taşmaz */
    min-width: 0;
  }
  .jp {
    font-size: clamp(12.5px, 3.5vw, 13.5px);
    font-weight: 500;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    min-width: 0;
  }
  .jm {
    font-family: var(--mono);
    font-size: clamp(10px, 2.8vw, 10.5px);
    color: var(--tx-3);
    margin-top: 4px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
    min-width: 0;
  }

  .tg {
    font-family: var(--mono);
    font-size: clamp(9px, 2.5vw, 10px);
    font-weight: 500;
    padding: 3px 7px;
    border-radius: 6px;
    background: var(--bg-3);
    color: var(--tx-2);
    white-space: nowrap;
    flex: 0 0 auto;
    max-width: 100%;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .tg.running { background: color-mix(in srgb, var(--ac) 18%, transparent); color: var(--ac); }
  .tg.completed { background: color-mix(in srgb, var(--ok) 18%, transparent); color: var(--ok); }
  .tg.failed { background: color-mix(in srgb, var(--err) 18%, transparent); color: var(--err); }

  .sq {
    width: 42px; height: 42px;
    flex: 0 0 auto;
    display: grid; place-items: center;
    border-radius: 12px;
    border: 1px solid var(--ln);
    background: var(--bg-2);
    color: var(--tx-3);
    transition: all .15s ease;
  }
  .sq svg { width: 16px; height: 16px; }
  .sq:hover, .sq:active { color: var(--tx); border-color: var(--ln-2); }
  .sq.bad:hover, .sq.bad:active { color: var(--err); border-color: var(--err); }
  .sq.good:hover, .sq.good:active { color: var(--ac); border-color: var(--ac); }
  .sq[disabled] { opacity: .35; cursor: not-allowed; }

  /* ===================================================================
     LOGLAR
     =================================================================== */
  .logs {
    max-height: clamp(130px, 26vh, 172px);
    overflow-y: auto;
    overflow-x: hidden;
    padding: 11px 12px;
    border-radius: var(--r-in);
    border: 1px solid var(--ln);
    background: var(--bg-3);
    font-family: var(--mono);
    font-size: clamp(10px, 2.8vw, 10.5px);
    line-height: 1.7;
    color: var(--tx-2);
    overflow-wrap: anywhere;
    -webkit-overflow-scrolling: touch;
    overscroll-behavior: contain;
  }
  .logs .e { color: var(--err); }

  /* ===================================================================
     GALERİ
     =================================================================== */
  .ggrid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: clamp(10px, 2.8vw, 12px);
    width: 100%;
  }
  @media (min-width: 520px) {
    .ggrid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  @media (min-width: 980px) {
    .ggrid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  }
  .gcard {
    background: var(--bg-2);
    border: 1px solid var(--ln);
    border-radius: var(--r-card);
    overflow: hidden;
    width: 100%;
    min-width: 0;
  }
  .gvid {
    display: block;
    width: 100%;
    aspect-ratio: 16 / 9;
    background: #000;
    object-fit: contain;
  }
  .gbody {
    padding: clamp(11px, 3vw, 13px);
    display: flex;
    flex-direction: column;
    gap: 10px;
    min-width: 0;
  }
  .gbody .sq {
    width: 100%;
    height: 42px;
    border-radius: 12px;
  }

  /* ===================================================================
     EMPTY STATE
     =================================================================== */
  .empty { text-align: center; padding: clamp(34px, 9vw, 46px) clamp(14px, 4vw, 18px); }
  .empty .ic {
    width: clamp(50px, 14vw, 58px);
    height: clamp(50px, 14vw, 58px);
    margin: 0 auto 14px;
    border-radius: 32%;
    display: grid; place-items: center;
    background: var(--bg-3);
    border: 1px solid var(--ln);
    color: var(--tx-3);
  }
  .empty .ic svg { width: 24px; height: 24px; }
  .empty .h { font-size: clamp(14px, 3.9vw, 15px); font-weight: 700; letter-spacing: -0.01em; }
  .empty .p { font-size: clamp(11.5px, 3.2vw, 12.5px); color: var(--tx-3); margin-top: 5px; }

  /* ===================================================================
     BÖLÜM BAŞLIKLARI
     =================================================================== */
  .sec-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    margin: 2px 2px 4px 2px;
    width: 100%;
  }
  .sec-head > div { min-width: 0; }
  .sec-head .t {
    font-size: clamp(17px, 5vw, 20px);
    font-weight: 700;
    letter-spacing: -0.025em;
    line-height: 1.2;
  }
  .sec-head .s {
    font-size: clamp(11px, 3vw, 12px);
    color: var(--tx-3);
    margin-top: 2px;
  }

  /* ===================================================================
     BOTTOM NAV (mobil)
     =================================================================== */
  .nav {
    position: fixed;
    left: 0; right: 0; bottom: 0;
    z-index: 60;
    display: flex;
    gap: 4px;
    padding: 5px 5px calc(5px + var(--sb));
    border-radius: 20px 20px 0 0;
    background: var(--bg-glass);
    border: 1px solid var(--ln);
    border-bottom: 0;
    backdrop-filter: saturate(180%) blur(26px);
    -webkit-backdrop-filter: saturate(180%) blur(26px);
    box-shadow: 0 -8px 30px rgba(0,0,0,.35);
  }
  @media (min-width: 760px) { .nav { display: none; } }
  .nav button {
    flex: 1 1 0;
    min-width: 0;
    position: relative;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 3px;
    height: 54px;
    padding: 0 2px;
    border: 0;
    border-radius: 15px;
    background: transparent;
    color: var(--tx-3);
    font-size: clamp(9.5px, 2.7vw, 11px);
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    transition: background .18s ease, color .18s ease;
  }
  .nav button svg { width: 20px; height: 20px; flex: 0 0 auto; }
  .nav button.on {
    background: color-mix(in srgb, var(--ac) 14%, transparent);
    color: var(--ac);
  }
  .nav button .n {
    position: absolute; top: 5px;
    left: calc(50% + 6px);
    min-width: 16px; height: 16px; padding: 0 4px;
    border-radius: 99px;
    background: var(--ac); color: var(--ac-ink);
    font: 700 9px/16px var(--mono);
    text-align: center;
  }

  /* ===================================================================
     TOAST
     =================================================================== */
  .toast {
    position: fixed;
    left: 50%;
    top: calc(var(--st) + 62px);
    z-index: 80;
    min-width: 140px;
    max-width: min(90vw, 360px);
    padding: 11px 16px;
    border-radius: 15px;
    background: var(--bg-2);
    border: 1px solid var(--ln-2);
    box-shadow: 0 14px 40px rgba(0,0,0,.42);
    font-size: clamp(12px, 3.3vw, 13px);
    font-weight: 500;
    text-align: center;
    color: var(--tx);
    opacity: 0;
    visibility: hidden;
    transform: translateX(-50%) translateY(-14px) scale(.96);
    transition: opacity .24s ease, transform .26s cubic-bezier(.2,1.1,.4,1), visibility .24s;
    pointer-events: none;
  }
  .toast.show { opacity: 1; visibility: visible; transform: translateX(-50%) translateY(0) scale(1); }
  .toast.bad { border-color: color-mix(in srgb, var(--err) 55%, transparent); color: var(--err); }
  .toast.ok { border-color: color-mix(in srgb, var(--ok) 50%, transparent); }
  .toast .t { font-weight: 700; }
  .toast .s { font-size: 12px; font-weight: 400; color: var(--tx-2); margin-top: 2px; }

  /* ===================================================================
     MOBİL İNCE AYARLAR (< 760px)
     =================================================================== */
  @media (max-width: 759px) {
    .cols { display: flex; flex-direction: column; gap: 12px; }
    .cols > .stack:first-child { order: 2; }
    .cols > .stack:last-child { order: 1; }
    .stack { gap: 12px; }
    /* Ekran yüksekliği pencere bazlı: klavye açılınca da sığar */
    .screen { aspect-ratio: 16 / 10; height: auto; max-height: 44vh; }
    .screen video { object-fit: contain; }
  }

  /* ===================================================================
     KÜÇÜK TELEFON (≤ 420px)
     =================================================================== */
  @media (max-width: 420px) {
    .bar-in { padding: 8px 12px; gap: 7px; }
    .brand span { display: none; }
    .pill { height: 32px; padding: 0 9px; max-width: 40vw; }
    .pill b { max-width: 56px; }
    .btn-i { width: 36px; height: 36px; border-radius: 11px; }
    .btn-i svg { width: 17px; height: 17px; }
    .mark { width: 28px; height: 28px; }
    .drop { height: 108px; }
    .sq { width: 40px; height: 40px; }
  }

  /* ===================================================================
     ÇOK KÜÇÜK (≤ 340px) — iPhone SE / Galaxy Fold kapalı
     =================================================================== */
  @media (max-width: 340px) {
    :root { --gut: 10px; }
    .bar-in { padding: 7px 10px; gap: 6px; }
    .pill { padding: 0 8px; height: 30px; font-size: 10px; }
    .pill b { max-width: 44px; }
    .btn-i { width: 34px; height: 34px; }
    .drops { gap: 7px; }
    .drop { height: 96px; }
    .drop .cap { font-size: 8px; padding: 2px 5px; }
    .dur b { font-size: 22px; min-width: 40px; }
    .nav button { height: 50px; font-size: 9px; }
    .nav button svg { width: 18px; height: 18px; }
    .jtagrow { gap: 4px; }
    .tg { font-size: 8.5px; padding: 2px 5px; }
  }

  /* ===================================================================
     YATAY TELEFON (landscape, yükseklik az)
     =================================================================== */
  @media (max-width: 900px) and (orientation: landscape) and (max-height: 500px) {
    .screen { max-height: 68vh; }
    .wrap { padding-bottom: calc(84px + var(--sb)); }
    .nav button { height: 46px; }
    .nav button svg { width: 18px; height: 18px; }
  }

  /* ===================================================================
     BÜYÜK MASAÜSTÜ
     =================================================================== */
  @media (min-width: 1300px) {
    .wrap { max-width: 1240px; }
    .bar-in { max-width: 1240px; }
    .cols { grid-template-columns: minmax(0, 1fr) 420px; gap: 24px; }
  }

  /* ===================================================================
     HAREKET AZALTMA
     =================================================================== */
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: .001ms !important;
      animation-iteration-count: 1 !important;
      transition-duration: .001ms !important;
    }
  }
</style>
</head>
<body>
<div class="app">
  <header class="bar">
    <div class="bar-in">
      <img class="mark" src="/icon.svg" alt="Kling 3" />
      <div class="brand">
        <b>Kling 3</b>
        <span>Video Studio</span>
      </div>
      <nav class="rail" id="rail">
        <button data-view="create" class="on" title="Oluştur" aria-label="Oluştur">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m13 2-9 10h7l-1 8 9-10h-7z"/></svg>
        </button>
        <button data-view="tasks" title="Görevler" aria-label="Görevler">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 3H5a2 2 0 0 0-2 2v4"/><path d="M9 3h6"/><path d="M9 3v18"/><path d="M9 21h6"/><path d="M9 12h12"/><path d="M21 21v-6"/></svg>
          <span class="n" id="badgeRail" hidden>0</span>
        </button>
        <button data-view="gallery" title="Galeri" aria-label="Galeri">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="16" rx="2"/><circle cx="8" cy="10" r="2"/><path d="m2 18 6-5 4 4 3-2 5 4"/></svg>
        </button>
      </nav>
      <div class="bar-right">
        <div class="pill" id="statusPill"><span class="led" id="statusLed"></span><b id="statusText">Hazır</b></div>
        <button class="btn-i good" id="themeBtn" title="Tema" aria-label="Tema değiştir">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
        </button>
      </div>
    </div>
  </header>

  <main class="wrap">

    <!-- ============ CREATE VIEW ============ -->
    <section class="view on" id="view-create">
      <div class="cols">
        <div class="stack">
          <div class="card">
            <div class="row">
              <span class="label">Prompt</span>
              <div class="ta-wrap">
                <textarea id="prompt" placeholder="Bir güneşli sahilde yürüyen kadın, sinematik ışık, yavaş hareket..." rows="4"></textarea>
                <span class="ta-n" id="cnt">0</span>
              </div>
            </div>
            <div class="row">
              <span class="label">Çözünürlük</span>
              <div class="seg" id="resSeg">
                <button data-v="480P" class="on">480P</button>
                <button data-v="720P">720P</button>
                <button data-v="1080P">1080P</button>
              </div>
            </div>
            <div class="row">
              <span class="label">Süre</span>
              <div class="dur">
                <b><span id="durVal">6</span><i>sn</i></b>
                <input type="range" id="durRange" min="3" max="10" step="1" value="6" aria-label="Süre" />
              </div>
            </div>
            <div class="row">
              <span class="label">Oran</span>
              <div class="seg" id="ratioSeg">
                <button data-v="16:9" class="on">16:9</button>
                <button data-v="9:16">9:16</button>
                <button data-v="1:1">1:1</button>
              </div>
            </div>
            <div class="row">
              <span class="label">Görseller (opsiyonel)</span>
              <div class="drops">
                <label class="drop" id="dropStart">
                  <input type="file" id="startImg" accept="image/*" />
                  <span class="plus">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
                  </span>
                  <span class="cap">BAŞLANGIÇ</span>
                </label>
                <label class="drop" id="dropEnd">
                  <input type="file" id="endImg" accept="image/*" />
                  <span class="plus">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
                  </span>
                  <span class="cap">BİTİŞ</span>
                </label>
              </div>
            </div>
            <div class="row">
              <div class="sw-row">
                <span class="lb">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>
                  <span>
                    <b>Proxy Mode</b>
                    <small>socks5h -rotate</small>
                  </span>
                </span>
                <label class="sw"><input type="checkbox" id="proxyToggle" /><i></i></label>
              </div>
            </div>
          </div>

          <button class="cta" id="genBtn">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m13 2-9 10h7l-1 8 9-10h-7z"/></svg>
            <span>Video Oluştur</span>
          </button>
        </div>

        <div class="stack">
          <div class="screen" id="screen">
            <div class="smsg">
              <div class="idle">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m10 9 5 3-5 3z"/></svg>
              </div>
              <div class="h" id="screenTitle">Hazır</div>
              <div class="p" id="screenSub">Prompt yaz ve oluştur</div>
            </div>
          </div>

          <div class="card">
            <div class="row">
              <div class="track" id="track">
                <i></i><i></i><i></i><i></i><i></i>
              </div>
              <div class="jm" style="margin-top:10px" id="stepText">Bekliyor</div>
            </div>
            <div class="row">
              <span class="label">Loglar</span>
              <div class="logs" id="logsBox"></div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <!-- ============ TASKS VIEW ============ -->
    <section class="view" id="view-tasks">
      <div class="stack">
        <div class="sec-head">
          <div>
            <div class="t">Görevler</div>
            <div class="s" id="tasksMeta">0 görev</div>
          </div>
          <button class="btn-i bad" id="clearAll" title="Tümünü temizle" aria-label="Tümünü temizle">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="m19 6-1 14H6L5 6"/></svg>
          </button>
        </div>
        <div class="jlist" id="jobList"></div>
        <div class="card empty" id="tasksEmpty">
          <div class="ic">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 3h6v6h6v6h-6v6H9v-6H3V9h6z"/></svg>
          </div>
          <div class="h">Henüz görev yok</div>
          <div class="p">İlk videonu oluşturduğunda burada görünecek</div>
        </div>
      </div>
    </section>

    <!-- ============ GALLERY VIEW ============ -->
    <section class="view" id="view-gallery">
      <div class="stack">
        <div class="sec-head">
          <div>
            <div class="t">Galeri</div>
            <div class="s" id="galleryMeta">0 video</div>
          </div>
        </div>
        <div class="ggrid" id="galleryGrid"></div>
        <div class="card empty" id="galleryEmpty">
          <div class="ic">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="16" rx="2"/><circle cx="8" cy="10" r="2"/><path d="m2 18 6-5 4 4 3-2 5 4"/></svg>
          </div>
          <div class="h">Galeri boş</div>
          <div class="p">Tamamlanan videolar burada arşivlenir</div>
        </div>
      </div>
    </section>

  </main>

  <nav class="nav" id="nav">
    <button data-view="create" class="on">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m13 2-9 10h7l-1 8 9-10h-7z"/></svg>
      Oluştur
    </button>
    <button data-view="tasks">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 3H5a2 2 0 0 0-2 2v4"/><path d="M9 3h6"/><path d="M9 3v18"/><path d="M9 21h6"/><path d="M9 12h12"/><path d="M21 21v-6"/></svg>
      Görevler
      <span class="n" id="badgeNav" hidden>0</span>
    </button>
    <button data-view="gallery">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="16" rx="2"/><circle cx="8" cy="10" r="2"/><path d="m2 18 6-5 4 4 3-2 5 4"/></svg>
      Galeri
    </button>
  </nav>
</div>

<div class="toast" id="toast"><div class="t" id="toastT"></div><div class="s" id="toastS"></div></div>

<script>
const $ = (s) => document.querySelector(s);
const $$ = (s) => Array.from(document.querySelectorAll(s));

/* ---------- STATE ---------- */
const state = {
  view: 'create',
  res: '480P',
  ratio: '16:9',
  duration: 6,
  startFile: null,
  endFile: null,
  activeJob: null,
  jobs: [],
  jobsSig: '',
};

let pollTimer = null;
let polling = false;
let jobsLoading = false;
let scrolling = false;
let scrollStopT = null;

/* ---------- YATAY TAŞMA KİLİDİ (güvenlik ağı) ---------- */
function lockHorizontalOverflow() {
  const de = document.documentElement;
  if (de.scrollWidth > de.clientWidth + 1) {
    document.body.style.overflowX = 'hidden';
  } else {
    document.body.style.overflowX = '';
  }
}
window.addEventListener('resize', () => { lockHorizontalOverflow(); paintRange(durRange); }, { passive: true });
window.addEventListener('orientationchange', () => setTimeout(lockHorizontalOverflow, 120));
lockHorizontalOverflow();

/* ---------- THEME ---------- */
$('#themeBtn').addEventListener('click', () => {
  const cur = document.documentElement.getAttribute('data-theme') || 'dark';
  const nxt = cur === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', nxt);
  try { localStorage.setItem('k3t', nxt); } catch (e) {}
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', nxt === 'light' ? '#f2f3f7' : '#0e0e12');
});

/* ---------- TOAST ---------- */
let toastT = null;
function toast(title, sub, kind) {
  const el = $('#toast');
  $('#toastT').textContent = title;
  $('#toastS').textContent = sub || '';
  el.className = 'toast show' + (kind ? ' ' + kind : '');
  clearTimeout(toastT);
  toastT = setTimeout(() => el.classList.remove('show'), 2600);
}

/* ---------- SCROLL STATE ---------- */
window.addEventListener('scroll', () => {
  scrolling = true;
  clearTimeout(scrollStopT);
  scrollStopT = setTimeout(() => { scrolling = false; }, 180);
}, { passive: true });

/* ---------- NAV ---------- */
function setView(v) {
  if (state.view === v) return;
  state.view = v;
  $$('.view').forEach(x => x.classList.toggle('on', x.id === 'view-' + v));
  $$('#nav button, #rail button').forEach(b => b.classList.toggle('on', b.dataset.view === v));
  window.scrollTo({ top: 0, behavior: 'auto' });
  if (v !== 'create') refreshJobs();
  lockHorizontalOverflow();
}
$$('#nav button, #rail button').forEach(b => b.addEventListener('click', () => setView(b.dataset.view)));

/* ---------- SEGMENTED ---------- */
function segInit(id, key) {
  const wrap = $(id);
  wrap.addEventListener('click', (e) => {
    const btn = e.target.closest('button');
    if (!btn) return;
    state[key] = btn.dataset.v;
    wrap.querySelectorAll('button').forEach(x => x.classList.toggle('on', x === btn));
  });
}
segInit('#resSeg', 'res');
segInit('#ratioSeg', 'ratio');

/* ---------- PROMPT COUNTER ---------- */
$('#prompt').addEventListener('input', (e) => {
  $('#cnt').textContent = e.target.value.length;
});

/* ---------- DURATION ---------- */
const durRange = $('#durRange');
function paintRange(el) {
  if (!el) return;
  const min = +el.min, max = +el.max, val = +el.value;
  const p = ((val - min) / (max - min)) * 100;
  el.style.setProperty('--p', p + '%');
}
durRange.addEventListener('input', (e) => {
  state.duration = parseInt(e.target.value, 10);
  $('#durVal').textContent = state.duration;
  paintRange(e.target);
});
paintRange(durRange);

/* ---------- DROPS ---------- */
function wireDrop(dropSel, inputSel, key) {
  const drop = $(dropSel);
  const input = $(inputSel);

  const render = (file) => {
    if (drop._blobUrl) {
      URL.revokeObjectURL(drop._blobUrl);
      drop._blobUrl = null;
    }
    drop.querySelectorAll('img, .x').forEach(n => n.remove());
    if (!file) return;
    const url = URL.createObjectURL(file);
    drop._blobUrl = url;
    const img = document.createElement('img');
    img.src = url;
    img.alt = '';
    drop.appendChild(img);

    const x = document.createElement('button');
    x.type = 'button';
    x.className = 'x';
    x.setAttribute('aria-label', 'Görseli kaldır');
    x.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M18 6 6 18M6 6l12 12"/></svg>';
    x.addEventListener('click', (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      state[key] = null;
      input.value = '';
      render(null);
    });
    drop.appendChild(x);
  };

  input.addEventListener('change', (e) => {
    const f = e.target.files && e.target.files[0];
    if (!f) return;
    state[key] = f;
    render(f);
  });

  ['dragenter', 'dragover'].forEach(ev =>
    drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add('over'); })
  );
  ['dragleave', 'drop'].forEach(ev =>
    drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.remove('over'); })
  );
  drop.addEventListener('drop', (e) => {
    const f = e.dataTransfer.files && e.dataTransfer.files[0];
    if (!f || !f.type.startsWith('image/')) return;
    state[key] = f;
    render(f);
  });
}
wireDrop('#dropStart', '#startImg', 'startFile');
wireDrop('#dropEnd', '#endImg', 'endFile');

/* ---------- STEP TRACK ---------- */
const STEPS = ['auth', 'upload', 'submit', 'polling', 'download'];
function paintTrack(step, status) {
  const idx = STEPS.indexOf(step);
  $$('#track i').forEach((el, i) => {
    el.className = '';
    if (status === 'completed') { el.classList.add('ok'); return; }
    if (idx === -1) return;
    if (i < idx) el.classList.add('ok');
    else if (i === idx) el.classList.add('on');
  });
}

function paintStatus(status, label) {
  const led = $('#statusLed');
  const txt = $('#statusText');
  led.className = 'led';
  if (status === 'running' || status === 'queued') {
    led.classList.add('live');
    txt.textContent = label || 'Çalışıyor';
  } else if (status === 'completed') {
    led.classList.add('ok');
    txt.textContent = 'Tamamlandı';
  } else if (status === 'failed') {
    led.classList.add('bad');
    txt.textContent = 'Hata';
  } else {
    txt.textContent = 'Hazır';
  }
}

/* ---------- ESCAPE ---------- */
function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

/* ---------- GENERATE ---------- */
const genBtn = $('#genBtn');
genBtn.addEventListener('click', async () => {
  const fd = new FormData();
  fd.append('prompt', ($('#prompt').value || '').trim() || 'hello');
  fd.append('resolution', state.res);
  fd.append('duration', String(state.duration));
  fd.append('ratio', state.ratio);
  fd.append('proxy_mode', $('#proxyToggle').checked ? '1' : '0');
  if (state.startFile) fd.append('start_image', state.startFile);
  if (state.endFile) fd.append('end_image', state.endFile);

  genBtn.disabled = true;
  toast('Görev başlatılıyor', 'Bağlanıyor...');

  try {
    const res = await fetch('/api/generate', { method: 'POST', body: fd });
    if (!res.ok) throw new Error('Sunucu hatası: ' + res.status);
    const data = await res.json();
    state.activeJob = data.job_id;
    setView('create');
    startPolling();
  } catch (err) {
    toast('Hata', err.message, 'bad');
  } finally {
    genBtn.disabled = false;
  }
});

/* ---------- TEK ZİNCİRLİ POLLING ---------- */
function stopPolling() {
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  polling = false;
}

function startPolling() {
  stopPolling();
  if (!state.activeJob) return;
  polling = true;
  pollTick();
}

async function pollTick() {
  if (!polling) return;
  const jobId = state.activeJob;
  if (!jobId) { stopPolling(); return; }

  try {
    const r = await fetch('/api/jobs/' + jobId, { cache: 'no-store' });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const job = await r.json();
    if (job.error) { stopPolling(); return; }

    if (state.activeJob !== jobId) return;

    paintTrack(job.step, job.status);
    paintStatus(job.status, job.step_label);
    $('#stepText').textContent = job.step_label || '';

    const box = $('#logsBox');
    box.innerHTML = (job.logs || [])
      .map(l => `<div class="${l.includes('HATA') ? 'e' : ''}">${esc(l)}</div>`)
      .join('');
    box.scrollTop = box.scrollHeight;

    if (job.status === 'completed' && job.local_videos && job.local_videos.length) {
      showVideo(job.local_videos[0]);
      $('#screenTitle').textContent = 'Tamamlandı';
      $('#screenSub').textContent = (job.prompt || '').slice(0, 60);
      toast('Video hazır', 'Süre: ' + job.elapsed + ' sn', 'ok');
      stopPolling();
      refreshJobs();
      return;
    }

    if (job.status === 'failed') {
      $('#screenTitle').textContent = 'Hata';
      $('#screenSub').textContent = job.error || 'Bir hata oluştu';
      toast('Hata', job.error || 'Oluşturma başarısız', 'bad');
      stopPolling();
      refreshJobs();
      return;
    }

    if (polling) pollTimer = setTimeout(pollTick, 1500);
  } catch (e) {
    if (polling) pollTimer = setTimeout(pollTick, 3000);
  }
}

function showVideo(url) {
  const screen = $('#screen');
  screen.innerHTML = '';
  const v = document.createElement('video');
  v.src = url;
  v.controls = true;
  v.playsInline = true;
  v.setAttribute('playsinline', '');
  v.setAttribute('webkit-playsinline', '');
  v.autoplay = true;
  v.preload = 'metadata';
  screen.appendChild(v);
}

/* ---------- EKRAN KİLİDİ ---------- */
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  } else if (state.activeJob && polling) {
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = setTimeout(pollTick, 300);
  }
});

/* ---------- JOBS LIST ---------- */
function jobSignature(jobs) {
  return jobs.map(j => [j.id, j.status, j.elapsed, (j.local_videos || []).length].join(':')).join('|');
}

async function refreshJobs() {
  if (jobsLoading) return;
  jobsLoading = true;
  try {
    const r = await fetch('/api/jobs', { cache: 'no-store' });
    if (!r.ok) return;
    const d = await r.json();
    const list = d.jobs || [];
    const sig = jobSignature(list);
    state.jobs = list;
    if (sig !== state.jobsSig) {
      state.jobsSig = sig;
      renderJobs();
      renderGallery();
    }
    paintBadges();
  } catch (e) {
    // sessizce geç
  } finally {
    jobsLoading = false;
  }
}

function statusLabel(s) {
  if (s === 'running') return 'Çalışıyor';
  if (s === 'queued') return 'Sırada';
  if (s === 'completed') return 'Tamamlandı';
  if (s === 'failed') return 'Hata';
  return s;
}

function renderJobs() {
  const list = $('#jobList');
  const empty = $('#tasksEmpty');
  const y = window.scrollY;

  $('#tasksMeta').textContent = state.jobs.length + ' görev';
  if (!state.jobs.length) {
    list.innerHTML = '';
    empty.style.display = 'block';
    return;
  }
  empty.style.display = 'none';
  list.innerHTML = state.jobs.map(j => {
    const active = state.activeJob === j.id ? ' on' : '';
    const canDel = !(j.status === 'running' || j.status === 'queued');
    const tagCls = j.status === 'running' ? 'running'
      : (j.status === 'completed' ? 'completed' : (j.status === 'failed' ? 'failed' : ''));
    return `
      <div class="jcard${active}" data-id="${esc(j.id)}">
        <div class="jmain" data-open="${esc(j.id)}">
          <div class="jtagrow">
            <span class="tg ${tagCls}">${esc(statusLabel(j.status))}</span>
            <span class="tg">${esc(j.mode_label || '')}</span>
            <span class="tg">${esc(j.resolution || '')}</span>
            <span class="tg">${j.duration}sn</span>
          </div>
          <div class="jp">${esc((j.prompt || '').slice(0, 80) || '(boş)')}</div>
          <div class="jm">${j.task_id ? esc(j.task_id) : '—'} · ${j.elapsed}s</div>
        </div>
        <button class="sq bad" data-del="${esc(j.id)}" ${canDel ? '' : 'disabled'} title="Kaldır" aria-label="Kaldır">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="m19 6-1 14H6L5 6"/></svg>
        </button>
      </div>
    `;
  }).join('');

  requestAnimationFrame(() => window.scrollTo(0, y));
}

$('#jobList').addEventListener('click', async (e) => {
  const delBtn = e.target.closest('[data-del]');
  if (delBtn) {
    e.stopPropagation();
    const id = delBtn.dataset.del;
    delBtn.disabled = true;
    try {
      const r = await fetch('/api/jobs/' + id, { method: 'DELETE' });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.error || 'Silinemedi');
      if (state.activeJob === id) {
        state.activeJob = null;
        stopPolling();
        $('#screen').innerHTML =
          '<div class="smsg"><div class="h">Hazır</div><div class="p">Prompt yaz ve oluştur</div></div>';
      }
      toast('Görev kaldırıldı', '', 'ok');
      state.jobsSig = '';
      await refreshJobs();
    } catch (err) {
      toast('Silinemedi', err.message, 'bad');
      delBtn.disabled = false;
    }
    return;
  }

  const open = e.target.closest('[data-open]');
  if (open) {
    const id = open.dataset.open;
    state.activeJob = id;
    setView('create');
    startPolling();
    renderJobs();
  }
});

$('#clearAll').addEventListener('click', async () => {
  try {
    const r = await fetch('/api/jobs', { method: 'DELETE' });
    if (!r.ok) throw new Error('Temizlenemedi');
    toast('Tümü temizlendi', '', 'ok');
    state.jobsSig = '';
    await refreshJobs();
  } catch (err) {
    toast('Hata', err.message, 'bad');
  }
});

/* ---------- GALLERY ---------- */
function renderGallery() {
  const grid = $('#galleryGrid');
  const empty = $('#galleryEmpty');
  const y = window.scrollY;
  const done = state.jobs.filter(j => j.status === 'completed' && (j.local_videos || []).length);

  $('#galleryMeta').textContent = done.length + ' video';
  if (!done.length) {
    grid.innerHTML = '';
    empty.style.display = 'block';
    return;
  }
  empty.style.display = 'none';
  grid.innerHTML = done.map(j => `
    <div class="gcard">
      <video class="gvid" src="${esc(j.local_videos[0])}" controls playsinline webkit-playsinline preload="metadata"></video>
      <div class="gbody">
        <div class="jp">${esc((j.prompt || '').slice(0, 60))}</div>
        <div class="jm">${esc(j.resolution || '')} · ${j.duration}sn · ${j.elapsed}s</div>
        <button class="sq bad" data-del="${esc(j.id)}" aria-label="Kaldır">Kaldır</button>
      </div>
    </div>
  `).join('');

  requestAnimationFrame(() => window.scrollTo(0, y));
}

$('#galleryGrid').addEventListener('click', async (e) => {
  const delBtn = e.target.closest('[data-del]');
  if (!delBtn) return;
  const id = delBtn.dataset.del;
  try {
    const r = await fetch('/api/jobs/' + id, { method: 'DELETE' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || 'Silinemedi');
    toast('Video kaldırıldı', '', 'ok');
    state.jobsSig = '';
    await refreshJobs();
  } catch (err) {
    toast('Silinemedi', err.message, 'bad');
  }
});

/* ---------- BADGES ---------- */
function paintBadges() {
  const running = state.jobs.filter(j => j.status === 'running' || j.status === 'queued').length;
  ['#badgeNav', '#badgeRail'].forEach(sel => {
    const el = $(sel);
    if (!el) return;
    if (running > 0) {
      el.hidden = false;
      el.textContent = String(running);
    } else {
      el.hidden = true;
    }
  });
}

/* ---------- INIT ---------- */
$('#proxyToggle').checked = {{ 'true' if proxy_default else 'false' }};
refreshJobs();
setInterval(() => {
  if (!document.hidden && !polling && !scrolling) refreshJobs();
}, 6000);
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# ENTRY POINT
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, threaded=True, debug=False)
