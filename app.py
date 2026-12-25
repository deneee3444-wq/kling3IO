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
    "background_color": "#0b0b0d",
    "theme_color": "#0b0b0d",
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
                int(43 + (11 - 43) * t), int(43 + (11 - 43) * t), int(49 + (13 - 49) * t), 255
            ))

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
# ARAYÜZ v5 — modern minimal, tam mobil, tek akış
# ---------------------------------------------------------------------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="dark">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<meta name="theme-color" content="#0b0b0d" />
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
  :root {
    --bg: #0b0b0d;
    --bg-2: #131316;
    --bg-3: #1b1b20;
    --ln: #232328;
    --ln-2: #2f2f36;
    --tx: #f4f4f5;
    --tx-2: #9b9ba6;
    --tx-3: #5c5c66;
    --ac: #ff8a5b;
    --ac-2: #ffc46b;
    --ac-ink: #1a0f08;
    --ok: #4ade80;
    --err: #ff6b6b;
    --sb: env(safe-area-inset-bottom, 0px);
    --st: env(safe-area-inset-top, 0px);
    --sans: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Inter', 'Segoe UI', Roboto, system-ui, sans-serif;
    --mono: ui-monospace, 'SF Mono', 'JetBrains Mono', Menlo, monospace;
  }
  html[data-theme="light"] {
    --bg: #f7f7f8;
    --bg-2: #ffffff;
    --bg-3: #f0f0f3;
    --ln: #e8e8ec;
    --ln-2: #d8d8de;
    --tx: #0b0b0d;
    --tx-2: #5f5f6b;
    --tx-3: #a8a8b3;
    --ac: #f4692f;
    --ac-2: #f7a53d;
    --ac-ink: #ffffff;
    --ok: #12a150;
    --err: #e5484d;
  }

  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html { -webkit-text-size-adjust: 100%; }
  html, body { margin: 0; padding: 0; width: 100%; max-width: 100%; overflow-x: hidden; }
  body {
    min-height: 100dvh;
    background: var(--bg);
    color: var(--tx);
    font-family: var(--sans);
    font-size: 15px;
    line-height: 1.45;
    -webkit-font-smoothing: antialiased;
    overscroll-behavior-y: none;
  }
  button, input, textarea { font: inherit; color: inherit; }
  button { touch-action: manipulation; }
  a { color: inherit; text-decoration: none; }
  ::selection { background: var(--ac); color: var(--ac-ink); }
  ::-webkit-scrollbar { width: 0; height: 0; }
  svg { display: block; }

  /* ===== SHELL ===== */
  .app { min-height: 100dvh; display: flex; flex-direction: column; }

  .bar {
    position: sticky; top: 0; z-index: 40;
    padding-top: var(--st);
    background: color-mix(in srgb, var(--bg) 80%, transparent);
    backdrop-filter: saturate(180%) blur(24px);
    -webkit-backdrop-filter: saturate(180%) blur(24px);
    border-bottom: 1px solid transparent;
    transition: border-color .25s ease;
  }
  .bar.solid { border-color: var(--ln); }
  .bar-in {
    max-width: 1080px; margin: 0 auto;
    display: flex; align-items: center; gap: 8px;
    padding: 9px 14px;
  }
  .mark { width: 32px; height: 32px; border-radius: 10px; flex: 0 0 auto; }

  .gap { margin-left: auto; }

  .pill {
    display: inline-flex; align-items: center; gap: 6px;
    height: 36px; padding: 0 12px;
    border-radius: 11px;
    background: var(--bg-2);
    border: 1px solid var(--ln);
    font-family: var(--mono); font-size: 12px; font-weight: 500;
    color: var(--tx-2);
    white-space: nowrap;
  }
  .pill b { color: var(--tx); font-weight: 600; }
  .led { width: 6px; height: 6px; border-radius: 50%; background: var(--tx-3); flex: 0 0 auto; }
  .led.live { background: var(--ac); animation: blink 1.3s ease-in-out infinite; }
  .led.ok { background: var(--ok); }
  @keyframes blink { 50% { opacity: .25; } }

  .btn-i {
    width: 42px; height: 42px; flex: 0 0 auto;
    display: grid; place-items: center;
    border-radius: 13px;
    border: 1px solid var(--ln);
    background: var(--bg-2);
    color: var(--tx-2);
    cursor: pointer;
    transition: transform .14s cubic-bezier(.3,1.3,.5,1), color .15s ease, border-color .15s ease, background .15s ease;
  }
  .btn-i svg { width: 19px; height: 19px; }
  .btn-i:active { transform: scale(.9); }
  .btn-i:hover { color: var(--tx); border-color: var(--ln-2); }
  .btn-i.bad:hover { color: var(--err); border-color: var(--err); }
  .btn-i.good:hover { color: var(--ac); border-color: var(--ac); }

  /* desktop nav: icon-only pill strip */
  .rail { display: none; }
  @media (min-width: 760px) {
    .rail {
      display: flex; align-items: center; gap: 4px;
      margin-left: 12px; padding: 4px;
      border-radius: 15px;
      background: var(--bg-2);
      border: 1px solid var(--ln);
    }
    .rail button {
      position: relative;
      width: 46px; height: 38px;
      display: grid; place-items: center;
      border: 0; border-radius: 11px;
      background: transparent; color: var(--tx-3);
      cursor: pointer;
      transition: background .18s ease, color .18s ease;
    }
    .rail button svg { width: 18px; height: 18px; }
    .rail button:hover { color: var(--tx-2); }
    .rail button.on { background: var(--tx); color: var(--bg); }
    .rail button .n {
      position: absolute; top: 3px; right: 5px;
      min-width: 15px; height: 15px; padding: 0 4px;
      border-radius: 99px;
      background: var(--ac); color: var(--ac-ink);
      font: 700 9px/15px var(--mono); text-align: center;
    }
  }

  .wrap {
    flex: 1; width: 100%;
    max-width: 1080px; margin: 0 auto;
    padding: 12px 14px 20px;
    padding-bottom: calc(20px + 74px + var(--sb));
  }
  @media (min-width: 760px) { .wrap { padding-bottom: 34px; } }

  .view { display: none; }
  .view.on { display: block; animation: enter .24s cubic-bezier(.2,.8,.3,1); }
  @keyframes enter { from { opacity: 0; transform: translateY(7px); } to { opacity: 1; transform: none; } }

  /* ===== PANELS ===== */
  .panel {
    background: var(--bg-2);
    border: 1px solid var(--ln);
    border-radius: 22px;
    overflow: hidden;
  }
  .row { padding: 13px 14px; border-bottom: 1px solid var(--ln); }
  .row:last-child { border-bottom: 0; }

  /* ===== TEXTAREA ===== */
  .ta-wrap { position: relative; }
  textarea {
    display: block; width: 100%;
    min-height: 120px; max-height: 40vh;
    resize: none;
    padding: 15px 15px 30px;
    border-radius: 16px;
    border: 1px solid var(--ln);
    background: var(--bg-3);
    font-size: 15px; line-height: 1.55;
    outline: none;
    transition: border-color .18s ease, box-shadow .18s ease, background .18s ease;
  }
  textarea::placeholder { color: var(--tx-3); }
  textarea:focus {
    border-color: var(--ac);
    background: var(--bg-2);
    box-shadow: 0 0 0 3px color-mix(in srgb, var(--ac) 18%, transparent);
  }
  .ta-n { position: absolute; right: 13px; bottom: 9px; font-family: var(--mono); font-size: 10.5px; color: var(--tx-3); pointer-events: none; }

  /* ===== SEGMENTED ===== */
  .seg {
    display: flex; gap: 3px;
    padding: 4px;
    border-radius: 16px;
    background: var(--bg-3);
  }
  .seg.grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .seg button {
    flex: 1; min-width: 0;
    height: 44px; padding: 0 6px;
    border: 0; border-radius: 12px;
    background: transparent; color: var(--tx-2);
    font-size: 13.5px; font-weight: 600; letter-spacing: -0.01em;
    cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    transition: background .18s ease, color .18s ease, transform .12s ease, box-shadow .2s ease;
  }
  .seg button:active { transform: scale(.96); }
  .seg button.on { background: var(--bg-2); color: var(--tx); box-shadow: 0 2px 10px rgba(0,0,0,.35); }
  html[data-theme="light"] .seg button.on { box-shadow: 0 2px 8px rgba(0,0,0,.09); }

  /* ===== RANGE ===== */
  .dur { display: flex; align-items: center; gap: 14px; }
  .dur b {
    min-width: 50px;
    font-size: 33px; font-weight: 700; letter-spacing: -0.045em;
    font-variant-numeric: tabular-nums; line-height: 1;
  }
  .dur b i { font-family: var(--mono); font-style: normal; font-size: 12px; font-weight: 500; color: var(--tx-3); }
  input[type=range] {
    -webkit-appearance: none; appearance: none;
    flex: 1; min-width: 0; height: 30px; background: transparent; outline: none;
  }
  input[type=range]::-webkit-slider-runnable-track {
    height: 4px; border-radius: 99px;
    background: linear-gradient(90deg, var(--ac) var(--p,30%), var(--ln-2) var(--p,30%));
  }
  input[type=range]::-webkit-slider-thumb {
    -webkit-appearance: none; appearance: none;
    width: 24px; height: 24px; margin-top: -10px;
    border-radius: 50%;
    background: var(--bg-2);
    border: 3px solid var(--ac);
    box-shadow: 0 3px 12px color-mix(in srgb, var(--ac) 45%, transparent);
    cursor: pointer;
  }
  input[type=range]::-moz-range-track { height: 4px; border-radius: 99px; background: var(--ln-2); }
  input[type=range]::-moz-range-progress { height: 4px; border-radius: 99px; background: var(--ac); }
  input[type=range]::-moz-range-thumb {
    width: 24px; height: 24px; border-radius: 50%; background: var(--bg-2);
    border: 3px solid var(--ac); cursor: pointer;
  }

  /* ===== DROPS ===== */
  .drops { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .drop {
    position: relative; overflow: hidden;
    height: 112px;
    border-radius: 16px;
    border: 1.5px dashed var(--ln-2);
    background: var(--bg-3);
    display: grid; place-items: center;
    cursor: pointer;
    transition: border-color .18s ease, background .18s ease, transform .12s ease;
  }
  .drop:active { transform: scale(.98); }
  .drop:hover, .drop.over { border-color: var(--ac); background: color-mix(in srgb, var(--ac) 7%, var(--bg-3)); }
  .drop input { display: none; }
  .drop .plus {
    width: 36px; height: 36px; border-radius: 12px;
    display: grid; place-items: center;
    background: var(--bg-2); color: var(--tx-3); border: 1px solid var(--ln);
    transition: color .18s ease, border-color .18s ease;
  }
  .drop:hover .plus, .drop.over .plus { color: var(--ac); border-color: var(--ac); }
  .drop .plus svg { width: 18px; height: 18px; }
  .drop img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .drop .x {
    position: absolute; top: 7px; right: 7px; z-index: 3;
    width: 26px; height: 26px; border-radius: 50%;
    display: grid; place-items: center;
    border: 0; cursor: pointer;
    background: rgba(11,11,13,.8); color: #fff;
    backdrop-filter: blur(8px);
  }
  .drop .x svg { width: 13px; height: 13px; }

  /* ===== SWITCH ROW ===== */
  .sw-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
  .sw-row .lb { display: inline-flex; align-items: center; gap: 10px; color: var(--tx-2); }
  .sw-row .lb svg { width: 19px; height: 19px; color: var(--tx-3); }
  .sw-row .lb b { font-size: 13.5px; font-weight: 600; }
  .sw { position: relative; width: 50px; height: 30px; flex: 0 0 auto; }
  .sw input { opacity: 0; width: 0; height: 0; position: absolute; }
  .sw i { position: absolute; inset: 0; border-radius: 99px; background: var(--ln-2); cursor: pointer; transition: background .22s ease; }
  .sw i::after {
    content: ""; position: absolute; top: 3px; left: 3px;
    width: 24px; height: 24px; border-radius: 50%;
    background: #fff; box-shadow: 0 1px 4px rgba(0,0,0,.35);
    transition: transform .22s cubic-bezier(.3,1.35,.55,1);
  }
  .sw input:checked + i { background: linear-gradient(135deg, var(--ac), var(--ac-2)); }
  .sw input:checked + i::after { transform: translateX(20px); }

  /* ===== CTA ===== */
  .cta {
    width: 100%; height: 60px;
    display: flex; align-items: center; justify-content: center; gap: 10px;
    border: 0; border-radius: 19px;
    background: linear-gradient(135deg, var(--ac), var(--ac-2));
    color: var(--ac-ink);
    font-size: 16px; font-weight: 700; letter-spacing: -0.01em;
    cursor: pointer;
    box-shadow: 0 10px 30px color-mix(in srgb, var(--ac) 36%, transparent);
    transition: transform .15s cubic-bezier(.3,1.2,.5,1), box-shadow .2s ease, opacity .2s ease;
  }
  .cta:hover:not(:disabled) { transform: translateY(-2px); box-shadow: 0 15px 40px color-mix(in srgb, var(--ac) 46%, transparent); }
  .cta:active:not(:disabled) { transform: scale(.98); }
  .cta:disabled { opacity: .45; cursor: not-allowed; }
  .cta svg { width: 19px; height: 19px; }
  .cta .c { font-family: var(--mono); font-size: 12px; font-weight: 600; opacity: .8; }

  /* ===== LAYOUT ===== */
  .cols { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; align-items: start; }
  @media (min-width: 760px) { .cols { grid-template-columns: minmax(0, 1fr) 372px; gap: 18px; } }
  .stack { display: flex; flex-direction: column; gap: 12px; min-width: 0; }

  /* ===== SCREEN ===== */
  .screen {
    position: relative; overflow: hidden;
    border-radius: 22px;
    background: #050506;
    border: 1px solid var(--ln);
    aspect-ratio: 16 / 10;
    display: grid; place-items: center;
  }
  @media (min-width: 760px) { .screen { aspect-ratio: 4 / 3; } }
  .screen video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; background: #000; }
  .ring {
    width: 44px; height: 44px; margin: 0 auto 15px;
    border-radius: 50%;
    border: 3px solid rgba(255,255,255,.09);
    border-top-color: var(--ac);
    animation: spin .8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .smsg { text-align: center; padding: 22px; max-width: 320px; }
  .smsg .h { font-size: 16px; font-weight: 700; color: #fafafa; letter-spacing: -0.02em; }
  .smsg .p { font-size: 12px; color: rgba(250,250,250,.5); margin-top: 3px; overflow-wrap: anywhere; }
  .idle {
    width: 56px; height: 56px; margin: 0 auto;
    border-radius: 18px; display: grid; place-items: center;
    background: rgba(255,255,255,.05);
    border: 1px solid rgba(255,255,255,.09);
    color: rgba(255,255,255,.42);
  }
  .idle svg { width: 24px; height: 24px; }

  /* ===== STEP TRACK ===== */
  .track { display: flex; gap: 5px; }
  .track i { flex: 1; height: 3px; border-radius: 99px; background: var(--ln); transition: background .35s ease; }
  .track i.ok { background: var(--ac); }
  .track i.on { background: linear-gradient(90deg, var(--ac), var(--ac-2)); animation: blink 1.1s ease-in-out infinite; }

  /* ===== JOB CARDS ===== */
  .jlist { display: flex; flex-direction: column; gap: 8px; }
  .jcard {
    display: flex; align-items: center; gap: 10px;
    padding: 11px 12px;
    border-radius: 16px;
    border: 1px solid var(--ln);
    background: var(--bg-2);
    cursor: pointer;
    transition: border-color .16s ease, background .16s ease, transform .12s ease;
  }
  .jcard:active { transform: scale(.99); }
  .jcard.on { border-color: var(--ac); background: color-mix(in srgb, var(--ac) 7%, var(--bg-2)); }
  .jmain { flex: 1; min-width: 0; }
  .jtagrow { display: flex; align-items: center; gap: 5px; margin-bottom: 4px; flex-wrap: wrap; }
  .jp { font-size: 13.5px; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .jm { font-family: var(--mono); font-size: 10.5px; color: var(--tx-3); margin-top: 3px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  .tg {
    font-family: var(--mono); font-size: 10px; font-weight: 500;
    padding: 2px 7px; border-radius: 6px;
    background: var(--bg-3); color: var(--tx-2);
    white-space: nowrap;
  }
  .tg.running { background: color-mix(in srgb, var(--ac) 18%, transparent); color: var(--ac); }
  .tg.completed { background: color-mix(in srgb, var(--ok) 18%, transparent); color: var(--ok); }
  .tg.failed { background: color-mix(in srgb, var(--err) 18%, transparent); color: var(--err); }

  .sq {
    width: 38px; height: 38px; flex: 0 0 auto;
    display: grid; place-items: center;
    border-radius: 12px;
    border: 1px solid var(--ln);
    background: var(--bg-2);
    color: var(--tx-3);
    cursor: pointer;
    transition: all .15s ease;
  }
  .sq svg { width: 16px; height: 16px; }
  .sq:hover, .sq:active { color: var(--tx); border-color: var(--ln-2); }
  .sq.bad:hover, .sq.bad:active { color: var(--err); border-color: var(--err); }
  .sq.good:hover, .sq.good:active { color: var(--ac); border-color: var(--ac); }

  .logs {
    max-height: 168px; overflow-y: auto;
    padding: 11px 12px;
    border-radius: 16px;
    border: 1px solid var(--ln);
    background: var(--bg-3);
    font-family: var(--mono); font-size: 10.5px; line-height: 1.7;
    color: var(--tx-2);
    overflow-wrap: anywhere;
    -webkit-overflow-scrolling: touch;
  }
  .logs .e { color: var(--err); }

  /* ===== GALLERY ===== */
  .ggrid { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; }
  @media (min-width: 460px) { .ggrid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (min-width: 880px) { .ggrid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
  .gcard { background: var(--bg-2); border: 1px solid var(--ln); border-radius: 22px; overflow: hidden; }
  .gvid { display: block; width: 100%; aspect-ratio: 16 / 9; background: #000; object-fit: contain; }
  .gbody { padding: 12px; display: flex; flex-direction: column; gap: 10px; }
  .gp { font-size: 13px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
  .gacts { display: flex; align-items: center; gap: 8px; }
  .gdl {
    flex: 1;
    display: inline-flex; align-items: center; justify-content: center;
    height: 40px; border-radius: 13px;
    background: linear-gradient(135deg, var(--ac), var(--ac-2));
    color: var(--ac-ink);
  }
  .gdl svg { width: 17px; height: 17px; }

  /* ===== DOCK ===== */
  .dock {
    position: fixed; z-index: 50;
    left: 12px; right: 12px;
    bottom: calc(12px + var(--sb));
    display: flex; gap: 4px;
    padding: 7px;
    border-radius: 26px;
    background: color-mix(in srgb, var(--bg-2) 84%, transparent);
    border: 1px solid var(--ln);
    box-shadow: 0 18px 50px rgba(0,0,0,.5);
    backdrop-filter: saturate(180%) blur(24px);
    -webkit-backdrop-filter: saturate(180%) blur(24px);
  }
  @media (min-width: 760px) { .dock { display: none; } }
  .dock button {
    position: relative; flex: 1;
    height: 54px; padding: 0;
    display: grid; place-items: center;
    border: 0; border-radius: 19px;
    background: transparent; color: var(--tx-3);
    cursor: pointer;
    transition: color .18s ease, background .18s ease, transform .13s cubic-bezier(.3,1.3,.5,1);
  }
  .dock button svg { width: 23px; height: 23px; }
  .dock button:active { transform: scale(.92); }
  .dock button.on {
    background: linear-gradient(135deg, var(--ac), var(--ac-2));
    color: var(--ac-ink);
    box-shadow: 0 8px 22px color-mix(in srgb, var(--ac) 42%, transparent);
  }
  .dock .n {
    position: absolute; top: 5px; right: calc(50% - 24px);
    min-width: 16px; height: 16px; padding: 0 4px;
    border-radius: 99px;
    background: var(--err); color: #fff;
    font: 700 9.5px/16px var(--mono); text-align: center;
  }

  /* ===== TOAST ===== */
  .toasts {
    position: fixed; z-index: 90;
    left: 50%; transform: translateX(-50%);
    bottom: calc(88px + var(--sb));
    display: flex; flex-direction: column; gap: 8px;
    width: min(360px, calc(100vw - 28px));
    pointer-events: none;
  }
  @media (min-width: 760px) { .toasts { bottom: 26px; } }
  .toast {
    padding: 13px 16px; border-radius: 16px;
    background: var(--tx); color: var(--bg);
    font-size: 13px; font-weight: 600;
    box-shadow: 0 18px 50px rgba(0,0,0,.55);
    animation: tin .22s cubic-bezier(.2,.9,.3,1);
  }
  .toast.err { background: var(--err); color: #fff; }
  @keyframes tin { from { opacity: 0; transform: translateY(12px) scale(.96); } to { opacity: 1; transform: none; } }

  .void { text-align: center; padding: 40px 16px; color: var(--tx-3); font-size: 13px; }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { animation-duration: .001ms !important; transition-duration: .001ms !important; }
  }
</style>
</head>
<body>

<svg style="position:absolute;width:0;height:0;overflow:hidden" aria-hidden="true">
  <symbol id="mark" viewBox="0 0 256 256">
    <defs>
      <linearGradient id="mk1" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#2b2b31"/><stop offset="1" stop-color="#0b0b0d"/>
      </linearGradient>
      <linearGradient id="mk2" x1="0" y1="1" x2="1" y2="0">
        <stop offset="0" stop-color="#ff7a59"/><stop offset="1" stop-color="#ffcc66"/>
      </linearGradient>
    </defs>
    <rect width="256" height="256" rx="64" fill="url(#mk1)"/>
    <path d="M84 70v116" stroke="url(#mk2)" stroke-width="20" stroke-linecap="round"/>
    <path d="M108 128 170 74" stroke="url(#mk2)" stroke-width="20" stroke-linecap="round"/>
    <path d="M108 128 174 182" stroke="url(#mk2)" stroke-width="20" stroke-linecap="round"/>
  </symbol>

  <symbol id="i-plus" viewBox="0 0 24 24"><path d="M12 5v14M5 12h14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"/></symbol>
  <symbol id="i-x" viewBox="0 0 24 24"><path d="M6 6l12 12M18 6 6 18" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round"/></symbol>
  <symbol id="i-play" viewBox="0 0 24 24"><rect x="2.5" y="5" width="19" height="12.5" rx="3" fill="none" stroke="currentColor" stroke-width="1.9"/><path d="M8 20.5h8" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></symbol>
  <symbol id="i-gal" viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="15" rx="3" fill="none" stroke="currentColor" stroke-width="1.9"/><path d="M10 9.2l4.6 2.8-4.6 2.8z" fill="currentColor"/></symbol>
  <symbol id="i-list" viewBox="0 0 24 24"><path d="M4 7h16M4 12h16M4 17h10" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/></symbol>
  <symbol id="i-del" viewBox="0 0 24 24"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-dl" viewBox="0 0 24 24"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-copy" viewBox="0 0 24 24"><rect x="9" y="9" width="11" height="11" rx="3" fill="none" stroke="currentColor" stroke-width="1.9"/><path d="M15 5.6H6.6A1.6 1.6 0 0 0 5 7.2V15.6" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></symbol>
  <symbol id="i-moon" viewBox="0 0 24 24"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="4.2" fill="none" stroke="currentColor" stroke-width="1.9"/><path d="M12 3v2m0 14v2M5.6 5.6 7 7M17 17l1.4 1.4M3 12h2m14 0h2M5.6 18.4 7 17M17 7l1.4-1.4" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></symbol>
  <symbol id="i-shield" viewBox="0 0 24 24"><path d="M12 3l7.5 3.5v5.8c0 4.2-3 7.6-7.5 9-4.5-1.4-7.5-4.8-7.5-9V6.5L12 3z" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linejoin="round"/></symbol>
  <symbol id="i-arrow" viewBox="0 0 24 24"><path d="M5 12h13M12 5l7 7-7 7" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></symbol>
  <symbol id="i-down" viewBox="0 0 24 24"><path d="M12 5v14M6 13l6 6 6-6" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round" stroke-linejoin="round"/></symbol>
</svg>

<div class="app">
  <header class="bar" id="bar">
    <div class="bar-in">
      <svg class="mark"><use href="#mark"/></svg>

      <nav class="rail">
        <button class="on" data-view="gen" title="Oluştur"><svg><use href="#i-plus"/></svg></button>
        <button data-view="stage" title="Sahne"><svg><use href="#i-play"/></svg>
          <span class="n" id="nA" hidden></span></button>
        <button data-view="gallery" title="Galeri"><svg><use href="#i-gal"/></svg>
          <span class="n" id="nG" hidden></span></button>
        <button data-view="tasks" title="Görevler"><svg><use href="#i-list"/></svg></button>
      </nav>

      <span class="gap"></span>

      <div class="pill"><span class="led" id="led"></span><b id="credits">—</b></div>
      <div class="pill"><b id="timer">0s</b></div>
      <button class="btn-i" id="themeBtn" aria-label="Tema">
        <svg id="themeIcon"><use href="#i-moon"/></svg>
      </button>
    </div>
  </header>

  <main class="wrap">

    <!-- ================= OLUŞTUR ================= -->
    <section class="view on" id="view-gen">
      <div class="cols">
        <div class="panel">
          <form id="genForm" autocomplete="off">
            <div class="row">
              <div class="ta-wrap">
                <textarea id="prompt" maxlength="2000" placeholder="Prompt">hello</textarea>
                <span class="ta-n" id="cnum">5</span>
              </div>
            </div>

            <div class="row">
              <div class="drops">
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

            <div class="row">
              <div class="seg" id="resSeg">
                <button type="button" class="on" data-res="480P">480P</button>
                <button type="button" data-res="720P">720P</button>
                <button type="button" data-res="1080P">1080P</button>
              </div>
            </div>

            <div class="row">
              <div class="dur">
                <b><span id="durN">6</span><i>s</i></b>
                <input type="range" id="durR" min="2" max="15" value="6" />
              </div>
            </div>

            <div class="row">
              <div class="seg grid" id="ratioSeg">
                <button type="button" class="on" data-ratio="adaptive">Auto</button>
                <button type="button" data-ratio="16:9">16:9</button>
                <button type="button" data-ratio="9:16">9:16</button>
                <button type="button" data-ratio="1:1">1:1</button>
                <button type="button" data-ratio="4:3">4:3</button>
                <button type="button" data-ratio="3:4">3:4</button>
              </div>
            </div>

            <div class="row">
              <div class="sw-row">
                <span class="lb"><svg><use href="#i-shield"/></svg><b>Proxy</b></span>
                <label class="sw">
                  <input type="checkbox" id="proxy" {{ 'checked' if proxy_default else '' }} />
                  <i></i>
                </label>
              </div>
            </div>

            <div class="row">
              <button type="submit" class="cta" id="sendBtn">
                <span id="cost">42</span>
                <svg><use href="#i-arrow"/></svg>
              </button>
            </div>
          </form>
        </div>

        <div class="stack">
          <div class="screen">
            <div class="smsg" id="blank1"><div class="idle"><svg><use href="#i-play"/></svg></div></div>
            <div class="smsg" id="load1" hidden>
              <div class="ring"></div>
              <div class="h" id="h1"></div>
              <div class="p" id="p1"></div>
            </div>
            <video id="v1" hidden controls muted loop playsinline></video>
          </div>

          <div class="track" id="trk1">
            <i data-s="auth"></i><i data-s="upload"></i><i data-s="submit"></i><i data-s="polling"></i><i data-s="download"></i>
          </div>

          <div class="jlist" id="mini"></div>

          <div class="logs" id="log1">—</div>
        </div>
      </div>
    </section>

    <!-- ================= SAHNE ================= -->
    <section class="view" id="view-stage">
      <div class="stack">
        <div class="screen" style="aspect-ratio:16/9">
          <div class="smsg" id="blank2"><div class="idle"><svg><use href="#i-play"/></svg></div></div>
          <div class="smsg" id="load2" hidden>
            <div class="ring"></div>
            <div class="h" id="h2"></div>
            <div class="p" id="p2"></div>
          </div>
          <video id="v2" hidden controls muted loop playsinline></video>
        </div>

        <div class="track" id="trk2">
          <i data-s="auth"></i><i data-s="upload"></i><i data-s="submit"></i><i data-s="polling"></i><i data-s="download"></i>
        </div>

        <div style="display:flex; gap:9px">
          <a class="btn-i good" id="dlMain" hidden download><svg><use href="#i-dl"/></svg></a>
          <button class="btn-i bad" id="delSel"><svg><use href="#i-del"/></svg></button>
          <span class="gap"></span>
          <button class="btn-i" id="jump"><svg><use href="#i-down"/></svg></button>
        </div>

        <div class="panel">
          <div class="row" id="info" style="font-family:var(--mono);font-size:11px;line-height:2;color:var(--tx-2)"></div>
          <div class="row" style="border-top:1px solid var(--ln);padding:12px">
            <div class="logs" id="log2" style="max-height:250px;border:0;padding:0;background:transparent">—</div>
          </div>
        </div>
      </div>
    </section>

    <!-- ================= GALERİ ================= -->
    <section class="view" id="view-gallery">
      <div class="ggrid" id="gal"></div>
    </section>

    <!-- ================= GÖREVLER ================= -->
    <section class="view" id="view-tasks">
      <div style="display:flex; justify-content:flex-end; margin-bottom:10px">
        <button class="btn-i bad" id="clearAll"><svg><use href="#i-del"/></svg></button>
      </div>
      <div class="jlist" id="rows"></div>
    </section>

  </main>

  <nav class="dock" id="dock">
    <button class="on" data-view="gen"><svg><use href="#i-plus"/></svg></button>
    <button data-view="stage"><svg><use href="#i-play"/></svg><span class="n" id="nA2" hidden></span></button>
    <button data-view="gallery"><svg><use href="#i-gal"/></svg><span class="n" id="nG2" hidden></span></button>
    <button data-view="tasks"><svg><use href="#i-list"/></svg></button>
  </nav>
</div>

<div class="toasts" id="toasts"></div>

<script>
const RATES = { "480P": 7, "720P": 13, "1080P": 25 };
const ORDER = ["auth", "upload", "submit", "polling", "download"];
const $ = (id) => document.getElementById(id);
const I = (n) => '<svg><use href="#' + n + '"/></svg>';

const S = {
  res: "480P", ratio: "adaptive", dur: 6,
  startFile: null, endFile: null,
  sel: null, jobs: [], timer: null
};

const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
}[c]));

function toast(msg, bad) {
  const n = document.createElement("div");
  n.className = "toast" + (bad ? " err" : "");
  n.textContent = msg;
  $("toasts").appendChild(n);
  setTimeout(() => n.remove(), 2600);
}

async function copy(t) {
  try { await navigator.clipboard.writeText(t || ""); toast("✓"); }
  catch (e) { toast("✕", true); }
}

/* ---------- tema ---------- */
function paintTheme() {
  const dark = document.documentElement.getAttribute("data-theme") === "dark";
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", dark ? "#0b0b0d" : "#f7f7f8");
  $("themeIcon").innerHTML = '<use href="#' + (dark ? "i-sun" : "i-moon") + '"/>';
}
paintTheme();
$("themeBtn").addEventListener("click", () => {
  const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  try { localStorage.setItem("k3t", next); } catch (e) {}
  paintTheme();
});

/* ---------- görünüm ---------- */
function go(v) {
  document.querySelectorAll(".view").forEach((s) => s.classList.toggle("on", s.id === "view-" + v));
  document.querySelectorAll(".rail button, .dock button").forEach((b) => b.classList.toggle("on", b.dataset.view === v));
  window.scrollTo(0, 0);
}
document.querySelectorAll(".rail button, .dock button").forEach((b) =>
  b.addEventListener("click", () => go(b.dataset.view))
);

window.addEventListener("scroll", () => {
  $("bar").classList.toggle("solid", window.scrollY > 3);
}, { passive: true });

/* ---------- kontroller ---------- */
$("resSeg").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-res]");
  if (!b) return;
  S.res = b.dataset.res;
  $("resSeg").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
  cost();
});

$("ratioSeg").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-ratio]");
  if (!b) return;
  S.ratio = b.dataset.ratio;
  $("ratioSeg").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
});

const rng = $("durR");
function paintRng() {
  const p = ((rng.value - rng.min) / (rng.max - rng.min)) * 100;
  rng.style.setProperty("--p", p + "%");
}
rng.addEventListener("input", () => {
  S.dur = Number(rng.value);
  $("durN").textContent = S.dur;
  paintRng();
  cost();
});
paintRng();

$("prompt").addEventListener("input", (e) => { $("cnum").textContent = e.target.value.length; });
$("cnum").textContent = $("prompt").value.length;

function cost() { $("cost").textContent = S.dur * (RATES[S.res] || 7); }
cost();

function bindDrop(dropId, inputId, key) {
  const drop = $(dropId), input = $(inputId);
  const set = (file) => {
    S[key] = file || null;
    drop.querySelectorAll("img, .x").forEach((n) => n.remove());
    if (file) {
      const img = document.createElement("img");
      img.src = URL.createObjectURL(file); img.alt = "";
      const x = document.createElement("button");
      x.type = "button"; x.className = "x"; x.innerHTML = I("i-x");
      x.addEventListener("click", (ev) => {
        ev.preventDefault(); ev.stopPropagation();
        input.value = ""; set(null);
      });
      drop.append(img, x);
    }
  };
  input.addEventListener("change", () => input.files[0] && set(input.files[0]));
  ["dragover", "dragleave", "drop"].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault();
    drop.classList.toggle("over", ev === "dragover");
    if (ev === "drop" && e.dataTransfer.files[0]) set(e.dataTransfer.files[0]);
  }));
}
bindDrop("dropStart", "inStart", "startFile");
bindDrop("dropEnd", "inEnd", "endFile");

/* ---------- başlat ---------- */
$("genForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("sendBtn");
  btn.disabled = true;
  try {
    const fd = new FormData();
    fd.append("prompt", $("prompt").value.trim() || "hello");
    fd.append("resolution", S.res);
    fd.append("duration", String(S.dur));
    fd.append("ratio", S.ratio);
    fd.append("proxy_mode", $("proxy").checked ? "1" : "0");
    if (S.startFile) fd.append("start_image", S.startFile);
    if (S.endFile) fd.append("end_image", S.endFile);

    const r = await fetch("/api/generate", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "✕");
    S.sel = d.job_id;
    await sync();
    ensurePoll();
    toast("✓");
    go("stage");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

/* ---------- çizim ---------- */
function track(box, step, status) {
  const idx = ORDER.indexOf(step);
  box.querySelectorAll("i").forEach((n) => {
    const i = ORDER.indexOf(n.dataset.s);
    n.classList.remove("ok", "on");
    if (status === "completed") { n.classList.add("ok"); return; }
    if (i >= 0 && idx >= 0 && i < idx) n.classList.add("ok");
    else if (i === idx) n.classList.add("on");
  });
}

function screen(job, k) {
  const v = $("v" + k), b = $("blank" + k), l = $("load" + k);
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
    $("h" + k).textContent = "✕";
    $("p" + k).textContent = job.error || "";
  } else {
    v.hidden = true; b.hidden = true; l.hidden = false;
    $("h" + k).textContent = "";
    $("p" + k).textContent = job.step === "polling" ? (job.poll_elapsed || 0) + "s" : "";
  }
}

function logs(id, job) {
  const box = $(id);
  box.innerHTML = (job.logs || []).map((l) =>
    '<div' + (l.includes("HATA:") ? ' class="e"' : '') + '>' + esc(l) + "</div>"
  ).join("") || "—";
  box.scrollTop = box.scrollHeight;
}

function selected(job) {
  if (!job) {
    $("info").innerHTML = "—";
    $("log2").innerHTML = "—";
    $("dlMain").hidden = true;
    return;
  }
  if (job.credits != null) $("credits").textContent = job.credits;
  $("timer").textContent = (job.elapsed || 0) + "s";
  const live = job.status === "running" || job.status === "queued";
  $("led").className = "led " + (live ? "live" : "ok");

  track($("trk1"), job.step, job.status);
  track($("trk2"), job.step, job.status);
  screen(job, 1);
  screen(job, 2);
  logs("log1", job);
  logs("log2", job);

  const dl = $("dlMain");
  if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
    dl.href = job.local_videos[0]; dl.hidden = false;
  } else dl.hidden = true;

  $("info").innerHTML = [
    ["st", job.status],
    ["res", job.resolution],
    ["dur", job.duration + "s"],
    ["ar", job.ratio],
    ["mode", job.mode_label],
    ["task", job.task_id || "—"],
    ["sec", (job.elapsed || 0)]
  ].map(([k, v]) => '<div><span style="color:var(--tx-3)">' + k + "</span> " + esc(v) + "</div>").join("");
}

const tags = (j) =>
  '<span class="tg ' + j.status + '">' + j.status + "</span>" +
  '<span class="tg">' + esc(j.resolution) + "</span>" +
  '<span class="tg">' + j.duration + "s</span>";

function mini(jobs) {
  const box = $("mini");
  if (!jobs.length) { box.innerHTML = '<div class="void" style="padding:16px">—</div>'; return; }
  box.innerHTML = jobs.slice(0, 6).map((j) => (
    '<div class="jcard ' + (j.id === S.sel ? "on" : "") + '" data-id="' + j.id + '">' +
      '<div class="jmain">' +
        '<div class="jtagrow">' + tags(j) + "</div>" +
        '<div class="jp">' + esc(j.prompt) + "</div>" +
      "</div>" +
      '<button class="sq bad" data-del="' + j.id + '">' + I("i-del") + "</button>" +
    "</div>"
  )).join("");
  box.querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation(); remove(b.dataset.del);
  }));
  box.querySelectorAll(".jcard").forEach((c) => c.addEventListener("click", () => {
    S.sel = c.dataset.id;
    selected(S.jobs.find((x) => x.id === S.sel));
    mini(S.jobs);
  }));
}

function gallery(jobs) {
  const done = jobs.filter((j) => j.status === "completed" && j.local_videos && j.local_videos[0]);
  [["nG"], ["nG2"]].forEach(([id]) => { $(id).hidden = !done.length; $(id).textContent = done.length; });
  const g = $("gal");
  if (!done.length) { g.innerHTML = '<div class="void">—</div>'; return; }
  g.innerHTML = done.map((j) => (
    '<article class="gcard">' +
      '<video class="gvid" src="' + j.local_videos[0] + '" controls muted loop playsinline preload="metadata"></video>' +
      '<div class="gbody">' +
        '<div class="jtagrow"><span class="tg completed">' + esc(j.resolution) + "</span>" +
          '<span class="tg">' + j.duration + "s</span>" +
          '<span class="tg">' + esc(j.ratio) + "</span></div>" +
        '<div class="gp">' + esc(j.prompt) + "</div>" +
        '<div class="gacts">' +
          '<button class="sq good" data-copy="' + j.id + '">' + I("i-copy") + "</button>" +
          '<a class="gdl" href="' + j.local_videos[0] + '" download>' + I("i-dl") + "</a>" +
          '<button class="sq bad" data-gdel="' + j.id + '">' + I("i-del") + "</button>" +
        "</div>" +
      "</div>" +
    "</article>"
  )).join("");
  g.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", () => {
    const j = S.jobs.find((x) => x.id === b.dataset.copy);
    if (j) copy(j.prompt);
  }));
  g.querySelectorAll("[data-gdel]").forEach((b) => b.addEventListener("click", () => remove(b.dataset.gdel)));
}

function rows(jobs) {
  const box = $("rows");
  if (!jobs.length) { box.innerHTML = '<div class="void">—</div>'; return; }
  box.innerHTML = jobs.map((j) => (
    '<div class="jcard" data-row="' + j.id + '">' +
      '<div class="jmain">' +
        '<div class="jtagrow">' + tags(j) + "</div>" +
        '<div class="jp">' + esc(j.prompt) + "</div>" +
        '<div class="jm">' + esc(j.ratio) + " · " + esc(j.mode_label) + " · " + (j.elapsed || 0) + "s</div>" +
      "</div>" +
      (j.status === "completed" && j.local_videos && j.local_videos[0]
        ? '<a class="sq good" href="' + j.local_videos[0] + '" download>' + I("i-dl") + "</a>" : "") +
      '<button class="sq" data-open="' + j.id + '">' + I("i-play") + "</button>" +
      '<button class="sq bad" data-rm="' + j.id + '">' + I("i-del") + "</button>" +
    "</div>"
  )).join("");
  box.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", () => {
    S.sel = b.dataset.open;
    selected(S.jobs.find((x) => x.id === S.sel));
    mini(S.jobs);
    go("stage");
  }));
  box.querySelectorAll("[data-rm]").forEach((b) => b.addEventListener("click", () => remove(b.dataset.rm)));
}

/* ---------- sil ---------- */
async function remove(id) {
  const j = S.jobs.find((x) => x.id === id);
  if (j && (j.status === "running" || j.status === "queued")) { toast("✕", true); return; }
  try {
    const r = await fetch("/api/jobs/" + id, { method: "DELETE" });
    const d = await r.json();
    if (!r.ok) throw new Error(d.error || "✕");
    if (S.sel === id) S.sel = null;
    toast("✓");
    await sync();
  } catch (err) { toast(err.message, true); }
}

$("delSel").addEventListener("click", () => {
  if (!S.sel) { toast("✕", true); return; }
  remove(S.sel);
});

$("clearAll").addEventListener("click", async () => {
  try {
    const r = await fetch("/api/jobs", { method: "DELETE" });
    const d = await r.json();
    toast("✓ " + (d.deleted ? d.deleted.length : 0));
    S.sel = null;
    await sync();
  } catch (e) { toast("✕", true); }
});

$("jump").addEventListener("click", () => {
  const b = $("log2"); b.scrollTop = b.scrollHeight;
});

/* ---------- polling ---------- */
async function sync() {
  try {
    const r = await fetch("/api/jobs");
    const d = await r.json();
    const jobs = d.jobs || [];
    S.jobs = jobs;

    const active = jobs.filter((j) => j.status === "running" || j.status === "queued");
    [["nA"], ["nA2"]].forEach(([id]) => {
      $(id).hidden = !active.length;
      $(id).textContent = active.length;
    });

    if (!S.sel && jobs.length) S.sel = (active[0] || jobs[0]).id;
    const cur = jobs.find((j) => j.id === S.sel) || null;
    selected(cur);
    if (!cur) screen(null, 2);

    mini(jobs);
    gallery(jobs);
    rows(jobs);

    if (!active.length && S.timer) { clearInterval(S.timer); S.timer = null; }
  } catch (e) {}
}

function ensurePoll() {
  if (!S.timer) S.timer = setInterval(sync, 1500);
}

window.addEventListener("DOMContentLoaded", async () => {
  await sync();
  if (S.jobs.some((j) => j.status === "running" || j.status === "queued")) ensurePoll();
});
</script>
</body>
</html>
"""


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
