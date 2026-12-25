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
    return payload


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
# TEK KAYNAK İKON: sekme ikonu == uygulama ikonu == manifest ikonu
# ---------------------------------------------------------------------------
APP_ICON_SVG = r"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">
  <defs>
    <linearGradient id="ib" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#1c1917"/>
      <stop offset="1" stop-color="#0c0a09"/>
    </linearGradient>
    <linearGradient id="ia" x1="0" y1="1" x2="1" y2="0">
      <stop offset="0" stop-color="#f0a35e"/>
      <stop offset="1" stop-color="#e2703a"/>
    </linearGradient>
  </defs>
  <rect width="256" height="256" rx="58" fill="url(#ib)"/>
  <circle cx="128" cy="128" r="84" fill="none" stroke="#e2703a" stroke-opacity="0.22" stroke-width="5"/>
  <rect x="92" y="86" width="16" height="84" rx="8" fill="url(#ia)"/>
  <path d="M116 128 L164 86 M116 128 L166 170" stroke="url(#ia)" stroke-width="16"
        stroke-linecap="round" fill="none"/>
  <circle cx="182" cy="84" r="9" fill="#f5f5f4"/>
</svg>"""

MANIFEST = {
    "id": "k3l",
    "name": "Kling 3 Stüdyo",
    "short_name": "K3",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#f7f4ef",
    "theme_color": "#1c1917",
    "icons": [
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"},
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"},
    ],
}


def render_icon_png(size=180):
    try:
        from io import BytesIO

        from PIL import Image, ImageDraw

        scale = 8
        s = size * scale
        img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        radius = int(s * 0.226)

        for y in range(s):
            t = y / s
            r = int(28 + (12 - 28) * t)
            g = int(25 + (10 - 25) * t)
            b = int(23 + (9 - 23) * t)
            d.line([(0, y), (s, y)], fill=(r, g, b, 255))

        mask = Image.new("L", (s, s), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, s - 1, s - 1], radius=radius, fill=255)
        img.putalpha(mask)

        accent = (226, 112, 58, 255)
        light = (240, 163, 94, 255)
        d.rectangle([int(s * 0.36), int(s * 0.336), int(s * 0.422), int(s * 0.664)], fill=light)
        d.line(
            [(int(s * 0.453), int(s * 0.5)), (int(s * 0.641), int(s * 0.336))],
            fill=accent,
            width=int(s * 0.062),
        )
        d.line(
            [(int(s * 0.453), int(s * 0.5)), (int(s * 0.648), int(s * 0.664))],
            fill=accent,
            width=int(s * 0.062),
        )
        cx, cy, rr = int(s * 0.711), int(s * 0.328), int(s * 0.035)
        d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=(245, 245, 244, 255))

        out = img.resize((size, size), Image.LANCZOS)
        buf = BytesIO()
        out.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return None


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
            "created_at": time.time(),
            "started_at": time.time(),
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

    t = threading.Thread(
        target=run_generation_job,
        args=(job_id, prompt, resolution, duration, ratio, use_proxy, start_file_data, end_file_data),
        daemon=True,
    )
    t.start()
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
# ARAYÜZ v3 — mobil öncelikli, segmented kontroller, açıklama metni yok
# ---------------------------------------------------------------------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="light">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<meta name="theme-color" content="#f7f4ef" />
<title>Kling 3</title>

<link rel="icon" type="image/svg+xml" href="/icon.svg" />
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png" />
<link rel="shortcut icon" href="/favicon.ico" />
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png" />
<link rel="manifest" href="/manifest.webmanifest" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-title" content="K3" />
<meta name="apple-mobile-web-app-status-bar-style" content="default" />

<script>try{if(localStorage.getItem('k3-theme')==='dark'||(!localStorage.getItem('k3-theme')&&matchMedia('(prefers-color-scheme:dark)').matches))document.documentElement.setAttribute('data-theme','dark')}catch(e){}</script>

<style>
  :root {
    --bg: #f6f3ee;
    --card: #fffefc;
    --elev: #ffffff;
    --ink: #17140f;
    --ink-2: #5c554c;
    --ink-3: #a39a8e;
    --line: #e9e3d9;
    --line-2: #d8cfc2;
    --accent: #e0652e;
    --accent-soft: #fdeae0;
    --on-accent: #ffffff;
    --ok: #2e9d68;
    --err: #c8471c;
    --sh-1: 0 1px 2px rgba(23,20,15,.05);
    --sh-2: 0 10px 34px rgba(23,20,15,.10);
    --sh-3: 0 26px 70px rgba(23,20,15,.18);
    --sans: -apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, system-ui, sans-serif;
    --mono: ui-monospace, 'SF Mono', 'JetBrains Mono', Menlo, monospace;
    --sb: env(safe-area-inset-bottom, 0px);
    --st: env(safe-area-inset-top, 0px);
    --nav-h: 62px;
  }
  html[data-theme="dark"] {
    --bg: #0d0b09;
    --card: #17140f;
    --elev: #1e1a15;
    --ink: #f7f4ef;
    --ink-2: #b5ada2;
    --ink-3: #6e6559;
    --line: #26211b;
    --line-2: #3a332b;
    --accent: #f3763c;
    --accent-soft: #2a1a11;
    --on-accent: #17140f;
    --ok: #43c98a;
    --err: #fb7a5c;
    --sh-1: 0 1px 2px rgba(0,0,0,.5);
    --sh-2: 0 10px 34px rgba(0,0,0,.55);
    --sh-3: 0 26px 70px rgba(0,0,0,.7);
  }

  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html { -webkit-text-size-adjust: 100%; }
  html, body { margin: 0; padding: 0; overflow-x: hidden; width: 100%; max-width: 100%; }
  body {
    min-height: 100dvh;
    background: var(--bg);
    color: var(--ink);
    font-family: var(--sans);
    font-size: 15px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    overscroll-behavior-y: none;
  }
  button, input, textarea, select { font: inherit; color: inherit; }
  button { touch-action: manipulation; }
  a { color: inherit; text-decoration: none; }
  ::selection { background: var(--accent); color: #fff; }

  /* ============ APP SHELL ============ */
  .app { min-height: 100dvh; display: flex; flex-direction: column; }

  .top {
    position: sticky; top: 0; z-index: 40;
    padding-top: var(--st);
    background: color-mix(in srgb, var(--bg) 82%, transparent);
    backdrop-filter: saturate(180%) blur(18px);
    -webkit-backdrop-filter: saturate(180%) blur(18px);
    border-bottom: 1px solid transparent;
    transition: border-color .2s ease;
  }
  .top.bordered { border-color: var(--line); }
  .top-in {
    max-width: 1180px; margin: 0 auto;
    display: flex; align-items: center; gap: 10px;
    padding: 10px 16px;
  }
  .logo { display: flex; align-items: center; gap: 9px; min-width: 0; }
  .logo svg { width: 32px; height: 32px; border-radius: 9px; flex: 0 0 auto; display: block; }
  .logo b { font-size: 16px; font-weight: 700; letter-spacing: -0.02em; white-space: nowrap; }

  .top-tools { margin-left: auto; display: flex; align-items: center; gap: 8px; }
  .chip-stat {
    display: inline-flex; align-items: center; gap: 6px;
    height: 34px; padding: 0 11px;
    border-radius: 99px;
    background: var(--card); border: 1px solid var(--line);
    font-family: var(--mono); font-size: 11.5px; color: var(--ink-2);
    white-space: nowrap;
  }
  .chip-stat b { color: var(--ink); font-weight: 600; }
  .dot { width: 6px; height: 6px; border-radius: 50%; background: var(--ink-3); flex: 0 0 auto; }
  .dot.live { background: var(--accent); animation: pulse 1.4s ease-in-out infinite; }
  .dot.ok { background: var(--ok); }
  @keyframes pulse { 50% { opacity: .3; } }

  .iconbtn {
    width: 40px; height: 40px; flex: 0 0 auto;
    display: grid; place-items: center;
    border-radius: 12px; border: 1px solid var(--line);
    background: var(--card); color: var(--ink-2);
    cursor: pointer;
    transition: transform .15s ease, color .15s ease, border-color .15s ease;
  }
  .iconbtn svg { width: 18px; height: 18px; }
  .iconbtn:active { transform: scale(.94); }
  .iconbtn:hover { color: var(--ink); border-color: var(--line-2); }
  .iconbtn.danger:hover { color: var(--err); border-color: var(--err); }

  /* desktop tabs */
  .seg-tabs { display: none; }
  @media (min-width: 900px) {
    .seg-tabs {
      display: flex; align-items: center; gap: 3px;
      margin-left: 18px; padding: 4px;
      border-radius: 14px; background: var(--card); border: 1px solid var(--line);
    }
    .seg {
      display: inline-flex; align-items: center; gap: 7px;
      height: 36px; padding: 0 14px;
      border: 0; border-radius: 10px; background: transparent;
      color: var(--ink-2); font-size: 13px; font-weight: 500;
      cursor: pointer; white-space: nowrap;
      transition: background .18s ease, color .18s ease;
    }
    .seg svg { width: 15px; height: 15px; }
    .seg:hover { color: var(--ink); }
    .seg.on { background: var(--ink); color: var(--bg); }
    .seg .n { min-width: 16px; height: 16px; padding: 0 5px; border-radius: 99px;
      background: var(--accent); color: #fff; font: 600 10px/16px var(--mono); text-align: center; }
  }

  .main { flex: 1; width: 100%; max-width: 1180px; margin: 0 auto; padding: 14px 16px 24px; padding-bottom: calc(24px + var(--nav-h) + var(--sb)); }
  @media (min-width: 900px) { .main { padding-bottom: 40px; } }

  .view { display: none; }
  .view.on { display: block; animation: in .24s cubic-bezier(.2,.75,.3,1); }
  @keyframes in { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }

  /* ============ CARD / SECTION ============ */
  .card {
    background: var(--card);
    border: 1px solid var(--line);
    border-radius: 20px;
    overflow: hidden;
  }
  .sec { padding: 14px 16px; border-bottom: 1px solid var(--line); }
  .sec:last-child { border-bottom: 0; }
  .sec-h {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; margin-bottom: 10px;
  }
  .sec-h h3 {
    margin: 0; font-size: 11px; font-weight: 700;
    letter-spacing: .1em; text-transform: uppercase; color: var(--ink-3);
  }
  .val { font-family: var(--mono); font-size: 11px; color: var(--accent); font-weight: 500; }

  /* ============ SEGMENTED CONTROL (modern seçenek kutuları) ============ */
  .seg-group {
    position: relative;
    display: flex; gap: 2px;
    padding: 4px;
    border-radius: 14px;
    background: color-mix(in srgb, var(--ink) 5%, var(--bg));
  }
  .seg-group button {
    flex: 1; min-width: 0;
    height: 40px; padding: 0 6px;
    border: 0; border-radius: 10px;
    background: transparent; color: var(--ink-2);
    font-size: 13px; font-weight: 600; letter-spacing: -0.01em;
    cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    transition: background .18s ease, color .18s ease, transform .12s ease, box-shadow .18s ease;
  }
  .seg-group button:active { transform: scale(.97); }
  .seg-group button.on {
    background: var(--elev);
    color: var(--ink);
    box-shadow: var(--sh-1);
  }
  html[data-theme="dark"] .seg-group button.on { background: var(--accent); color: var(--on-accent); }

  /* ratio: 2 satır grid */
  .seg-group.wrap { display: grid; grid-template-columns: repeat(3, 1fr); }
  .seg-group.wrap button { height: 42px; }

  /* ============ PROMPT ============ */
  .prompt { position: relative; }
  textarea {
    width: 100%; min-height: 112px; max-height: 40vh;
    resize: vertical;
    padding: 14px 14px 30px;
    border-radius: 15px;
    border: 1px solid var(--line);
    background: var(--bg);
    color: var(--ink);
    font-size: 15px; line-height: 1.55;
    outline: none;
    transition: border-color .18s, box-shadow .18s;
  }
  textarea::placeholder { color: var(--ink-3); }
  textarea:focus { border-color: var(--accent); box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 16%, transparent); background: var(--card); }
  .count { position: absolute; right: 12px; bottom: 9px; font-family: var(--mono); font-size: 10.5px; color: var(--ink-3); pointer-events: none; }

  /* ============ FRAME UPLOAD ============ */
  .frames { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .drop {
    position: relative; overflow: hidden;
    min-height: 104px;
    border-radius: 15px;
    border: 1.5px dashed var(--line-2);
    background: var(--bg);
    display: grid; place-items: center; text-align: center;
    cursor: pointer;
    transition: border-color .18s, background .18s;
  }
  .drop:active { transform: scale(.985); }
  .drop:hover, .drop.over { border-color: var(--accent); background: var(--accent-soft); }
  .drop input { display: none; }
  .drop .ic { width: 30px; height: 30px; margin: 0 auto 6px; border-radius: 9px;
    display: grid; place-items: center; background: var(--card); color: var(--accent); border: 1px solid var(--line); }
  .drop .ic svg { width: 16px; height: 16px; }
  .drop .t { font-size: 12.5px; font-weight: 600; }
  .drop img.pv { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .pv-bar {
    position: absolute; left: 6px; right: 6px; bottom: 6px; z-index: 2;
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    padding: 5px 8px; border-radius: 9px;
    background: rgba(10,8,6,.82); color: #f7f4ef;
    font-family: var(--mono); font-size: 10px;
    backdrop-filter: blur(8px);
  }
  .pv-bar span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .pv-bar button { border: 0; background: none; color: #fb7a5c; cursor: pointer; font-size: 14px; line-height: 1; padding: 0 2px; }

  /* ============ DURATION ============ */
  .dur { display: flex; align-items: center; gap: 14px; }
  .dur-n {
    font-size: 32px; font-weight: 700; letter-spacing: -0.03em;
    min-width: 62px; line-height: 1; font-variant-numeric: tabular-nums;
  }
  .dur-n small { font-family: var(--mono); font-size: 11px; font-weight: 400; color: var(--ink-3); margin-left: 2px; }
  input[type=range] {
    -webkit-appearance: none; appearance: none;
    flex: 1; min-width: 0; height: 28px; background: transparent; outline: none;
  }
  input[type=range]::-webkit-slider-runnable-track {
    height: 4px; border-radius: 99px;
    background: linear-gradient(to right, var(--accent) var(--pct, 30%), var(--line-2) var(--pct, 30%));
  }
  input[type=range]::-webkit-slider-thumb {
    -webkit-appearance: none; appearance: none;
    width: 22px; height: 22px; margin-top: -9px;
    border-radius: 50%; background: var(--elev);
    border: 2px solid var(--accent);
    box-shadow: 0 2px 10px rgba(224,101,46,.4);
    cursor: pointer;
  }
  input[type=range]::-moz-range-track { height: 4px; border-radius: 99px; background: var(--line-2); }
  input[type=range]::-moz-range-progress { height: 4px; border-radius: 99px; background: var(--accent); }
  input[type=range]::-moz-range-thumb {
    width: 22px; height: 22px; border-radius: 50%; background: var(--elev); border: 2px solid var(--accent); cursor: pointer;
  }

  /* ============ SWITCH ============ */
  .switch { display: flex; align-items: center; justify-content: space-between; gap: 14px; }
  .switch b { font-size: 13.5px; font-weight: 600; }
  .sw { position: relative; width: 48px; height: 28px; flex: 0 0 auto; }
  .sw input { opacity: 0; width: 0; height: 0; position: absolute; }
  .sw i { position: absolute; inset: 0; border-radius: 99px; background: var(--line-2); cursor: pointer; transition: background .22s; }
  .sw i::after {
    content: ""; position: absolute; top: 3px; left: 3px;
    width: 22px; height: 22px; border-radius: 50%;
    background: var(--elev); box-shadow: var(--sh-1);
    transition: transform .22s cubic-bezier(.3,1.4,.5,1);
  }
  .sw input:checked + i { background: var(--accent); }
  .sw input:checked + i::after { transform: translateX(20px); }

  /* ============ PRIMARY CTA ============ */
  .cta {
    width: 100%; min-height: 56px;
    display: flex; align-items: center; justify-content: center; gap: 10px;
    padding: 0 18px;
    border: 0; border-radius: 17px;
    background: var(--accent); color: var(--on-accent);
    font-size: 15.5px; font-weight: 700; letter-spacing: -0.01em;
    cursor: pointer;
    box-shadow: 0 8px 26px color-mix(in srgb, var(--accent) 34%, transparent);
    transition: transform .15s ease, box-shadow .2s ease, opacity .2s ease;
  }
  .cta:hover:not(:disabled) { transform: translateY(-2px); box-shadow: 0 14px 34px color-mix(in srgb, var(--accent) 42%, transparent); }
  .cta:active:not(:disabled) { transform: scale(.985); }
  .cta:disabled { opacity: .5; cursor: not-allowed; }
  .cta svg { width: 18px; height: 18px; }
  .cta .cost { font-family: var(--mono); font-size: 11.5px; font-weight: 500; opacity: .85; }

  /* ============ LAYOUT ============ */
  .grid { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; align-items: start; }
  @media (min-width: 900px) { .grid { grid-template-columns: minmax(0, 1fr) 400px; gap: 20px; } }

  .stack { display: flex; flex-direction: column; gap: 14px; min-width: 0; }

  /* ============ SCREEN ============ */
  .screen {
    position: relative; overflow: hidden;
    border-radius: 20px; background: #080706;
    aspect-ratio: 16 / 10; display: grid; place-items: center;
    border: 1px solid var(--line);
  }
  @media (min-width: 900px) { .screen { aspect-ratio: 4 / 3; } }
  .screen video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; background: #000; }
  .spinner {
    width: 44px; height: 44px; margin: 0 auto 16px;
    border-radius: 50%;
    border: 3px solid rgba(255,255,255,.10);
    border-top-color: var(--accent);
    animation: spin .8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .screen .msg { text-align: center; padding: 24px; max-width: 340px; }
  .screen .msg h4 { margin: 0 0 4px; font-size: 17px; font-weight: 700; color: #f7f4ef; letter-spacing: -0.02em; }
  .screen .msg p { margin: 0; font-size: 12.5px; color: rgba(247,244,239,.6); overflow-wrap: anywhere; }
  .screen .msg .idle { font-family: var(--mono); font-size: 11px; color: rgba(247,244,239,.4); letter-spacing: .06em; }

  /* ============ PROGRESS STEPS ============ */
  .prog { display: flex; gap: 4px; }
  .prog div { flex: 1; height: 4px; border-radius: 99px; background: var(--line); transition: background .3s ease; }
  .prog div.ok { background: var(--accent); }
  .prog div.on { background: var(--accent); animation: pulse2 1.2s ease-in-out infinite; }
  @keyframes pulse2 { 50% { opacity: .35; } }

  /* ============ LISTS ============ */
  .cap { font-size: 11px; font-weight: 700; letter-spacing: .1em; text-transform: uppercase; color: var(--ink-3); margin: 0 0 10px; }

  .item {
    display: flex; align-items: center; gap: 10px;
    padding: 11px 12px;
    border-radius: 14px;
    border: 1px solid var(--line);
    background: var(--card);
    cursor: pointer;
    transition: border-color .16s ease, background .16s ease;
  }
  .item:hover { border-color: var(--line-2); }
  .item.on { border-color: var(--accent); background: var(--accent-soft); }
  .item-body { flex: 1; min-width: 0; }
  .item-top { display: flex; align-items: center; gap: 6px; margin-bottom: 4px; }
  .item-p { font-size: 13.5px; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .item-m { font-family: var(--mono); font-size: 10.5px; color: var(--ink-3); margin-top: 3px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  .pill {
    font-family: var(--mono); font-size: 10px; font-weight: 500;
    padding: 2px 7px; border-radius: 6px;
    background: color-mix(in srgb, var(--ink) 7%, transparent);
    color: var(--ink-2); white-space: nowrap;
  }
  .pill.running { background: var(--accent-soft); color: var(--accent); }
  .pill.completed { background: color-mix(in srgb, var(--ok) 14%, transparent); color: var(--ok); }
  .pill.failed { background: color-mix(in srgb, var(--err) 14%, transparent); color: var(--err); }

  .xbtn {
    width: 36px; height: 36px; flex: 0 0 auto;
    display: grid; place-items: center;
    border-radius: 11px;
    border: 1px solid var(--line);
    background: var(--card); color: var(--ink-3);
    cursor: pointer;
    transition: all .16s ease;
  }
  .xbtn svg { width: 15px; height: 15px; }
  .xbtn:hover, .xbtn:active { color: var(--err); border-color: var(--err); }
  .xbtn.accent:hover, .xbtn.accent:active { color: var(--accent); border-color: var(--accent); }

  .logbox {
    max-height: 168px; overflow-y: auto;
    padding: 11px 12px;
    border-radius: 14px; border: 1px solid var(--line);
    background: var(--bg);
    font-family: var(--mono); font-size: 10.5px; line-height: 1.7;
    color: var(--ink-2); overflow-wrap: anywhere;
    -webkit-overflow-scrolling: touch;
  }
  .logbox .e { color: var(--err); }

  /* ============ GALLERY ============ */
  .ggrid { display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 14px; }
  @media (max-width: 420px) { .ggrid { grid-template-columns: minmax(0, 1fr); } }
  .gcard { background: var(--card); border: 1px solid var(--line); border-radius: 18px; overflow: hidden; }
  .gmedia { aspect-ratio: 16 / 9; background: #000; }
  .gmedia video { width: 100%; height: 100%; object-fit: contain; display: block; }
  .gbody { padding: 13px; display: flex; flex-direction: column; gap: 10px; }
  .gp { font-size: 13px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
  .gacts { display: flex; align-items: center; gap: 8px; }
  .gacts .grow { flex: 1; }

  /* ============ DOCK (mobile) ============ */
  .dock {
    position: fixed; z-index: 50;
    left: 10px; right: 10px; bottom: calc(10px + var(--sb));
    display: flex; gap: 4px;
    padding: 6px;
    border-radius: 22px;
    background: color-mix(in srgb, var(--elev) 88%, transparent);
    border: 1px solid var(--line);
    box-shadow: var(--sh-3);
    backdrop-filter: saturate(180%) blur(20px);
    -webkit-backdrop-filter: saturate(180%) blur(20px);
  }
  @media (min-width: 900px) { .dock { display: none; } }
  .dock button {
    position: relative; flex: 1;
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 2px;
    height: 50px; padding: 0;
    border: 0; border-radius: 16px; background: transparent;
    color: var(--ink-3); font-size: 10px; font-weight: 600;
    cursor: pointer;
    transition: color .18s ease, background .18s ease;
  }
  .dock button svg { width: 21px; height: 21px; }
  .dock button.on { color: var(--accent); background: var(--accent-soft); }
  .dock button:active { transform: scale(.95); }
  .dock .n {
    position: absolute; top: 3px; right: calc(50% - 22px);
    min-width: 16px; height: 16px; padding: 0 4px;
    border-radius: 99px; background: var(--accent); color: #fff;
    font: 600 9px/16px var(--mono); text-align: center;
  }

  /* ============ TOASTS ============ */
  .toasts {
    position: fixed; z-index: 90;
    left: 50%; transform: translateX(-50%);
    bottom: calc(var(--nav-h) + var(--sb) + 22px);
    display: flex; flex-direction: column; gap: 8px;
    width: min(380px, calc(100vw - 32px));
    pointer-events: none;
  }
  .toast {
    padding: 12px 15px; border-radius: 13px;
    background: var(--ink); color: var(--bg);
    font-size: 12.5px; font-weight: 500;
    box-shadow: var(--sh-3);
    animation: tin .22s ease;
  }
  .toast.err { background: var(--err); color: #fff; }
  @keyframes tin { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: none; } }

  .empty { text-align: center; padding: 36px 16px; color: var(--ink-3); font-size: 13px; }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation-duration: .001ms !important; transition-duration: .001ms !important; }
  }
</style>
</head>
<body>

<svg style="position:absolute;width:0;height:0;overflow:hidden" aria-hidden="true">
  <symbol id="logo" viewBox="0 0 256 256">
    <defs>
      <linearGradient id="lgb" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#1c1917"/><stop offset="1" stop-color="#0c0a09"/>
      </linearGradient>
      <linearGradient id="lga" x1="0" y1="1" x2="1" y2="0">
        <stop offset="0" stop-color="#f0a35e"/><stop offset="1" stop-color="#e0652e"/>
      </linearGradient>
    </defs>
    <rect width="256" height="256" rx="58" fill="url(#lgb)"/>
    <rect x="92" y="86" width="16" height="84" rx="8" fill="url(#lga)"/>
    <path d="M116 128 L164 86 M116 128 L166 170" stroke="url(#lga)" stroke-width="16" stroke-linecap="round" fill="none"/>
    <circle cx="182" cy="84" r="9" fill="#f5f5f4"/>
  </symbol>
</svg>

<div class="app">
  <header class="top" id="top">
    <div class="top-in">
      <div class="logo">
        <svg><use href="#logo"/></svg>
        <b>Kling 3</b>
      </div>

      <nav class="seg-tabs">
        <button class="seg on" data-view="gen">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
          Oluştur
        </button>
        <button class="seg" data-view="stage">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="12.5" rx="2.5"/><path d="M8 20.5h8"/></svg>
          Sahne <span class="n" id="nA" hidden>0</span>
        </button>
        <button class="seg" data-view="gallery">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="14" rx="2.5"/><path d="M8 21h8"/><path d="M10 9.5l4 2.5-4 2.5z"/></svg>
          Galeri <span class="n" id="nG" hidden>0</span>
        </button>
        <button class="seg" data-view="tasks">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h10"/></svg>
          Görevler
        </button>
      </nav>

      <div class="top-tools">
        <div class="chip-stat"><span class="dot" id="lamp"></span><b id="credits">—</b></div>
        <div class="chip-stat"><b id="timer">0s</b></div>
        <button class="iconbtn" id="themeBtn" aria-label="Tema">
          <svg id="themeIcon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>
        </button>
      </div>
    </div>
  </header>

  <main class="main">

    <!-- ================= OLUŞTUR ================= -->
    <section class="view on" id="view-gen">
      <div class="grid">
        <div class="card">
          <form id="genForm" autocomplete="off">
            <div class="sec">
              <textarea id="promptInput" maxlength="2000" placeholder="Prompt yaz...">hello</textarea>
              <span class="count" id="charCount">5</span>
            </div>

            <div class="sec">
              <div class="frames">
                <label class="drop" id="dropStart">
                  <input type="file" id="inStart" accept="image/*" />
                  <div>
                    <div class="ic">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
                    </div>
                    <div class="t">Start</div>
                  </div>
                </label>
                <label class="drop" id="dropEnd">
                  <input type="file" id="inEnd" accept="image/*" />
                  <div>
                    <div class="ic">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
                    </div>
                    <div class="t">End</div>
                  </div>
                </label>
              </div>
            </div>

            <div class="sec">
              <div class="sec-h"><h3>Çözünürlük</h3><span class="val" id="costTag">42</span></div>
              <div class="seg-group" id="resGrid">
                <button type="button" class="on" data-res="480P">480P</button>
                <button type="button" data-res="720P">720P</button>
                <button type="button" data-res="1080P">1080P</button>
              </div>
            </div>

            <div class="sec">
              <div class="sec-h"><h3>Süre</h3></div>
              <div class="dur">
                <div class="dur-n"><span id="durNum">6</span><small>sn</small></div>
                <input type="range" id="durRange" min="2" max="15" value="6" />
              </div>
            </div>

            <div class="sec">
              <div class="sec-h"><h3>Oran</h3></div>
              <div class="seg-group wrap" id="ratioGrid">
                <button type="button" class="on" data-ratio="adaptive">Adaptive</button>
                <button type="button" data-ratio="16:9">16:9</button>
                <button type="button" data-ratio="9:16">9:16</button>
                <button type="button" data-ratio="1:1">1:1</button>
                <button type="button" data-ratio="4:3">4:3</button>
                <button type="button" data-ratio="3:4">3:4</button>
              </div>
            </div>

            <div class="sec">
              <div class="switch">
                <b>Proxy</b>
                <label class="sw">
                  <input type="checkbox" id="proxyToggle" {{ 'checked' if proxy_default else '' }} />
                  <i></i>
                </label>
              </div>
            </div>

            <div class="sec">
              <button type="submit" class="cta" id="sendBtn">
                <span>Başlat</span>
                <span class="cost" id="sendCost">42</span>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h13M12 5l7 7-7 7"/></svg>
              </button>
            </div>
          </form>
        </div>

        <div class="stack">
          <div class="screen">
            <div class="msg" id="blank1">
              <div class="idle">READY</div>
            </div>
            <div class="msg" id="loading1" hidden>
              <div class="spinner"></div>
              <h4 id="t1">...</h4>
              <p id="s1"></p>
            </div>
            <video id="vid1" hidden controls muted loop playsinline></video>
          </div>

          <div class="prog" id="prog">
            <div data-step="auth"></div>
            <div data-step="upload"></div>
            <div data-step="submit"></div>
            <div data-step="polling"></div>
            <div data-step="download"></div>
          </div>

          <div>
            <p class="cap">Görevler</p>
            <div class="stack" id="miniList" style="gap:8px"></div>
          </div>

          <div>
            <p class="cap">Log</p>
            <div class="logbox" id="logBox">—</div>
          </div>
        </div>
      </div>
    </section>

    <!-- ================= SAHNE ================= -->
    <section class="view" id="view-stage">
      <div class="stack">
        <div class="screen" style="aspect-ratio:16/9; border-radius:20px">
          <div class="msg" id="blank2"><div class="idle">—</div></div>
          <div class="msg" id="loading2" hidden>
            <div class="spinner"></div>
            <h4 id="t2">...</h4>
            <p id="s2"></p>
          </div>
          <video id="vid2" hidden controls muted loop playsinline></video>
        </div>

        <div class="prog" id="prog2">
          <div data-step="auth"></div>
          <div data-step="upload"></div>
          <div data-step="submit"></div>
          <div data-step="polling"></div>
          <div data-step="download"></div>
        </div>

        <div style="display:flex; gap:10px; align-items:center">
          <div class="chip-stat" style="height:40px; flex:1; min-width:0"><span class="dot" id="lamp2"></span><span id="stageEmail" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">—</span></div>
          <a class="iconbtn" id="dlMain" hidden download title="İndir">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14"/></svg>
          </a>
          <button class="iconbtn danger" id="delSelected" title="Kaldır">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>
          </button>
        </div>

        <div class="card">
          <div class="sec">
            <div class="sec-h"><h3>Görev</h3></div>
            <div id="infoBox" style="font-family:var(--mono);font-size:11px;line-height:1.9;color:var(--ink-2)"></div>
          </div>
          <div class="sec">
            <div class="sec-h">
              <h3>Log</h3>
              <button class="xbtn accent" id="logJump" title="En alta">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 5v14M6 13l6 6 6-6"/></svg>
              </button>
            </div>
            <div class="logbox" id="logBox2" style="max-height:240px">—</div>
          </div>
        </div>
      </div>
    </section>

    <!-- ================= GALERİ ================= -->
    <section class="view" id="view-gallery">
      <div class="ggrid" id="galGrid"></div>
    </section>

    <!-- ================= GÖREVLER ================= -->
    <section class="view" id="view-tasks">
      <div style="display:flex; align-items:center; justify-content:space-between; gap:10px; margin-bottom:12px">
        <p class="cap" style="margin:0">Tümü</p>
        <button class="iconbtn danger" id="clearAll" title="Tümünü temizle">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>
        </button>
      </div>
      <div class="stack" id="taskRows" style="gap:9px"></div>
    </section>

  </main>

  <nav class="dock" id="dock">
    <button class="on" data-view="gen">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
      Oluştur
    </button>
    <button data-view="stage">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="12.5" rx="2.5"/><path d="M8 20.5h8"/></svg>
      Sahne
      <span class="n" id="nA2" hidden>0</span>
    </button>
    <button data-view="gallery">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="14" rx="2.5"/><path d="M8 21h8"/><path d="M10 9.5l4 2.5-4 2.5z"/></svg>
      Galeri
      <span class="n" id="nG2" hidden>0</span>
    </button>
    <button data-view="tasks">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h10"/></svg>
      Görevler
    </button>
  </nav>
</div>

<div class="toasts" id="toasts"></div>

<script>
const RATES = { "480P": 7, "720P": 13, "1080P": 25 };
const ORDER = ["auth", "upload", "submit", "polling", "download"];
const el = (id) => document.getElementById(id);
const ICON_DEL = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>';
const ICON_DL = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14"/></svg>';
const ICON_OPEN = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="12.5" rx="2.5"/><path d="M8 20.5h8"/></svg>';

const state = {
  resolution: "480P", ratio: "adaptive", duration: 6,
  startFile: null, endFile: null,
  selectedJobId: null, jobs: [], timer: null, view: "gen"
};

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

function toast(msg, isErr) {
  const t = document.createElement("div");
  t.className = "toast" + (isErr ? " err" : "");
  t.textContent = msg;
  el("toasts").appendChild(t);
  setTimeout(() => t.remove(), 3000);
}

async function copyText(text) {
  try { await navigator.clipboard.writeText(text || ""); toast("Kopyalandı"); }
  catch (e) { toast("Kopyalanamadı", true); }
}

/* ---------- tema ---------- */
function syncThemeUI() {
  const dark = document.documentElement.getAttribute("data-theme") === "dark";
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", dark ? "#0d0b09" : "#f6f3ee");
  el("themeIcon").innerHTML = dark
    ? '<path d="M12 3v2m0 14v2M5.6 5.6 7 7M17 17l1.4 1.4M3 12h2m14 0h2M5.6 18.4 7 17M17 7l1.4-1.4"/><circle cx="12" cy="12" r="4.2"/>'
    : '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>';
}
syncThemeUI();
el("themeBtn").addEventListener("click", () => {
  const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  try { localStorage.setItem("k3-theme", next); } catch (e) {}
  syncThemeUI();
});

/* ---------- görünüm ---------- */
function setView(v) {
  state.view = v;
  document.querySelectorAll(".view").forEach((s) => s.classList.toggle("on", s.id === "view-" + v));
  document.querySelectorAll(".seg, .dock button").forEach((b) => b.classList.toggle("on", b.dataset.view === v));
  window.scrollTo({ top: 0, behavior: "instant" in window ? "instant" : "auto" });
}
document.querySelectorAll(".seg, .dock button").forEach((b) =>
  b.addEventListener("click", () => setView(b.dataset.view))
);

window.addEventListener("scroll", () => {
  el("top").classList.toggle("bordered", window.scrollY > 4);
}, { passive: true });

/* ---------- kontroller ---------- */
el("resGrid").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-res]");
  if (!b) return;
  state.resolution = b.dataset.res;
  el("resGrid").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
  refreshCost();
});

el("ratioGrid").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-ratio]");
  if (!b) return;
  state.ratio = b.dataset.ratio;
  el("ratioGrid").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
});

const durRange = el("durRange");
function paintRange() {
  const pct = ((durRange.value - durRange.min) / (durRange.max - durRange.min)) * 100;
  durRange.style.setProperty("--pct", pct + "%");
}
durRange.addEventListener("input", () => {
  state.duration = Number(durRange.value);
  el("durNum").textContent = state.duration;
  paintRange();
  refreshCost();
});
paintRange();

el("promptInput").addEventListener("input", (e) => {
  el("charCount").textContent = e.target.value.length;
});
el("charCount").textContent = el("promptInput").value.length;

function refreshCost() {
  const rate = RATES[state.resolution] || 7;
  const total = state.duration * rate;
  el("costTag").textContent = total + " kredi";
  el("sendCost").textContent = total;
}
refreshCost();

function bindDrop(dropId, inputId, key) {
  const drop = el(dropId), input = el(inputId);
  const render = (file) => {
    state[key] = file || null;
    drop.querySelectorAll("img.pv, .pv-bar").forEach((n) => n.remove());
    if (file) {
      const img = document.createElement("img");
      img.className = "pv";
      img.src = URL.createObjectURL(file);
      img.alt = "";
      const bar = document.createElement("div");
      bar.className = "pv-bar";
      bar.innerHTML = '<span>' + esc(file.name.slice(0, 16)) + '</span><button type="button">✕</button>';
      bar.querySelector("button").addEventListener("click", (ev) => {
        ev.preventDefault(); ev.stopPropagation();
        input.value = ""; render(null);
      });
      drop.appendChild(img);
      drop.appendChild(bar);
    }
  };
  input.addEventListener("change", () => input.files && input.files[0] && render(input.files[0]));
  ["dragover", "dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault();
    drop.classList.toggle("over", ev === "dragover");
    if (ev === "drop" && e.dataTransfer.files && e.dataTransfer.files[0]) render(e.dataTransfer.files[0]);
  }));
}
bindDrop("dropStart", "inStart", "startFile");
bindDrop("dropEnd", "inEnd", "endFile");

/* ---------- başlat ---------- */
el("genForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = el("sendBtn");
  btn.disabled = true;
  try {
    const fd = new FormData();
    fd.append("prompt", el("promptInput").value.trim() || "hello");
    fd.append("resolution", state.resolution);
    fd.append("duration", String(state.duration));
    fd.append("ratio", state.ratio);
    fd.append("proxy_mode", el("proxyToggle").checked ? "1" : "0");
    if (state.startFile) fd.append("start_image", state.startFile);
    if (state.endFile) fd.append("end_image", state.endFile);

    const res = await fetch("/api/generate", { method: "POST", body: fd });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Başlatılamadı");
    state.selectedJobId = data.job_id;
    await sync();
    ensurePolling();
    toast("Başlatıldı");
    setView("stage");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

/* ---------- render ---------- */
function paintProg(container, step, status) {
  const idx = ORDER.indexOf(step);
  container.querySelectorAll("div").forEach((d) => {
    const i = ORDER.indexOf(d.dataset.step);
    d.classList.remove("on", "ok");
    if (status === "completed") { d.classList.add("ok"); return; }
    if (i >= 0 && idx >= 0 && i < idx) d.classList.add("ok");
    else if (i === idx || (status === "failed" && i === idx)) d.classList.add("on");
  });
}

function paintScreen(job, ids) {
  const vid = el(ids.video), blank = el(ids.blank), load = el(ids.loading);
  if (!job) {
    vid.hidden = true; vid.removeAttribute("src"); vid.removeAttribute("data-src");
    blank.hidden = false; load.hidden = true;
    return;
  }
  if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
    blank.hidden = true; load.hidden = true;
    const src = job.local_videos[0];
    if (vid.getAttribute("data-src") !== src) {
      vid.setAttribute("data-src", src);
      vid.src = src; vid.load();
    }
    vid.hidden = false;
  } else if (job.status === "failed") {
    vid.hidden = true; blank.hidden = true; load.hidden = false;
    el(ids.title).textContent = "Hata";
    el(ids.sub).textContent = job.error || "";
  } else {
    vid.hidden = true; blank.hidden = true; load.hidden = false;
    el(ids.title).textContent = job.step_label || "...";
    el(ids.sub).textContent = job.step === "polling" ? (job.poll_elapsed || 0) + " sn" : "";
  }
}

function renderLog(id, job) {
  const box = el(id);
  box.innerHTML = (job.logs || []).map((l) =>
    '<div' + (l.includes("HATA:") ? ' class="e"' : '') + '>' + esc(l) + "</div>"
  ).join("") || "—";
  box.scrollTop = box.scrollHeight;
}

function renderSelected(job) {
  if (!job) {
    el("infoBox").innerHTML = "—";
    el("logBox2").innerHTML = "—";
    el("dlMain").hidden = true;
    el("stageEmail").textContent = "—";
    return;
  }
  if (job.credits != null) el("credits").textContent = job.credits;
  el("timer").textContent = (job.elapsed || 0) + "s";
  const live = job.status === "running" || job.status === "queued";
  el("lamp").className = "dot " + (live ? "live" : "ok");
  el("lamp2").className = "dot " + (live ? "live" : "ok");
  el("stageEmail").textContent = job.email || "—";

  paintProg(el("prog"), job.step, job.status);
  paintProg(el("prog2"), job.step, job.status);

  paintScreen(job, { video: "vid1", blank: "blank1", loading: "loading1", title: "t1", sub: "s1" });
  paintScreen(job, { video: "vid2", blank: "blank2", loading: "loading2", title: "t2", sub: "s2" });

  renderLog("logBox", job);
  renderLog("logBox2", job);

  const dl = el("dlMain");
  if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
    dl.href = job.local_videos[0]; dl.hidden = false;
  } else dl.hidden = true;

  el("infoBox").innerHTML = [
    ["state", job.status],
    ["mode", job.mode_label],
    ["res", job.resolution],
    ["dur", job.duration + "s"],
    ["ratio", job.ratio],
    ["task", job.task_id || "—"],
    ["time", (job.elapsed || 0) + "s"]
  ].map(([k, v]) => '<div><span style="color:var(--ink-3)">' + k + '</span>  ' + esc(v) + "</div>").join("");
}

function pills(j) {
  return '<span class="pill ' + j.status + '">' + j.status + "</span>" +
    '<span class="pill">' + esc(j.resolution) + "</span>" +
    '<span class="pill">' + j.duration + "s</span>";
}

function renderMini(jobs) {
  const box = el("miniList");
  if (!jobs.length) { box.innerHTML = '<div class="empty">—</div>'; return; }
  box.innerHTML = jobs.slice(0, 6).map((j) => (
    '<div class="item ' + (j.id === state.selectedJobId ? "on" : "") + '" data-id="' + j.id + '">' +
      '<div class="item-body">' +
        '<div class="item-top">' + pills(j) + "</div>" +
        '<div class="item-p">' + esc(j.prompt) + "</div>" +
      "</div>" +
      '<button class="xbtn" data-del="' + j.id + '">' + ICON_DEL + "</button>" +
    "</div>"
  )).join("");

  box.querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation(); removeJob(b.dataset.del);
  }));
  box.querySelectorAll(".item").forEach((c) => c.addEventListener("click", () => {
    state.selectedJobId = c.dataset.id;
    renderSelected(state.jobs.find((x) => x.id === state.selectedJobId));
    renderMini(state.jobs);
  }));
}

function renderGallery(jobs) {
  const done = jobs.filter((j) => j.status === "completed" && j.local_videos && j.local_videos.length);
  [["nG"], ["nG2"]].forEach(([id]) => {
    el(id).hidden = !done.length;
    el(id).textContent = done.length;
  });

  const grid = el("galGrid");
  if (!done.length) { grid.innerHTML = '<div class="empty">—</div>'; return; }

  grid.innerHTML = done.map((j) => (
    '<article class="gcard">' +
      '<div class="gmedia"><video src="' + j.local_videos[0] + '" controls muted loop playsinline preload="metadata"></video></div>' +
      '<div class="gbody">' +
        '<div class="item-top"><span class="pill completed">' + esc(j.resolution) + "</span>" +
          '<span class="pill">' + j.duration + "s</span>" +
          '<span class="pill">' + esc(j.ratio) + "</span></div>" +
        '<div class="gp">' + esc(j.prompt) + "</div>" +
        '<div class="gacts">' +
          '<button class="xbtn accent" data-gcopy="' + j.id + '" title="Kopyala">' +
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="11" height="11" rx="2.5"/><path d="M15 5.5H6.5A1.5 1.5 0 0 0 5 7v8.5"/></svg>' +
          "</button>" +
          '<a class="cta grow" style="min-height:40px;font-size:13px;border-radius:12px" href="' + j.local_videos[0] + '" download>' +
            ICON_DL + " İndir</a>" +
          '<button class="xbtn" data-gdel="' + j.id + '">' + ICON_DEL + "</button>" +
        "</div>" +
      "</div>" +
    "</article>"
  )).join("");

  grid.querySelectorAll("[data-gcopy]").forEach((b) => b.addEventListener("click", () => {
    const j = state.jobs.find((x) => x.id === b.dataset.gcopy);
    if (j) copyText(j.prompt);
  }));
  grid.querySelectorAll("[data-gdel]").forEach((b) => b.addEventListener("click", () => removeJob(b.dataset.gdel)));
}

function renderRows(jobs) {
  const rows = el("taskRows");
  if (!jobs.length) { rows.innerHTML = '<div class="empty">—</div>'; return; }
  rows.innerHTML = jobs.map((j) => (
    '<div class="item" data-row="' + j.id + '">' +
      '<div class="item-body">' +
        '<div class="item-top">' + pills(j) + '<span class="pill">' + esc(j.mode_label) + "</span></div>" +
        '<div class="item-p">' + esc(j.prompt) + "</div>" +
        '<div class="item-m">' + esc(j.ratio) + " · " + (j.elapsed || 0) + "s</div>" +
      "</div>" +
      (j.status === "completed" && j.local_videos && j.local_videos[0]
        ? '<a class="xbtn accent" href="' + j.local_videos[0] + '" download>' + ICON_DL + "</a>" : "") +
      '<button class="xbtn accent" data-open="' + j.id + '">' + ICON_OPEN + "</button>" +
      '<button class="xbtn" data-delrow="' + j.id + '">' + ICON_DEL + "</button>" +
    "</div>"
  )).join("");

  rows.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", () => {
    state.selectedJobId = b.dataset.open;
    renderSelected(state.jobs.find((x) => x.id === state.selectedJobId));
    renderMini(state.jobs);
    setView("stage");
  }));
  rows.querySelectorAll("[data-delrow]").forEach((b) => b.addEventListener("click", () => removeJob(b.dataset.delrow)));
}

/* ---------- kaldırma ---------- */
async function removeJob(id) {
  const job = state.jobs.find((j) => j.id === id);
  if (job && (job.status === "running" || job.status === "queued")) {
    toast("Devam eden görev kaldırılamaz", true);
    return;
  }
  try {
    const res = await fetch("/api/jobs/" + id, { method: "DELETE" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Kaldırılamadı");
    if (state.selectedJobId === id) state.selectedJobId = null;
    toast("Kaldırıldı");
    await sync();
  } catch (err) { toast(err.message, true); }
}

el("delSelected").addEventListener("click", () => {
  if (!state.selectedJobId) { toast("Görev yok", true); return; }
  removeJob(state.selectedJobId);
});

el("clearAll").addEventListener("click", async () => {
  try {
    const res = await fetch("/api/jobs", { method: "DELETE" });
    const data = await res.json();
    toast((data.deleted ? data.deleted.length : 0) + " temizlendi");
    state.selectedJobId = null;
    await sync();
  } catch (e) { toast("Okunamadı", true); }
});

el("logJump").addEventListener("click", () => {
  const b = el("logBox2");
  b.scrollTop = b.scrollHeight;
});

/* ---------- polling ---------- */
async function sync() {
  try {
    const res = await fetch("/api/jobs");
    const data = await res.json();
    const jobs = data.jobs || [];
    state.jobs = jobs;

    const active = jobs.filter((j) => j.status === "running" || j.status === "queued");
    [["nA"], ["nA2"]].forEach(([id]) => {
      el(id).hidden = !active.length;
      el(id).textContent = active.length;
    });

    if (!state.selectedJobId && jobs.length) state.selectedJobId = (active[0] || jobs[0]).id;
    const selected = jobs.find((j) => j.id === state.selectedJobId) || null;
    renderSelected(selected);
    if (!selected) paintScreen(null, { video: "vid2", blank: "blank2", loading: "loading2", title: "t2", sub: "s2" });

    renderMini(jobs);
    renderGallery(jobs);
    renderRows(jobs);

    if (!active.length && state.timer) { clearInterval(state.timer); state.timer = null; }
  } catch (e) { /* sessiz */ }
}

function ensurePolling() {
  if (!state.timer) state.timer = setInterval(sync, 1500);
}

window.addEventListener("DOMContentLoaded", async () => {
  await sync();
  if (state.jobs.some((j) => j.status === "running" || j.status === "queued")) ensurePolling();
});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
