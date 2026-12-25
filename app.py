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
# TEK KAYNAK İKON — sekme ikonu == uygulama ikonu == manifest ikonu
# ---------------------------------------------------------------------------
APP_ICON_SVG = r"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">
  <defs>
    <linearGradient id="g1" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#18181b"/>
      <stop offset="1" stop-color="#09090b"/>
    </linearGradient>
    <linearGradient id="g2" x1="0" y1="1" x2="1" y2="0">
      <stop offset="0" stop-color="#7c5cff"/>
      <stop offset="1" stop-color="#22d3ee"/>
    </linearGradient>
  </defs>
  <rect width="256" height="256" rx="60" fill="url(#g1)"/>
  <path d="M86 74v108" stroke="url(#g2)" stroke-width="22" stroke-linecap="round"/>
  <path d="M110 128 168 78" stroke="url(#g2)" stroke-width="22" stroke-linecap="round"/>
  <path d="M110 128 172 178" stroke="url(#g2)" stroke-width="22" stroke-linecap="round"/>
  <circle cx="196" cy="58" r="11" fill="#22d3ee"/>
</svg>"""

MANIFEST = {
    "id": "k3l",
    "name": "Kling 3",
    "short_name": "K3",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#09090b",
    "theme_color": "#09090b",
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

        sc = 8
        s = size * sc
        img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)

        for y in range(s):
            t = y / s
            d.line([(0, y), (s, y)], fill=(
                int(24 + (9 - 24) * t), int(24 + (9 - 24) * t), int(27 + (11 - 27) * t), 255
            ))

        mask = Image.new("L", (s, s), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, s - 1, s - 1], radius=int(s * 0.234), fill=255)
        img.putalpha(mask)

        violet = (124, 92, 255, 255)
        cyan = (34, 211, 238, 255)
        w = int(s * 0.086)
        d.line([(int(s * 0.336), int(s * 0.289)), (int(s * 0.336), int(s * 0.711))], fill=cyan, width=w)
        d.line([(int(s * 0.43), int(s * 0.5)), (int(s * 0.656), int(s * 0.305))], fill=violet, width=w)
        d.line([(int(s * 0.43), int(s * 0.5)), (int(s * 0.672), int(s * 0.695))], fill=violet, width=w)
        r = int(s * 0.043)
        d.ellipse([int(s * 0.766) - r, int(s * 0.227) - r, int(s * 0.766) + r, int(s * 0.227) + r], fill=cyan)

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
# ARAYÜZ v4 — sıfır metin, saf ikon arayüz, tam mobil
# ---------------------------------------------------------------------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="dark">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, viewport-fit=cover" />
<meta name="theme-color" content="#09090b" />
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

<script>try{var t=localStorage.getItem('k3-theme');if(t)document.documentElement.setAttribute('data-theme',t);else if(matchMedia('(prefers-color-scheme:light)').matches)document.documentElement.setAttribute('data-theme','light')}catch(e){}</script>

<style>
  :root {
    --bg: #09090b;
    --surface: #121216;
    --surface-2: #191920;
    --line: #23232c;
    --line-2: #32323e;
    --ink: #fafafa;
    --ink-2: #a7a7b4;
    --ink-3: #64646f;
    --a1: #7c5cff;
    --a2: #22d3ee;
    --ok: #34d399;
    --err: #fb7185;
    --r-lg: 24px;
    --r-md: 16px;
    --r-sm: 12px;
    --sb: env(safe-area-inset-bottom, 0px);
    --st: env(safe-area-inset-top, 0px);
    --sans: -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Inter', 'Segoe UI', Roboto, system-ui, sans-serif;
    --mono: ui-monospace, 'SF Mono', 'JetBrains Mono', Menlo, monospace;
  }
  html[data-theme="light"] {
    --bg: #fafaf9;
    --surface: #ffffff;
    --surface-2: #f4f4f5;
    --line: #e4e4e7;
    --line-2: #d4d4d8;
    --ink: #18181b;
    --ink-2: #52525b;
    --ink-3: #a1a1aa;
    --a1: #6d4dff;
    --a2: #0ea5e9;
    --ok: #10b981;
    --err: #e11d48;
  }

  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html { -webkit-text-size-adjust: 100%; }
  html, body { margin: 0; padding: 0; width: 100%; max-width: 100%; overflow-x: hidden; }
  body {
    min-height: 100dvh;
    background: var(--bg);
    color: var(--ink);
    font-family: var(--sans);
    font-size: 15px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
    overscroll-behavior-y: none;
  }
  button, input, textarea { font: inherit; color: inherit; }
  button { touch-action: manipulation; }
  a { color: inherit; text-decoration: none; }
  ::selection { background: var(--a1); color: #fff; }
  ::-webkit-scrollbar { width: 0; height: 0; }

  /* ===== SHELL ===== */
  .app { min-height: 100dvh; display: flex; flex-direction: column; }

  .topbar {
    position: sticky; top: 0; z-index: 40;
    padding-top: var(--st);
    background: color-mix(in srgb, var(--bg) 78%, transparent);
    backdrop-filter: saturate(180%) blur(20px);
    -webkit-backdrop-filter: saturate(180%) blur(20px);
    transition: border-color .2s ease;
    border-bottom: 1px solid transparent;
  }
  .topbar.solid { border-color: var(--line); }
  .topbar-in {
    max-width: 1100px; margin: 0 auto;
    display: flex; align-items: center; gap: 8px;
    padding: 10px 14px;
  }
  .mark { width: 34px; height: 34px; border-radius: 11px; flex: 0 0 auto; display: block; }

  .spacer { margin-left: auto; }

  .tstat {
    display: inline-flex; align-items: center; gap: 6px;
    height: 36px; padding: 0 12px;
    border-radius: 12px;
    background: var(--surface);
    border: 1px solid var(--line);
    font-family: var(--mono); font-size: 12px; font-weight: 500;
    color: var(--ink-2);
    white-space: nowrap;
  }
  .tstat b { color: var(--ink); font-weight: 600; }
  .tstat .led { width: 7px; height: 7px; border-radius: 50%; background: var(--ink-3); flex: 0 0 auto; }
  .tstat .led.live { background: var(--a2); animation: pulse 1.3s ease-in-out infinite; }
  .tstat .led.ok { background: var(--ok); }
  @keyframes pulse { 50% { opacity: .25; } }

  .ibtn {
    width: 42px; height: 42px; flex: 0 0 auto;
    display: grid; place-items: center;
    border-radius: 13px;
    border: 1px solid var(--line);
    background: var(--surface);
    color: var(--ink-2);
    cursor: pointer;
    transition: transform .14s ease, color .15s ease, border-color .15s ease, background .15s ease;
  }
  .ibtn svg { width: 19px; height: 19px; }
  .ibtn:active { transform: scale(.92); }
  .ibtn:hover { color: var(--ink); border-color: var(--line-2); }
  .ibtn.hot { color: var(--err); }
  .ibtn.hot:hover { border-color: var(--err); }
  .ibtn.on { color: var(--a2); border-color: var(--a2); }

  /* desktop tab bar */
  .railbar { display: none; }
  @media (min-width: 820px) {
    .railbar {
      display: flex; gap: 4px;
      padding: 4px; margin-left: 10px;
      border-radius: 15px;
      background: var(--surface);
      border: 1px solid var(--line);
    }
    .railbtn {
      display: inline-flex; align-items: center; gap: 8px;
      height: 36px; padding: 0 14px;
      border: 0; border-radius: 11px;
      background: transparent; color: var(--ink-2);
      font-size: 13px; font-weight: 500;
      cursor: pointer; white-space: nowrap;
      transition: background .18s ease, color .18s ease;
    }
    .railbtn svg { width: 16px; height: 16px; }
    .railbtn.on { background: var(--ink); color: var(--bg); }
    html[data-theme="light"] .railbtn.on { background: var(--ink); color: #fff; }
  }

  .stage-area {
    flex: 1; width: 100%;
    max-width: 1100px; margin: 0 auto;
    padding: 12px 14px 22px;
    padding-bottom: calc(22px + var(--dock-h, 0px) + var(--sb));
  }
  @media (min-width: 820px) { .stage-area { padding-bottom: 34px; } }

  .pane { display: none; }
  .pane.on { display: block; animation: fade .22s cubic-bezier(.2,.8,.3,1); }
  @keyframes fade { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }

  /* ===== SURFACES ===== */
  .sheet {
    background: var(--surface);
    border: 1px solid var(--line);
    border-radius: var(--r-lg);
    overflow: hidden;
  }
  .block { padding: 14px; border-bottom: 1px solid var(--line); }
  .block:last-child { border-bottom: 0; }

  /* ===== TEXTAREA ===== */
  .prompt-wrap { position: relative; }
  textarea {
    width: 100%;
    min-height: 116px; max-height: 38vh;
    resize: none;
    padding: 15px 15px 28px;
    border-radius: var(--r-md);
    border: 1px solid var(--line);
    background: var(--surface-2);
    font-size: 15px; line-height: 1.55;
    outline: none;
    transition: border-color .18s, box-shadow .18s, background .18s;
  }
  textarea::placeholder { color: var(--ink-3); }
  textarea:focus {
    border-color: var(--a1);
    background: var(--surface);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--a1) 20%, transparent);
  }
  .tnum {
    position: absolute; right: 12px; bottom: 8px;
    font-family: var(--mono); font-size: 10.5px; color: var(--ink-3);
    pointer-events: none;
  }

  /* ===== SEGMENTED PILLS ===== */
  .pills {
    display: flex; gap: 4px; padding: 4px;
    border-radius: 15px;
    background: var(--surface-2);
  }
  .pills.wrap { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .pills button {
    flex: 1; min-width: 0;
    height: 42px; padding: 0 6px;
    border: 0; border-radius: 11px;
    background: transparent; color: var(--ink-2);
    font-size: 13.5px; font-weight: 600; letter-spacing: -0.01em;
    cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    transition: background .18s ease, color .18s ease, transform .12s ease, box-shadow .18s ease;
  }
  .pills button:active { transform: scale(.96); }
  .pills button.on {
    background: var(--surface);
    color: var(--ink);
    box-shadow: 0 2px 10px rgba(0,0,0,.28);
  }
  html[data-theme="light"] .pills button.on { box-shadow: 0 2px 8px rgba(0,0,0,.10); }
  .pills button.on.hi {
    background: linear-gradient(135deg, var(--a1), var(--a2));
    color: #fff;
  }

  /* ===== DURATION ===== */
  .dur { display: flex; align-items: center; gap: 14px; }
  .dur-val {
    min-width: 54px;
    font-size: 32px; font-weight: 700; letter-spacing: -0.04em;
    font-variant-numeric: tabular-nums; line-height: 1;
    background: linear-gradient(135deg, var(--a1), var(--a2));
    -webkit-background-clip: text; background-clip: text;
    -webkit-text-fill-color: transparent;
  }
  input[type=range] {
    -webkit-appearance: none; appearance: none;
    flex: 1; min-width: 0; height: 30px; background: transparent; outline: none;
  }
  input[type=range]::-webkit-slider-runnable-track {
    height: 5px; border-radius: 99px;
    background: linear-gradient(90deg, var(--a1) var(--pct,30%), var(--a2) var(--pct,30%));
    opacity: .45;
  }
  input[type=range]::-webkit-slider-thumb {
    -webkit-appearance: none; appearance: none;
    width: 24px; height: 24px; margin-top: -10px;
    border-radius: 50%;
    background: linear-gradient(135deg, var(--a1), var(--a2));
    border: 3px solid var(--surface);
    box-shadow: 0 3px 14px color-mix(in srgb, var(--a1) 55%, transparent);
    cursor: pointer;
  }
  input[type=range]::-moz-range-track { height: 5px; border-radius: 99px; background: var(--line-2); }
  input[type=range]::-moz-range-progress { height: 5px; border-radius: 99px; background: var(--a1); }
  input[type=range]::-moz-range-thumb {
    width: 24px; height: 24px; border-radius: 50%;
    background: var(--a1); border: 3px solid var(--surface); cursor: pointer;
  }

  /* ===== FRAME UPLOAD ===== */
  .frames { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .drop {
    position: relative; overflow: hidden;
    min-height: 110px;
    border-radius: var(--r-md);
    border: 1.5px dashed var(--line-2);
    background: var(--surface-2);
    display: grid; place-items: center;
    cursor: pointer;
    transition: border-color .18s, background .18s, transform .12s;
  }
  .drop:active { transform: scale(.98); }
  .drop:hover, .drop.over { border-color: var(--a2); background: color-mix(in srgb, var(--a2) 8%, var(--surface-2)); }
  .drop input { display: none; }
  .drop .plus {
    width: 34px; height: 34px; border-radius: 11px;
    display: grid; place-items: center;
    background: var(--surface); color: var(--a2);
    border: 1px solid var(--line);
  }
  .drop .plus svg { width: 17px; height: 17px; }
  .drop img.pv { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .pv-x {
    position: absolute; top: 6px; right: 6px; z-index: 3;
    width: 26px; height: 26px; border-radius: 50%;
    display: grid; place-items: center;
    border: 0; cursor: pointer;
    background: rgba(9,9,11,.82); color: #fff;
    font-size: 13px; line-height: 1;
    backdrop-filter: blur(6px);
  }

  /* ===== SWITCH ===== */
  .rrow { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .rrow .ric { display: inline-flex; align-items: center; gap: 9px; color: var(--ink-2); font-size: 13.5px; font-weight: 600; }
  .rrow .ric svg { width: 18px; height: 18px; color: var(--ink-3); }
  .sw { position: relative; width: 50px; height: 30px; flex: 0 0 auto; }
  .sw input { opacity: 0; width: 0; height: 0; position: absolute; }
  .sw i {
    position: absolute; inset: 0; border-radius: 99px;
    background: var(--line-2); cursor: pointer;
    transition: background .22s ease;
  }
  .sw i::after {
    content: ""; position: absolute; top: 3px; left: 3px;
    width: 24px; height: 24px; border-radius: 50%;
    background: #fff; box-shadow: 0 1px 4px rgba(0,0,0,.35);
    transition: transform .22s cubic-bezier(.3,1.35,.55,1);
  }
  .sw input:checked + i { background: linear-gradient(135deg, var(--a1), var(--a2)); }
  .sw input:checked + i::after { transform: translateX(20px); }

  /* ===== CTA ===== */
  .cta {
    width: 100%; min-height: 58px;
    display: flex; align-items: center; justify-content: center; gap: 10px;
    padding: 0 20px;
    border: 0; border-radius: 18px;
    background: linear-gradient(135deg, var(--a1), var(--a2));
    color: #fff;
    font-size: 16px; font-weight: 700; letter-spacing: -0.01em;
    cursor: pointer;
    box-shadow: 0 10px 32px color-mix(in srgb, var(--a1) 40%, transparent);
    transition: transform .15s ease, box-shadow .2s ease, opacity .2s ease;
  }
  .cta:hover:not(:disabled) { transform: translateY(-2px); box-shadow: 0 16px 42px color-mix(in srgb, var(--a1) 50%, transparent); }
  .cta:active:not(:disabled) { transform: scale(.982); }
  .cta:disabled { opacity: .5; cursor: not-allowed; }
  .cta svg { width: 19px; height: 19px; }
  .cta .c { font-family: var(--mono); font-size: 12px; font-weight: 500; opacity: .92; }

  /* ===== GRID ===== */
  .grid { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; }
  @media (min-width: 820px) { .grid { grid-template-columns: minmax(0, 1fr) 380px; gap: 18px; align-items: start; } }
  .col { display: flex; flex-direction: column; gap: 12px; min-width: 0; }

  /* ===== SCREEN ===== */
  .screen {
    position: relative; overflow: hidden;
    border-radius: var(--r-lg);
    background: #050507;
    border: 1px solid var(--line);
    aspect-ratio: 16 / 10;
    display: grid; place-items: center;
  }
  @media (min-width: 820px) { .screen { aspect-ratio: 4 / 3; } }
  .screen video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; background: #000; }
  .ring {
    width: 46px; height: 46px; margin: 0 auto 14px;
    border-radius: 50%;
    border: 3px solid color-mix(in srgb, var(--ink) 10%, transparent);
    border-top-color: var(--a2);
    border-right-color: var(--a1);
    animation: spin .85s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .scr-msg { text-align: center; padding: 22px; max-width: 320px; }
  .scr-msg .h { font-size: 16px; font-weight: 700; color: #fafafa; letter-spacing: -0.02em; }
  .scr-msg .p { font-size: 12px; color: rgba(250,250,250,.55); margin-top: 4px; overflow-wrap: anywhere; }
  .scr-idle {
    width: 58px; height: 58px; margin: 0 auto;
    border-radius: 19px; display: grid; place-items: center;
    background: color-mix(in srgb, var(--a1) 12%, transparent);
    border: 1px solid color-mix(in srgb, var(--a1) 30%, transparent);
    color: var(--a2);
  }
  .scr-idle svg { width: 26px; height: 26px; }

  /* ===== PROGRESS ===== */
  .track { display: flex; gap: 5px; }
  .track i {
    flex: 1; height: 4px; border-radius: 99px;
    background: var(--line);
    transition: background .35s ease;
  }
  .track i.ok { background: var(--a1); }
  .track i.on { background: linear-gradient(90deg, var(--a1), var(--a2)); animation: pulse 1.1s ease-in-out infinite; }

  /* ===== LIST CARDS ===== */
  .jlist { display: flex; flex-direction: column; gap: 8px; }
  .jcard {
    display: flex; align-items: center; gap: 10px;
    padding: 11px 12px;
    border-radius: var(--r-md);
    border: 1px solid var(--line);
    background: var(--surface);
    cursor: pointer;
    transition: border-color .16s ease, background .16s ease, transform .12s ease;
  }
  .jcard:active { transform: scale(.99); }
  .jcard.on {
    border-color: var(--a1);
    background: color-mix(in srgb, var(--a1) 8%, var(--surface));
  }
  .jmain { flex: 1; min-width: 0; }
  .jrow { display: flex; align-items: center; gap: 5px; margin-bottom: 4px; flex-wrap: wrap; }
  .jprompt { font-size: 13.5px; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .jmeta { font-family: var(--mono); font-size: 10.5px; color: var(--ink-3); margin-top: 3px; }

  .tag {
    font-family: var(--mono); font-size: 10px; font-weight: 500;
    padding: 2px 7px; border-radius: 6px;
    background: color-mix(in srgb, var(--ink) 8%, transparent);
    color: var(--ink-2);
    white-space: nowrap;
  }
  html[data-theme="light"] .tag { background: var(--surface-2); }
  .tag.running { background: color-mix(in srgb, var(--a2) 16%, transparent); color: var(--a2); }
  .tag.completed { background: color-mix(in srgb, var(--ok) 16%, transparent); color: var(--ok); }
  .tag.failed { background: color-mix(in srgb, var(--err) 16%, transparent); color: var(--err); }

  .sq {
    width: 38px; height: 38px; flex: 0 0 auto;
    display: grid; place-items: center;
    border-radius: 12px;
    border: 1px solid var(--line);
    background: var(--surface);
    color: var(--ink-3);
    cursor: pointer;
    transition: all .15s ease;
  }
  .sq svg { width: 16px; height: 16px; }
  .sq:hover, .sq:active { color: var(--ink); border-color: var(--line-2); }
  .sq.hot:hover, .sq.hot:active { color: var(--err); border-color: var(--err); }
  .sq.cy:hover, .sq.cy:active { color: var(--a2); border-color: var(--a2); }

  .logpane {
    max-height: 170px; overflow-y: auto;
    padding: 11px 12px;
    border-radius: var(--r-md);
    border: 1px solid var(--line);
    background: var(--surface-2);
    font-family: var(--mono); font-size: 10.5px; line-height: 1.7;
    color: var(--ink-2);
    overflow-wrap: anywhere;
    -webkit-overflow-scrolling: touch;
  }
  .logpane .e { color: var(--err); }

  /* ===== GALLERY ===== */
  .ggrid { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; }
  @media (min-width: 480px) { .ggrid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (min-width: 900px) { .ggrid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
  .gcard { background: var(--surface); border: 1px solid var(--line); border-radius: var(--r-lg); overflow: hidden; }
  .gvid { aspect-ratio: 16 / 9; background: #000; display: block; width: 100%; object-fit: contain; }
  .gbody { padding: 12px; display: flex; flex-direction: column; gap: 10px; }
  .gprompt {
    font-size: 13px;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
    overflow: hidden; overflow-wrap: anywhere;
  }
  .gacts { display: flex; align-items: center; gap: 8px; }
  .gdl {
    flex: 1;
    display: inline-flex; align-items: center; justify-content: center; gap: 7px;
    height: 42px; border-radius: 13px;
    background: linear-gradient(135deg, var(--a1), var(--a2));
    color: #fff; font-size: 13px; font-weight: 700;
    box-shadow: 0 6px 20px color-mix(in srgb, var(--a1) 30%, transparent);
  }
  .gdl svg { width: 16px; height: 16px; }

  /* ===== DOCK ===== */
  .dock {
    position: fixed; z-index: 50;
    left: 10px; right: 10px;
    bottom: calc(10px + var(--sb));
    display: flex; gap: 4px;
    padding: 7px;
    border-radius: 24px;
    background: color-mix(in srgb, var(--surface) 82%, transparent);
    border: 1px solid var(--line);
    box-shadow: 0 16px 50px rgba(0,0,0,.45);
    backdrop-filter: saturate(180%) blur(22px);
    -webkit-backdrop-filter: saturate(180%) blur(22px);
  }
  @media (min-width: 820px) { .dock { display: none; } }
  .dock button {
    position: relative; flex: 1;
    display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3px;
    height: 54px; padding: 0;
    border: 0; border-radius: 18px;
    background: transparent;
    color: var(--ink-3);
    font-size: 10px; font-weight: 600;
    cursor: pointer;
    transition: color .18s ease, background .18s ease, transform .12s ease;
  }
  .dock button svg { width: 22px; height: 22px; }
  .dock button.on {
    color: #fff;
    background: linear-gradient(135deg, var(--a1), var(--a2));
    box-shadow: 0 8px 22px color-mix(in srgb, var(--a1) 45%, transparent);
  }
  .dock button:active { transform: scale(.94); }
  .dock .n {
    position: absolute; top: 3px; right: calc(50% - 23px);
    min-width: 17px; height: 17px; padding: 0 4px;
    border-radius: 99px;
    background: var(--err); color: #fff;
    font: 600 9.5px/17px var(--mono); text-align: center;
  }

  /* ===== TOAST ===== */
  .toasts {
    position: fixed; z-index: 90;
    left: 50%; transform: translateX(-50%);
    bottom: calc(86px + var(--sb));
    display: flex; flex-direction: column; gap: 8px;
    width: min(380px, calc(100vw - 28px));
    pointer-events: none;
  }
  @media (min-width: 820px) { .toasts { bottom: 26px; } }
  .toast {
    padding: 13px 16px; border-radius: 15px;
    background: var(--ink); color: var(--bg);
    font-size: 13px; font-weight: 600;
    box-shadow: 0 18px 50px rgba(0,0,0,.5);
    animation: tin .22s cubic-bezier(.2,.9,.3,1);
  }
  .toast.err { background: var(--err); color: #fff; }
  @keyframes tin { from { opacity: 0; transform: translateY(12px) scale(.96); } to { opacity: 1; transform: none; } }

  .blank { text-align: center; padding: 44px 16px; color: var(--ink-3); font-size: 13px; }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation-duration: .001ms !important; transition-duration: .001ms !important; }
  }
</style>
</head>
<body>

<svg style="position:absolute;width:0;height:0;overflow:hidden" aria-hidden="true">
  <symbol id="mark" viewBox="0 0 256 256">
    <defs>
      <linearGradient id="mg1" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#18181b"/><stop offset="1" stop-color="#09090b"/>
      </linearGradient>
      <linearGradient id="mg2" x1="0" y1="1" x2="1" y2="0">
        <stop offset="0" stop-color="#7c5cff"/><stop offset="1" stop-color="#22d3ee"/>
      </linearGradient>
    </defs>
    <rect width="256" height="256" rx="60" fill="url(#mg1)"/>
    <path d="M86 74v108" stroke="url(#mg2)" stroke-width="22" stroke-linecap="round"/>
    <path d="M110 128 168 78" stroke="url(#mg2)" stroke-width="22" stroke-linecap="round"/>
    <path d="M110 128 172 178" stroke="url(#mg2)" stroke-width="22" stroke-linecap="round"/>
    <circle cx="196" cy="58" r="11" fill="#22d3ee"/>
  </symbol>

  <symbol id="i-plus" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/></symbol>
  <symbol id="i-play" viewBox="0 0 24 24"><rect x="2.5" y="5" width="19" height="12.5" rx="3" fill="none" stroke="currentColor" stroke-width="1.9"/><path d="M8 20.5h8" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></symbol>
  <symbol id="i-gal" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="15" rx="3" fill="none" stroke="currentColor" stroke-width="1.9"/><path d="M10 9.2l4.6 2.8-4.6 2.8z" fill="currentColor"/></symbol>
  <symbol id="i-list" viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h10" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/></symbol>
  <symbol id="i-del" viewBox="0 0 24 24"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-dl" viewBox="0 0 24 24"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-copy" viewBox="0 0 24 24"><rect x="9" y="9" width="11" height="11" rx="3" fill="none" stroke="currentColor" stroke-width="1.9"/><path d="M15 5.6H6.6A1.6 1.6 0 0 0 5 7.2V15.6" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></symbol>
  <symbol id="i-moon" viewBox="0 0 24 24"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4.2" fill="none" stroke="currentColor" stroke-width="1.9"/><path d="M12 3v2m0 14v2M5.6 5.6 7 7M17 17l1.4 1.4M3 12h2m14 0h2M5.6 18.4 7 17M17 7l1.4-1.4" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></symbol>
  <symbol id="i-proxy" viewBox="0 0 24 24"><path d="M12 3l7.5 3.5v5.8c0 4.2-3 7.6-7.5 9-4.5-1.4-7.5-4.8-7.5-9V6.5L12 3z" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linejoin="round"/></symbol>
  <symbol id="i-go" viewBox="0 0 24 24"><path d="M5 12h13M12 5l7 7-7 7" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-down" viewBox="0 0 24 24"><path d="M12 5v14M6 13l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/></symbol>
</svg>

<div class="app">
  <header class="topbar" id="topbar">
    <div class="topbar-in">
      <svg class="mark"><use href="#mark"/></svg>

      <nav class="railbar">
        <button class="railbtn on" data-pane="gen">
          <svg><use href="#i-plus"/></svg> Oluştur
        </button>
        <button class="railbtn" data-pane="stage">
          <svg><use href="#i-play"/></svg> Sahne
          <span class="n" id="nA" hidden></span>
        </button>
        <button class="railbtn" data-pane="gallery">
          <svg><use href="#i-gal"/></svg> Galeri
          <span class="n" id="nG" hidden></span>
        </button>
        <button class="railbtn" data-pane="tasks">
          <svg><use href="#i-list"/></svg> Görevler
        </button>
      </nav>

      <span class="spacer"></span>

      <div class="tstat"><span class="led" id="led"></span><b id="credits">—</b></div>
      <div class="tstat"><b id="timer">0s</b></div>
      <button class="ibtn" id="themeBtn" aria-label="Theme">
        <svg id="themeIcon"><use href="#i-moon"/></svg>
      </button>
    </div>
  </header>

  <main class="stage-area">

    <!-- ============ OLUŞTUR ============ -->
    <section class="pane on" id="pane-gen">
      <div class="grid">
        <div class="sheet">
          <form id="genForm" autocomplete="off">
            <div class="block">
              <div class="prompt-wrap">
                <textarea id="promptInput" maxlength="2000" placeholder="⤷ prompt">hello</textarea>
                <span class="tnum" id="charCount">5</span>
              </div>
            </div>

            <div class="block">
              <div class="frames">
                <label class="drop" id="dropStart">
                  <input type="file" id="inStart" accept="image/*" />
                  <div class="plus"><svg><use href="#i-plus"/></svg></div>
                </label>
                <label class="drop" id="dropEnd">
                  <input type="file" id="inEnd" accept="image/*" />
                  <div class="plus"><svg><use href="#i-plus"/></svg></div>
                </label>
              </div>
            </div>

            <div class="block">
              <div class="pills" id="resGrid">
                <button type="button" class="on hi" data-res="480P">480P</button>
                <button type="button" data-res="720P">720P</button>
                <button type="button" data-res="1080P">1080P</button>
              </div>
            </div>

            <div class="block">
              <div class="dur">
                <div class="dur-val"><span id="durNum">6</span><small style="font-size:11px;-webkit-text-fill-color:var(--ink-3)">s</small></div>
                <input type="range" id="durRange" min="2" max="15" value="6" />
              </div>
            </div>

            <div class="block">
              <div class="pills wrap" id="ratioGrid">
                <button type="button" class="on" data-ratio="adaptive">Auto</button>
                <button type="button" data-ratio="16:9">16:9</button>
                <button type="button" data-ratio="9:16">9:16</button>
                <button type="button" data-ratio="1:1">1:1</button>
                <button type="button" data-ratio="4:3">4:3</button>
                <button type="button" data-ratio="3:4">3:4</button>
              </div>
            </div>

            <div class="block">
              <div class="rrow">
                <span class="ric"><svg><use href="#i-proxy"/></svg></span>
                <label class="sw">
                  <input type="checkbox" id="proxyToggle" {{ 'checked' if proxy_default else '' }} />
                  <i></i>
                </label>
              </div>
            </div>

            <div class="block">
              <button type="submit" class="cta" id="sendBtn">
                <span class="c" id="sendCost">42</span>
                <svg><use href="#i-go"/></svg>
              </button>
            </div>
          </form>
        </div>

        <div class="col">
          <div class="screen">
            <div class="scr-msg" id="blank1">
              <div class="scr-idle"><svg><use href="#i-plus"/></svg></div>
            </div>
            <div class="scr-msg" id="loading1" hidden>
              <div class="ring"></div>
              <div class="h" id="t1"></div>
              <div class="p" id="s1"></div>
            </div>
            <video id="vid1" hidden controls muted loop playsinline></video>
          </div>

          <div class="track" id="track1">
            <i data-s="auth"></i><i data-s="upload"></i><i data-s="submit"></i><i data-s="polling"></i><i data-s="download"></i>
          </div>

          <div class="jlist" id="miniList"></div>

          <div class="logpane" id="logBox">—</div>
        </div>
      </div>
    </section>

    <!-- ============ SAHNE ============ -->
    <section class="pane" id="pane-stage">
      <div class="col">
        <div class="screen" style="aspect-ratio:16/9">
          <div class="scr-msg" id="blank2">
            <div class="scr-idle"><svg><use href="#i-play"/></svg></div>
          </div>
          <div class="scr-msg" id="loading2" hidden>
            <div class="ring"></div>
            <div class="h" id="t2"></div>
            <div class="p" id="s2"></div>
          </div>
          <video id="vid2" hidden controls muted loop playsinline></video>
        </div>

        <div class="track" id="track2">
          <i data-s="auth"></i><i data-s="upload"></i><i data-s="submit"></i><i data-s="polling"></i><i data-s="download"></i>
        </div>

        <div style="display:flex; gap:9px">
          <a class="ibtn on" id="dlMain" hidden download><svg><use href="#i-dl"/></svg></a>
          <button class="ibtn hot" id="delSelected"><svg><use href="#i-del"/></svg></button>
          <span class="spacer"></span>
          <button class="ibtn" id="logJump"><svg><use href="#i-down"/></svg></button>
        </div>

        <div class="sheet">
          <div class="block" id="infoBox" style="font-family:var(--mono);font-size:11px;line-height:1.95;color:var(--ink-2)"></div>
          <div class="block" style="border-top:1px solid var(--line)">
            <div class="logpane" id="logBox2" style="max-height:250px;border:0;padding:0">—</div>
          </div>
        </div>
      </div>
    </section>

    <!-- ============ GALERİ ============ -->
    <section class="pane" id="pane-gallery">
      <div class="ggrid" id="galGrid"></div>
    </section>

    <!-- ============ GÖREVLER ============ -->
    <section class="pane" id="pane-tasks">
      <div style="display:flex; justify-content:flex-end; margin-bottom:10px">
        <button class="ibtn hot" id="clearAll"><svg><use href="#i-del"/></svg></button>
      </div>
      <div class="jlist" id="taskRows"></div>
    </section>

  </main>

  <nav class="dock" id="dock">
    <button class="on" data-pane="gen"><svg><use href="#i-plus"/></svg></button>
    <button data-pane="stage"><svg><use href="#i-play"/></svg><span class="n" id="nA2" hidden></span></button>
    <button data-pane="gallery"><svg><use href="#i-gal"/></svg><span class="n" id="nG2" hidden></span></button>
    <button data-pane="tasks"><svg><use href="#i-list"/></svg></button>
  </nav>
</div>

<div class="toasts" id="toasts"></div>

<script>
const RATES = { "480P": 7, "720P": 13, "1080P": 25 };
const ORDER = ["auth", "upload", "submit", "polling", "download"];
const $ = (id) => document.getElementById(id);
const S = (name) => '<svg><use href="#' + name + '"/></svg>';

const st = {
  res: "480P", ratio: "adaptive", dur: 6,
  startFile: null, endFile: null,
  selected: null, jobs: [], timer: null
};

function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[c]));
}

function toast(msg, err) {
  const n = document.createElement("div");
  n.className = "toast" + (err ? " err" : "");
  n.textContent = msg;
  $("toasts").appendChild(n);
  setTimeout(() => n.remove(), 2800);
}

async function copyText(t) {
  try { await navigator.clipboard.writeText(t || ""); toast("✓"); }
  catch (e) { toast("✕", true); }
}

/* ---------- theme ---------- */
function paintTheme() {
  const dark = document.documentElement.getAttribute("data-theme") === "dark";
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", dark ? "#09090b" : "#fafaf9");
  $("themeIcon").innerHTML = '<use href="#' + (dark ? "i-sun" : "i-moon") + '"/>';
}
paintTheme();
$("themeBtn").addEventListener("click", () => {
  const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  try { localStorage.setItem("k3-theme", next); } catch (e) {}
  paintTheme();
});

/* ---------- panes ---------- */
function setPane(p) {
  document.querySelectorAll(".pane").forEach((s) => s.classList.toggle("on", s.id === "pane-" + p));
  document.querySelectorAll(".railbtn, .dock button").forEach((b) => b.classList.toggle("on", b.dataset.pane === p));
  window.scrollTo(0, 0);
}
document.querySelectorAll(".railbtn, .dock button").forEach((b) =>
  b.addEventListener("click", () => setPane(b.dataset.pane))
);

window.addEventListener("scroll", () => {
  $("topbar").classList.toggle("solid", window.scrollY > 4);
}, { passive: true });

/* ---------- controls ---------- */
$("resGrid").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-res]");
  if (!b) return;
  st.res = b.dataset.res;
  $("resGrid").querySelectorAll("button").forEach((x) => {
    x.classList.toggle("on", x === b);
    x.classList.toggle("hi", x === b);
  });
  cost();
});

$("ratioGrid").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-ratio]");
  if (!b) return;
  st.ratio = b.dataset.ratio;
  $("ratioGrid").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
});

const rng = $("durRange");
function paintRng() {
  const p = ((rng.value - rng.min) / (rng.max - rng.min)) * 100;
  rng.style.setProperty("--pct", p + "%");
}
rng.addEventListener("input", () => {
  st.dur = Number(rng.value);
  $("durNum").textContent = st.dur;
  paintRng();
  cost();
});
paintRng();

$("promptInput").addEventListener("input", (e) => { $("charCount").textContent = e.target.value.length; });
$("charCount").textContent = $("promptInput").value.length;

function cost() {
  $("sendCost").textContent = st.dur * (RATES[st.res] || 7);
}
cost();

function bindDrop(dropId, inputId, key) {
  const drop = $(dropId), input = $(inputId);
  const render = (file) => {
    st[key] = file || null;
    drop.querySelectorAll("img.pv, .pv-x").forEach((n) => n.remove());
    if (file) {
      const img = document.createElement("img");
      img.className = "pv"; img.src = URL.createObjectURL(file); img.alt = "";
      const x = document.createElement("button");
      x.type = "button"; x.className = "pv-x"; x.textContent = "✕";
      x.addEventListener("click", (ev) => {
        ev.preventDefault(); ev.stopPropagation();
        input.value = ""; render(null);
      });
      drop.append(img, x);
    }
  };
  input.addEventListener("change", () => input.files && input.files[0] && render(input.files[0]));
  ["dragover", "dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault();
    drop.classList.toggle("over", ev === "dragover");
    if (ev === "drop" && e.dataTransfer.files[0]) render(e.dataTransfer.files[0]);
  }));
}
bindDrop("dropStart", "inStart", "startFile");
bindDrop("dropEnd", "inEnd", "endFile");

/* ---------- start ---------- */
$("genForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const b = $("sendBtn");
  b.disabled = true;
  try {
    const fd = new FormData();
    fd.append("prompt", $("promptInput").value.trim() || "hello");
    fd.append("resolution", st.res);
    fd.append("duration", String(st.dur));
    fd.append("ratio", st.ratio);
    fd.append("proxy_mode", $("proxyToggle").checked ? "1" : "0");
    if (st.startFile) fd.append("start_image", st.startFile);
    if (st.endFile) fd.append("end_image", st.endFile);

    const r = await fetch("/api/generate", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "✕");
    st.selected = d.job_id;
    await sync();
    ensurePoll();
    toast("✓");
    setPane("stage");
  } catch (err) {
    toast(err.message, true);
  } finally {
    b.disabled = false;
  }
});

/* ---------- render ---------- */
function paintTrack(container, step, status) {
  const idx = ORDER.indexOf(step);
  container.querySelectorAll("i").forEach((n) => {
    const i = ORDER.indexOf(n.dataset.s);
    n.classList.remove("on", "ok");
    if (status === "completed") { n.classList.add("ok"); return; }
    if (i >= 0 && idx >= 0 && i < idx) n.classList.add("ok");
    else if (i === idx) n.classList.add("on");
  });
}

function paintScreen(job, ids) {
  const v = $(ids.video), b = $(ids.blank), l = $(ids.loading);
  if (!job) {
    v.hidden = true; v.removeAttribute("src"); v.removeAttribute("data-src");
    b.hidden = false; l.hidden = true;
    return;
  }
  if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
    b.hidden = true; l.hidden = true;
    const src = job.local_videos[0];
    if (v.getAttribute("data-src") !== src) {
      v.setAttribute("data-src", src); v.src = src; v.load();
    }
    v.hidden = false;
  } else if (job.status === "failed") {
    v.hidden = true; b.hidden = true; l.hidden = false;
    $(ids.title).textContent = "✕";
    $(ids.sub).textContent = job.error || "";
  } else {
    v.hidden = true; b.hidden = true; l.hidden = false;
    $(ids.title).textContent = "";
    $(ids.sub).textContent = job.step === "polling" ? (job.poll_elapsed || 0) + "s" : "";
  }
}

function paintLog(id, job) {
  const box = $(id);
  box.innerHTML = (job.logs || []).map((l) =>
    '<div' + (l.includes("HATA:") ? ' class="e"' : '') + '>' + esc(l) + "</div>"
  ).join("") || "—";
  box.scrollTop = box.scrollHeight;
}

function renderSelected(job) {
  if (!job) {
    $("infoBox").innerHTML = "—";
    $("logBox2").innerHTML = "—";
    $("dlMain").hidden = true;
    return;
  }
  if (job.credits != null) $("credits").textContent = job.credits;
  $("timer").textContent = (job.elapsed || 0) + "s";
  const live = job.status === "running" || job.status === "queued";
  $("led").className = "led " + (live ? "live" : "ok");

  paintTrack($("track1"), job.step, job.status);
  paintTrack($("track2"), job.step, job.status);

  paintScreen(job, { video: "vid1", blank: "blank1", loading: "loading1", title: "t1", sub: "s1" });
  paintScreen(job, { video: "vid2", blank: "blank2", loading: "loading2", title: "t2", sub: "s2" });

  paintLog("logBox", job);
  paintLog("logBox2", job);

  const dl = $("dlMain");
  if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
    dl.href = job.local_videos[0]; dl.hidden = false;
  } else dl.hidden = true;

  $("infoBox").innerHTML = [
    ["st", job.status],
    ["res", job.resolution],
    ["dur", job.duration + "s"],
    ["ar", job.ratio],
    ["mode", job.mode_label],
    ["task", job.task_id || "—"],
    ["sec", (job.elapsed || 0)]
  ].map(([k, v]) =>
    '<div><span style="color:var(--ink-3)">' + k + '</span> ' + esc(v) + "</div>"
  ).join("");
}

function tags(j) {
  return '<span class="tag ' + j.status + '">' + j.status + "</span>" +
    '<span class="tag">' + esc(j.resolution) + "</span>" +
    '<span class="tag">' + j.duration + "s</span>";
}

function renderMini(jobs) {
  const box = $("miniList");
  if (!jobs.length) { box.innerHTML = '<div class="blank" style="padding:18px">—</div>'; return; }
  box.innerHTML = jobs.slice(0, 6).map((j) => (
    '<div class="jcard ' + (j.id === st.selected ? "on" : "") + '" data-id="' + j.id + '">' +
      '<div class="jmain">' +
        '<div class="jrow">' + tags(j) + "</div>" +
        '<div class="jprompt">' + esc(j.prompt) + "</div>" +
      "</div>" +
      '<button class="sq hot" data-del="' + j.id + '">' + S("i-del") + "</button>" +
    "</div>"
  )).join("");

  box.querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation(); removeJob(b.dataset.del);
  }));
  box.querySelectorAll(".jcard").forEach((c) => c.addEventListener("click", () => {
    st.selected = c.dataset.id;
    renderSelected(st.jobs.find((x) => x.id === st.selected));
    renderMini(st.jobs);
  }));
}

function renderGallery(jobs) {
  const done = jobs.filter((j) => j.status === "completed" && j.local_videos && j.local_videos.length);
  [["nG"], ["nG2"]].forEach(([id]) => {
    $(id).hidden = !done.length;
    $(id).textContent = done.length;
  });
  const g = $("galGrid");
  if (!done.length) { g.innerHTML = '<div class="blank">—</div>'; return; }

  g.innerHTML = done.map((j) => (
    '<article class="gcard">' +
      '<video class="gvid" src="' + j.local_videos[0] + '" controls muted loop playsinline preload="metadata"></video>' +
      '<div class="gbody">' +
        '<div class="jrow"><span class="tag completed">' + esc(j.resolution) + "</span>" +
          '<span class="tag">' + j.duration + "s</span>" +
          '<span class="tag">' + esc(j.ratio) + "</span></div>" +
        '<div class="gprompt">' + esc(j.prompt) + "</div>" +
        '<div class="gacts">' +
          '<button class="sq cy" data-copy="' + j.id + '">' + S("i-copy") + "</button>" +
          '<a class="gdl" href="' + j.local_videos[0] + '" download>' + S("i-dl") + "</a>" +
          '<button class="sq hot" data-gdel="' + j.id + '">' + S("i-del") + "</button>" +
        "</div>" +
      "</div>" +
    "</article>"
  )).join("");

  g.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", () => {
    const j = st.jobs.find((x) => x.id === b.dataset.copy);
    if (j) copyText(j.prompt);
  }));
  g.querySelectorAll("[data-gdel]").forEach((b) => b.addEventListener("click", () => removeJob(b.dataset.gdel)));
}

function renderRows(jobs) {
  const box = $("taskRows");
  if (!jobs.length) { box.innerHTML = '<div class="blank">—</div>'; return; }
  box.innerHTML = jobs.map((j) => (
    '<div class="jcard" data-row="' + j.id + '">' +
      '<div class="jmain">' +
        '<div class="jrow">' + tags(j) + "</div>" +
        '<div class="jprompt">' + esc(j.prompt) + "</div>" +
        '<div class="jmeta">' + esc(j.ratio) + " · " + esc(j.mode_label) + " · " + (j.elapsed || 0) + "s</div>" +
      "</div>" +
      (j.status === "completed" && j.local_videos && j.local_videos[0]
        ? '<a class="sq cy" href="' + j.local_videos[0] + '" download>' + S("i-dl") + "</a>" : "") +
      '<button class="sq" data-open="' + j.id + '">' + S("i-play") + "</button>" +
      '<button class="sq hot" data-delrow="' + j.id + '">' + S("i-del") + "</button>" +
    "</div>"
  )).join("");

  box.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", () => {
    st.selected = b.dataset.open;
    renderSelected(st.jobs.find((x) => x.id === st.selected));
    renderMini(st.jobs);
    setPane("stage");
  }));
  box.querySelectorAll("[data-delrow]").forEach((b) => b.addEventListener("click", () => removeJob(b.dataset.delrow)));
}

/* ---------- delete ---------- */
async function removeJob(id) {
  const j = st.jobs.find((x) => x.id === id);
  if (j && (j.status === "running" || j.status === "queued")) { toast("✕", true); return; }
  try {
    const r = await fetch("/api/jobs/" + id, { method: "DELETE" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "✕");
    if (st.selected === id) st.selected = null;
    toast("✓");
    await sync();
  } catch (err) { toast(err.message, true); }
}

$("delSelected").addEventListener("click", () => {
  if (!st.selected) { toast("✕", true); return; }
  removeJob(st.selected);
});

$("clearAll").addEventListener("click", async () => {
  try {
    const r = await fetch("/api/jobs", { method: "DELETE" });
    const d = await r.json();
    toast("✓ " + (d.deleted ? d.deleted.length : 0));
    st.selected = null;
    await sync();
  } catch (e) { toast("✕", true); }
});

$("logJump").addEventListener("click", () => {
  const b = $("logBox2"); b.scrollTop = b.scrollHeight;
});

/* ---------- polling ---------- */
async function sync() {
  try {
    const r = await fetch("/api/jobs");
    const d = await r.json();
    const jobs = d.jobs || [];
    st.jobs = jobs;

    const active = jobs.filter((j) => j.status === "running" || j.status === "queued");
    [["nA"], ["nA2"]].forEach(([id]) => {
      $(id).hidden = !active.length;
      $(id).textContent = active.length;
    });

    if (!st.selected && jobs.length) st.selected = (active[0] || jobs[0]).id;
    const sel = jobs.find((j) => j.id === st.selected) || null;
    renderSelected(sel);
    if (!sel) paintScreen(null, { video: "vid2", blank: "blank2", loading: "loading2", title: "t2", sub: "s2" });

    renderMini(jobs);
    renderGallery(jobs);
    renderRows(jobs);

    if (!active.length && st.timer) { clearInterval(st.timer); st.timer = null; }
  } catch (e) {}
}

function ensurePoll() {
  if (!st.timer) st.timer = setInterval(sync, 1500);
}

window.addEventListener("DOMContentLoaded", async () => {
  await sync();
  if (st.jobs.some((j) => j.status === "running" || j.status === "queued")) ensurePoll();
});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
