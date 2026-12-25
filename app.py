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
# ARAYÜZ — sıfırdan yeni tasarım (editoryal, açık tema + koyu tema)
# ---------------------------------------------------------------------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="light">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<meta name="theme-color" content="#f7f4ef" />
<title>Kling 3 Stüdyo</title>

<link rel="icon" type="image/svg+xml" href="/icon.svg" />
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png" />
<link rel="shortcut icon" href="/favicon.ico" />
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png" />
<link rel="manifest" href="/manifest.webmanifest" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-title" content="K3" />
<meta name="apple-mobile-web-app-status-bar-style" content="default" />

<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,500;9..144,700&family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet" />

<style>
  :root {
    --paper: #f7f4ef;
    --paper-2: #fffdfa;
    --ink: #1c1917;
    --ink-2: #57534e;
    --ink-3: #a8a29e;
    --line: #e7e1d9;
    --line-2: #d6cec3;
    --accent: #e2703a;
    --accent-2: #f0a35e;
    --ok: #2f9e6b;
    --err: #c2410c;
    --shadow-sm: 0 1px 2px rgba(28, 25, 23, 0.05);
    --shadow-md: 0 8px 30px rgba(28, 25, 23, 0.08);
    --shadow-lg: 0 24px 60px rgba(28, 25, 23, 0.14);
    --r: 14px;
    --r-sm: 10px;
    --sans: 'Inter', system-ui, -apple-system, 'Segoe UI', sans-serif;
    --serif: 'Fraunces', Georgia, serif;
    --mono: 'JetBrains Mono', ui-monospace, monospace;
    --safe-b: env(safe-area-inset-bottom, 0px);
  }
  html[data-theme="dark"] {
    --paper: #0c0a09;
    --paper-2: #171412;
    --ink: #f5f5f4;
    --ink-2: #b8b2aa;
    --ink-3: #6d655e;
    --line: #26221f;
    --line-2: #3a342e;
    --accent: #f0834a;
    --accent-2: #f0a35e;
    --ok: #4ade80;
    --err: #fb7185;
    --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.4);
    --shadow-md: 0 8px 30px rgba(0, 0, 0, 0.5);
    --shadow-lg: 0 24px 60px rgba(0, 0, 0, 0.6);
  }

  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; padding: 0; overflow-x: hidden; max-width: 100%; }
  body {
    min-height: 100dvh;
    background: var(--paper);
    color: var(--ink);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.55;
    -webkit-font-smoothing: antialiased;
    transition: background .25s ease, color .25s ease;
  }
  ::selection { background: var(--accent-2); color: #1c1917; }
  button, input, textarea, select { font: inherit; color: inherit; }
  a { color: inherit; text-decoration: none; }

  /* ---------- Shell ---------- */
  .shell { min-height: 100dvh; display: flex; flex-direction: column; }

  .bar {
    position: sticky;
    top: 0;
    z-index: 40;
    background: color-mix(in srgb, var(--paper) 88%, transparent);
    border-bottom: 1px solid var(--line);
    backdrop-filter: saturate(180%) blur(14px);
  }
  .bar-in {
    max-width: 1320px;
    margin: 0 auto;
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 12px 22px;
  }
  .brand { display: flex; align-items: center; gap: 10px; flex: 0 0 auto; }
  .brand svg { width: 34px; height: 34px; display: block; border-radius: 9px; }
  .brand-t { display: flex; flex-direction: column; line-height: 1.1; }
  .brand-t b { font-family: var(--serif); font-size: 17px; font-weight: 700; letter-spacing: -0.01em; }
  .brand-t small { font-family: var(--mono); font-size: 9.5px; color: var(--ink-3); letter-spacing: .08em; text-transform: uppercase; }

  .tabs {
    display: flex;
    align-items: center;
    gap: 2px;
    padding: 4px;
    margin-left: 10px;
    border-radius: 12px;
    background: var(--paper-2);
    border: 1px solid var(--line);
  }
  .tab {
    position: relative;
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 8px 15px;
    border: 0;
    border-radius: 9px;
    background: transparent;
    color: var(--ink-2);
    font-size: 13px;
    font-weight: 500;
    cursor: pointer;
    white-space: nowrap;
    transition: background .18s ease, color .18s ease;
  }
  .tab svg { width: 16px; height: 16px; }
  .tab:hover { color: var(--ink); }
  .tab.on { background: var(--ink); color: var(--paper); }
  .tab .n {
    min-width: 17px; height: 17px; padding: 0 5px;
    border-radius: 99px;
    background: var(--accent);
    color: #fff;
    font: 600 10px/17px var(--mono);
    text-align: center;
  }
  .tab.on .n { background: var(--accent); color: #fff; }

  .bar-tools { margin-left: auto; display: flex; align-items: center; gap: 8px; }
  .stat {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 7px 11px;
    border-radius: 10px;
    border: 1px solid var(--line);
    background: var(--paper-2);
    font-size: 12px;
    color: var(--ink-2);
    max-width: 230px;
  }
  .stat b { color: var(--ink); font-weight: 600; font-family: var(--mono); font-size: 12px; }
  .stat .txt { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .lamp { width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto; background: var(--ink-3); }
  .lamp.ok { background: var(--ok); }
  .lamp.live { background: var(--accent); animation: blink 1.3s ease-in-out infinite; }
  @keyframes blink { 50% { opacity: .3; } }

  .icon-btn {
    width: 38px; height: 38px;
    display: grid; place-items: center;
    border-radius: 10px;
    border: 1px solid var(--line);
    background: var(--paper-2);
    color: var(--ink-2);
    cursor: pointer;
    transition: all .16s ease;
  }
  .icon-btn svg { width: 17px; height: 17px; }
  .icon-btn:hover { color: var(--ink); border-color: var(--line-2); transform: translateY(-1px); }
  .icon-btn.danger:hover { color: var(--err); border-color: var(--err); }
  .icon-btn.ghost { background: transparent; }

  .page { flex: 1; width: 100%; max-width: 1320px; margin: 0 auto; padding: 22px; padding-bottom: calc(34px + var(--safe-b)); }
  .view { display: none; }
  .view.on { display: block; animation: rise .26s cubic-bezier(.2,.7,.3,1); }
  @keyframes rise { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: none; } }

  /* ---------- Typography blocks ---------- */
  .kick { font-family: var(--mono); font-size: 10.5px; letter-spacing: .12em; text-transform: uppercase; color: var(--accent); font-weight: 500; }
  .h-lead { font-family: var(--serif); font-size: clamp(22px, 3.4vw, 32px); font-weight: 700; letter-spacing: -0.02em; line-height: 1.15; margin: 6px 0 4px; }
  .sub { color: var(--ink-2); font-size: 13.5px; margin: 0; max-width: 62ch; }

  .head-row { display: flex; align-items: flex-end; justify-content: space-between; gap: 16px; margin-bottom: 20px; flex-wrap: wrap; }

  /* ---------- Composer layout ---------- */
  .composer { display: grid; grid-template-columns: minmax(0, 1fr) minmax(340px, 380px); gap: 20px; align-items: start; }

  .panel {
    background: var(--paper-2);
    border: 1px solid var(--line);
    border-radius: 18px;
    box-shadow: var(--shadow-sm);
  }
  .panel-pad { padding: 18px; }

  .field { padding: 16px 18px; border-bottom: 1px solid var(--line); }
  .field:last-child { border-bottom: 0; }
  .field-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 11px; }
  .field-label { font-size: 11px; font-weight: 700; letter-spacing: .1em; text-transform: uppercase; color: var(--ink-3); }
  .field-note { font-family: var(--mono); font-size: 11px; color: var(--accent); }

  /* prompt */
  .prompt-box { position: relative; }
  textarea {
    width: 100%;
    min-height: 118px;
    resize: vertical;
    padding: 14px 15px;
    border-radius: var(--r);
    border: 1px solid var(--line);
    background: var(--paper);
    color: var(--ink);
    font-size: 14px;
    line-height: 1.6;
    outline: none;
    transition: border-color .18s, box-shadow .18s;
  }
  textarea::placeholder { color: var(--ink-3); }
  textarea:focus { border-color: var(--accent); box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 18%, transparent); }
  .counter { position: absolute; right: 12px; bottom: 10px; font-family: var(--mono); font-size: 10.5px; color: var(--ink-3); }

  /* grids of options */
  .opt-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(88px, 1fr)); gap: 8px; }
  .opt {
    padding: 11px 6px;
    border-radius: var(--r-sm);
    border: 1px solid var(--line);
    background: var(--paper);
    color: var(--ink-2);
    font-family: var(--mono);
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    text-align: center;
    transition: all .16s ease;
  }
  .opt:hover { border-color: var(--line-2); color: var(--ink); }
  .opt.on {
    background: var(--ink);
    border-color: var(--ink);
    color: var(--paper);
  }
  html[data-theme="dark"] .opt.on { background: var(--accent); border-color: var(--accent); color: #fff; }

  /* duration */
  .dur-row { display: flex; align-items: center; gap: 14px; }
  .dur-num {
    font-family: var(--serif);
    font-size: 30px;
    font-weight: 700;
    color: var(--ink);
    min-width: 74px;
    line-height: 1;
  }
  .dur-num small { font-family: var(--mono); font-size: 11px; color: var(--ink-3); font-weight: 400; margin-left: 3px; }
  input[type=range] {
    -webkit-appearance: none; appearance: none;
    flex: 1; height: 3px; border-radius: 99px;
    background: var(--line-2);
    outline: none;
  }
  input[type=range]::-webkit-slider-thumb {
    -webkit-appearance: none;
    width: 20px; height: 20px; border-radius: 50%;
    background: var(--accent);
    border: 3px solid var(--paper-2);
    box-shadow: 0 2px 8px rgba(226, 112, 58, .45);
    cursor: pointer;
  }
  input[type=range]::-moz-range-thumb {
    width: 20px; height: 20px; border-radius: 50%;
    background: var(--accent); border: 3px solid var(--paper-2); cursor: pointer;
  }

  /* frames */
  .frames { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .drop {
    position: relative;
    min-height: 108px;
    border-radius: var(--r);
    border: 1px dashed var(--line-2);
    background: var(--paper);
    display: grid; place-items: center;
    text-align: center;
    padding: 12px;
    cursor: pointer;
    overflow: hidden;
    transition: border-color .18s, background .18s;
  }
  .drop:hover, .drop.over { border-color: var(--accent); background: color-mix(in srgb, var(--accent) 6%, var(--paper)); }
  .drop input { display: none; }
  .drop .pl { width: 26px; height: 26px; margin: 0 auto 6px; color: var(--accent); display: grid; place-items: center; }
  .drop .pl svg { width: 20px; height: 20px; }
  .drop .t { font-size: 12.5px; font-weight: 600; }
  .drop .s { font-size: 10.5px; color: var(--ink-3); font-family: var(--mono); }
  .drop img.pv { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .pv-bar {
    position: absolute; left: 6px; right: 6px; bottom: 6px;
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    padding: 4px 8px; border-radius: 8px;
    background: rgba(12, 10, 9, .8); color: #f5f5f4;
    font-family: var(--mono); font-size: 10px;
    z-index: 2;
  }
  .pv-bar button { border: 0; background: none; color: #fb7185; cursor: pointer; font-size: 13px; line-height: 1; }

  /* switch */
  .switch { display: flex; align-items: center; justify-content: space-between; gap: 14px; }
  .switch .txt b { display: block; font-size: 13px; font-weight: 600; }
  .switch .txt small { font-family: var(--mono); font-size: 10.5px; color: var(--ink-3); }
  .sw { position: relative; width: 46px; height: 26px; flex: 0 0 auto; }
  .sw input { opacity: 0; width: 0; height: 0; }
  .sw i { position: absolute; inset: 0; border-radius: 99px; background: var(--line-2); cursor: pointer; transition: background .2s; }
  .sw i::after {
    content: ""; position: absolute; top: 3px; left: 3px;
    width: 20px; height: 20px; border-radius: 50%;
    background: var(--paper-2);
    box-shadow: var(--shadow-sm);
    transition: transform .2s;
  }
  .sw input:checked + i { background: var(--accent); }
  .sw input:checked + i::after { transform: translateX(20px); }

  /* CTA */
  .send {
    width: 100%;
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 16px 18px;
    border: 0;
    border-radius: 16px;
    background: var(--ink);
    color: var(--paper);
    font-size: 14.5px;
    font-weight: 700;
    cursor: pointer;
    box-shadow: var(--shadow-md);
    transition: transform .16s ease, box-shadow .2s ease, opacity .2s ease;
  }
  .send:hover:not(:disabled) { transform: translateY(-2px); box-shadow: var(--shadow-lg); }
  .send:disabled { opacity: .55; cursor: not-allowed; }
  .send .r { display: inline-flex; align-items: center; gap: 8px; font-family: var(--mono); font-size: 11px; font-weight: 500; color: var(--accent-2); }
  .send svg { width: 17px; height: 17px; }
  html[data-theme="dark"] .send { background: var(--accent); color: #1c1917; }
  html[data-theme="dark"] .send .r { color: #1c1917; }

  /* ---------- Stage ---------- */
  .stage { position: sticky; top: 78px; display: flex; flex-direction: column; gap: 14px; }
  .screen {
    position: relative;
    border-radius: 18px;
    overflow: hidden;
    background: #0b0a09;
    aspect-ratio: 16 / 10;
    display: grid; place-items: center;
    border: 1px solid var(--line);
  }
  .screen video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; background: #000; }
  .blank { text-align: center; padding: 26px; max-width: 380px; }
  .blank .pill {
    display: inline-block; padding: 5px 11px; margin-bottom: 12px;
    border-radius: 99px; border: 1px solid rgba(255,255,255,.18);
    font-family: var(--mono); font-size: 10px; letter-spacing: .08em; color: var(--accent-2);
  }
  .blank h3 { margin: 0 0 6px; font-family: var(--serif); font-size: 21px; font-weight: 700; color: #f5f5f4; letter-spacing: -0.01em; }
  .blank p { margin: 0; font-size: 12.5px; color: rgba(245,245,244,.6); }
  .spinner { width: 40px; height: 40px; margin: 0 auto 16px; border-radius: 50%; border: 3px solid rgba(255,255,255,.12); border-top-color: var(--accent-2); animation: spin .85s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }

  .steps { display: flex; gap: 6px; padding: 4px; border-radius: 14px; background: var(--paper-2); border: 1px solid var(--line); }
  .step { flex: 1; min-width: 0; padding: 9px 6px; border-radius: 10px; text-align: center; font-size: 10.5px; color: var(--ink-3); transition: all .2s ease; }
  .step b { display: block; font-family: var(--mono); font-size: 9px; opacity: .7; margin-bottom: 2px; }
  .step.on { background: color-mix(in srgb, var(--accent) 14%, transparent); color: var(--accent); font-weight: 600; }
  .step.ok { color: var(--ok); }

  .duo { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
  .mini { background: var(--paper-2); border: 1px solid var(--line); border-radius: 16px; overflow: hidden; display: flex; flex-direction: column; }
  .mini-head { display: flex; align-items: center; justify-content: space-between; padding: 11px 14px; border-bottom: 1px solid var(--line); }
  .mini-body { max-height: 170px; overflow-y: auto; padding: 10px 12px; display: flex; flex-direction: column; gap: 8px; }
  .log { font-family: var(--mono); font-size: 10.5px; line-height: 1.6; color: var(--ink-2); overflow-wrap: anywhere; }
  .log .e { color: var(--err); }

  .task {
    padding: 10px 11px;
    border-radius: 11px;
    border: 1px solid var(--line);
    background: var(--paper);
    display: flex; flex-direction: column; gap: 7px;
    cursor: pointer;
    transition: border-color .16s, background .16s;
  }
  .task:hover { border-color: var(--line-2); }
  .task.on { border-color: var(--accent); background: color-mix(in srgb, var(--accent) 7%, var(--paper)); }
  .task-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .chips { display: flex; gap: 5px; flex-wrap: wrap; }
  .c { font-family: var(--mono); font-size: 10px; padding: 2px 7px; border-radius: 6px; background: color-mix(in srgb, var(--ink) 7%, transparent); color: var(--ink-2); }
  .c.running { color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, transparent); }
  .c.queued { color: var(--ink-2); }
  .c.completed { color: var(--ok); background: color-mix(in srgb, var(--ok) 14%, transparent); }
  .c.failed { color: var(--err); background: color-mix(in srgb, var(--err) 14%, transparent); }
  .task-p { font-size: 12px; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

  .x {
    border: 1px solid var(--line);
    background: var(--paper-2);
    border-radius: 8px;
    padding: 5px 7px;
    color: var(--ink-3);
    cursor: pointer;
    display: inline-grid; place-items: center;
    transition: all .16s ease;
  }
  .x svg { width: 14px; height: 14px; }
  .x:hover { color: var(--err); border-color: var(--err); }

  /* ---------- Lists ---------- */
  .grid-g { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 16px; }
  .gcard { background: var(--paper-2); border: 1px solid var(--line); border-radius: 18px; overflow: hidden; display: flex; flex-direction: column; transition: transform .18s ease, box-shadow .18s ease; }
  .gcard:hover { transform: translateY(-3px); box-shadow: var(--shadow-md); }
  .gmedia { aspect-ratio: 16 / 9; background: #000; }
  .gmedia video { width: 100%; height: 100%; object-fit: contain; display: block; }
  .gbody { padding: 14px; display: flex; flex-direction: column; gap: 10px; }
  .gp { font-size: 13px; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
  .gactions { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }

  .dl-btn {
    display: inline-flex; align-items: center; gap: 7px;
    padding: 8px 13px; border-radius: 10px;
    border: 0; cursor: pointer;
    background: var(--accent); color: #fff;
    font-size: 12px; font-weight: 600;
  }
  .dl-btn svg { width: 14px; height: 14px; }

  .rows { display: flex; flex-direction: column; gap: 10px; }
  .row {
    display: flex; align-items: center; gap: 14px;
    padding: 14px 16px;
    border: 1px solid var(--line);
    border-radius: 14px;
    background: var(--paper-2);
    flex-wrap: wrap;
    transition: border-color .16s ease;
  }
  .row:hover { border-color: var(--line-2); }
  .row-main { flex: 1; min-width: 220px; }
  .row-main .p { font-size: 13.5px; font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .row-main .m { font-family: var(--mono); font-size: 10.5px; color: var(--ink-3); margin-top: 4px; }
  .row-acts { display: flex; gap: 6px; align-items: center; }

  .empty-note { text-align: center; padding: 40px 20px; color: var(--ink-3); font-size: 13px; }

  .btn-ghost {
    display: inline-flex; align-items: center; gap: 8px;
    padding: 9px 14px;
    border-radius: 11px;
    border: 1px solid var(--line);
    background: var(--paper-2);
    color: var(--ink-2);
    font-size: 12.5px; font-weight: 500;
    cursor: pointer;
    transition: all .16s ease;
  }
  .btn-ghost svg { width: 15px; height: 15px; }
  .btn-ghost:hover { color: var(--ink); border-color: var(--line-2); }
  .btn-ghost.danger:hover { color: var(--err); border-color: var(--err); }

  /* ---------- Toasts ---------- */
  .toasts { position: fixed; left: 50%; transform: translateX(-50%); bottom: calc(24px + var(--safe-b)); display: flex; flex-direction: column; gap: 8px; z-index: 90; width: min(400px, calc(100vw - 32px)); pointer-events: none; }
  .toast { padding: 12px 15px; border-radius: 12px; background: var(--ink); color: var(--paper); font-size: 12.5px; box-shadow: var(--shadow-lg); animation: toastIn .22s ease; }
  .toast.err { background: var(--err); color: #fff; }
  @keyframes toastIn { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: none; } }

  /* ---------- Responsive ---------- */
  @media (max-width: 1080px) {
    .composer { grid-template-columns: minmax(0, 1fr); }
    .stage { position: static; }
  }
  @media (max-width: 860px) {
    .bar-in { padding: 10px 14px; gap: 10px; }
    .brand-t small { display: none; }
    .tabs { display: none; }
    .stat.opt { display: none; }
    .page { padding: 14px; padding-bottom: calc(104px + var(--safe-b)); }

    .dock {
      position: fixed;
      left: 10px; right: 10px;
      bottom: calc(10px + var(--safe-b));
      z-index: 50;
      display: flex;
      justify-content: space-around;
      gap: 4px;
      padding: 6px;
      border-radius: 18px;
      background: color-mix(in srgb, var(--paper-2) 94%, transparent);
      border: 1px solid var(--line);
      box-shadow: var(--shadow-lg);
      backdrop-filter: blur(16px);
    }
    .dock-btn {
      position: relative;
      flex: 1;
      display: flex; flex-direction: column; align-items: center; gap: 3px;
      padding: 8px 4px;
      border: 0; border-radius: 13px;
      background: transparent;
      color: var(--ink-3);
      font-size: 10px; font-weight: 500;
      cursor: pointer;
      transition: all .18s ease;
    }
    .dock-btn svg { width: 20px; height: 20px; }
    .dock-btn.on { color: var(--accent); background: color-mix(in srgb, var(--accent) 12%, transparent); }
    .dock-btn .n { position: absolute; top: 4px; right: calc(50% - 20px); min-width: 16px; height: 16px; padding: 0 4px; border-radius: 99px; background: var(--accent); color: #fff; font: 600 9px/16px var(--mono); text-align: center; }

    .duo { grid-template-columns: minmax(0, 1fr); }
    .steps { overflow-x: auto; }
    .step { min-width: 74px; }
    .send { position: sticky; bottom: calc(84px + var(--safe-b)); z-index: 5; }
    .gcard:hover { transform: none; }
  }
  @media (min-width: 861px) { .dock { display: none; } }
  @media (max-width: 560px) {
    .h-lead { font-size: 24px; }
    .frames { grid-template-columns: 1fr 1fr; }
    .drop { min-height: 100px; }
    .row-acts { width: 100%; justify-content: flex-end; }
    .stat { max-width: 150px; }
  }
  @media (prefers-reduced-motion: reduce) {
    * { animation-duration: .001ms !important; transition-duration: .001ms !important; }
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
        <stop offset="0" stop-color="#f0a35e"/><stop offset="1" stop-color="#e2703a"/>
      </linearGradient>
    </defs>
    <rect width="256" height="256" rx="58" fill="url(#lgb)"/>
    <rect x="92" y="86" width="16" height="84" rx="8" fill="url(#lga)"/>
    <path d="M116 128 L164 86 M116 128 L166 170" stroke="url(#lga)" stroke-width="16" stroke-linecap="round" fill="none"/>
    <circle cx="182" cy="84" r="9" fill="#f5f5f4"/>
  </symbol>
</svg>

<div class="shell">
  <header class="bar">
    <div class="bar-in">
      <div class="brand">
        <svg><use href="#logo"/></svg>
        <div class="brand-t">
          <b>Kling 3 Stüdyo</b>
          <small>Wan 3.0 · Render</small>
        </div>
      </div>

      <nav class="tabs" id="tabs">
        <button class="tab on" data-view="gen">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v16M4 12h16"/></svg>
          Oluştur
        </button>
        <button class="tab" data-view="stage">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="12.5" rx="2.5"/><path d="M8 20.5h8"/></svg>
          Sahne <span class="n" id="nActive" hidden>0</span>
        </button>
        <button class="tab" data-view="gallery">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="14" rx="2.5"/><path d="M8 21h8"/><path d="M10 9.5l4 2.5-4 2.5z"/></svg>
          Galeri <span class="n" id="nGallery" hidden>0</span>
        </button>
        <button class="tab" data-view="tasks">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M4 12h16M4 17h10"/></svg>
          Görevler
        </button>
      </nav>

      <div class="bar-tools">
        <div class="stat opt"><span class="lamp" id="lamp"></span><span class="txt" id="emailTxt">Oturum bekleniyor</span></div>
        <div class="stat">Kredi <b id="creditTxt">—</b></div>
        <div class="stat">Süre <b id="timerTxt">0s</b></div>
        <button class="icon-btn" id="themeBtn" title="Temayı değiştir" aria-label="Temayı değiştir">
          <svg id="themeIcon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>
        </button>
      </div>
    </div>
  </header>

  <main class="page">
    <!-- ============ OLUŞTUR ============ -->
    <section class="view on" id="view-gen">
      <div class="head-row">
        <div>
          <span class="kick">Yeni Render</span>
          <h2 class="h-lead">Bir sahne kur, kareyi doğuştan yakala.</h2>
          <p class="sub">Prompt yaz, referans kareleri yükle, çözünürlük ve süreyi seç. Render kuyruğu arka planda çalışır, sen sadece sonucu izle.</p>
        </div>
      </div>

      <div class="composer">
        <!-- Sol: form -->
        <div class="panel" style="overflow:hidden">
          <form id="genForm" autocomplete="off">
            <div class="field">
              <div class="field-head">
                <span class="field-label">Sahne Promptu</span>
                <span class="field-note" id="charCount">5 karakter</span>
              </div>
              <div class="prompt-box">
                <textarea id="promptInput" maxlength="2000" placeholder="Kamerayı, ışığı ve hareketi tarif et: sisli bir ormanda yavaşça ilerleyen sinematik bir drone çekimi...">hello</textarea>
              </div>
            </div>

            <div class="field">
              <div class="field-head">
                <span class="field-label">Referans Kareler</span>
                <span class="field-note" id="modeTag">Text to Video</span>
              </div>
              <div class="frames">
                <label class="drop" id="dropStart">
                  <input type="file" id="inStart" accept="image/*" />
                  <div>
                    <div class="pl">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
                    </div>
                    <div class="t">Start Frame</div>
                    <div class="s">opsiyonel</div>
                  </div>
                </label>
                <label class="drop" id="dropEnd">
                  <input type="file" id="inEnd" accept="image/*" />
                  <div>
                    <div class="pl">
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
                    </div>
                    <div class="t">End Frame</div>
                    <div class="s">opsiyonel</div>
                  </div>
                </label>
              </div>
            </div>

            <div class="field">
              <div class="field-head">
                <span class="field-label">Çözünürlük</span>
                <span class="field-note" id="costTag">42 kredi</span>
              </div>
              <div class="opt-grid" id="resGrid">
                <button type="button" class="opt on" data-res="480P">480P</button>
                <button type="button" class="opt" data-res="720P">720P</button>
                <button type="button" class="opt" data-res="1080P">1080P</button>
              </div>
            </div>

            <div class="field">
              <div class="field-head"><span class="field-label">Süre</span></div>
              <div class="dur-row">
                <div class="dur-num"><span id="durNum">6</span><small>sn</small></div>
                <input type="range" id="durRange" min="2" max="15" value="6" />
              </div>
            </div>

            <div class="field">
              <div class="field-head"><span class="field-label">En / Boy</span></div>
              <div class="opt-grid" id="ratioGrid">
                <button type="button" class="opt on" data-ratio="adaptive">adaptive</button>
                <button type="button" class="opt" data-ratio="16:9">16:9</button>
                <button type="button" class="opt" data-ratio="9:16">9:16</button>
                <button type="button" class="opt" data-ratio="1:1">1:1</button>
                <button type="button" class="opt" data-ratio="4:3">4:3</button>
                <button type="button" class="opt" data-ratio="3:4">3:4</button>
              </div>
            </div>

            <div class="field">
              <div class="switch">
                <div class="txt">
                  <b>Webshare Proxy</b>
                  <small>socks5h://p.webshare.io:80 · -rotate</small>
                </div>
                <label class="sw">
                  <input type="checkbox" id="proxyToggle" {{ 'checked' if proxy_default else '' }} />
                  <i></i>
                </label>
              </div>
            </div>

            <div class="field">
              <button type="submit" class="send" id="sendBtn">
                <span>Render Başlat</span>
                <span class="r">
                  <span id="sendCost">42 kredi</span>
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M5 12h14M13 6l6 6-6 6"/></svg>
                </span>
              </button>
            </div>
          </form>
        </div>

        <!-- Sağ: sahne -->
        <aside class="stage">
          <div class="screen">
            <div class="blank" id="blank1">
              <span class="pill">WAN 3.0 · STANDARD</span>
              <h3>Canlı Sahne</h3>
              <p>Render başlattığında burada adım adım ilerleyişi ve son videoyu görürsün.</p>
            </div>
            <div class="blank" id="loading1" hidden>
              <div class="spinner"></div>
              <h3 id="t1">Hazırlanıyor</h3>
              <p id="s1">İşlem adımları canlı takip ediliyor.</p>
            </div>
            <video id="vid1" hidden controls autoplay muted loop playsinline></video>
          </div>

          <div class="steps" id="stepsBox">
            <div class="step" data-step="auth"><b>01</b>Mail &amp; OTP</div>
            <div class="step" data-step="upload"><b>02</b>Görsel</div>
            <div class="step" data-step="submit"><b>03</b>İstek</div>
            <div class="step" data-step="polling"><b>04</b>Render</div>
            <div class="step" data-step="download"><b>05</b>İndirme</div>
          </div>

          <div class="duo">
            <div class="mini">
              <div class="mini-head"><span class="field-label">Son Görevler</span></div>
              <div class="mini-body" id="miniList"></div>
            </div>
            <div class="mini">
              <div class="mini-head"><span class="field-label">Canlı Günlük</span></div>
              <div class="mini-body" id="logBox"><div class="log">[hazır] Stüdyo başlatıldı.</div></div>
            </div>
          </div>
        </aside>
      </div>
    </section>

    <!-- ============ SAHNE ============ -->
    <section class="view" id="view-stage">
      <div class="head-row">
        <div>
          <span class="kick">Sahne</span>
          <h2 class="h-lead">Seçili görevin çıktısı</h2>
          <p class="sub">Devam eden render'ları izle, tamamlananları indir; işin bittiğinde görevi kaldır.</p>
        </div>
        <div class="row-acts">
          <select class="btn-ghost" id="jobPicker" style="padding:9px 12px"></select>
          <button class="btn-ghost danger" id="delSelected">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>
            Görevi Kaldır
          </button>
        </div>
      </div>

      <div class="panel" style="overflow:hidden">
        <div class="screen" style="aspect-ratio:16/9; border:0; border-radius:0">
          <div class="blank" id="blank2">
            <span class="pill">BEKLEMEDE</span>
            <h3>Seçili görev yok</h3>
            <p>Oluştur sekmesinden yeni bir render başlatabilirsin.</p>
          </div>
          <div class="blank" id="loading2" hidden>
            <div class="spinner"></div>
            <h3 id="t2">Hazırlanıyor</h3>
            <p id="s2">İşlem adımları canlı takip ediliyor.</p>
          </div>
          <video id="vid2" hidden controls autoplay muted loop playsinline></video>
        </div>
      </div>

      <div class="duo" style="margin-top:14px">
        <div class="mini">
          <div class="mini-head"><span class="field-label">Canlı Günlük</span></div>
          <div class="mini-body" id="logBox2" style="max-height:240px"><div class="log">[hazır] Bekleniyor...</div></div>
        </div>
        <div class="mini">
          <div class="mini-head">
            <span class="field-label">Görev Bilgisi</span>
            <a class="dl-btn" id="dlMain" hidden download>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14"/></svg>
              MP4 İndir
            </a>
          </div>
          <div class="mini-body" id="infoBox" style="max-height:240px"></div>
        </div>
      </div>
    </section>

    <!-- ============ GALERİ ============ -->
    <section class="view" id="view-gallery">
      <div class="head-row">
        <div>
          <span class="kick">Galeri</span>
          <h2 class="h-lead">Tamamlanan videolar</h2>
          <p class="sub">Render'ı biten tüm çıktılar burada, indirmeye hazır.</p>
        </div>
      </div>
      <div class="grid-g" id="galGrid"></div>
    </section>

    <!-- ============ GÖREVLER ============ -->
    <section class="view" id="view-tasks">
      <div class="head-row">
        <div>
          <span class="kick">Görevler</span>
          <h2 class="h-lead">Kuyruk yönetimi</h2>
          <p class="sub">Tüm görevleri gör, tek tek ya da toplu olarak kaldır.</p>
        </div>
        <button class="btn-ghost danger" id="clearAll">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>
          Tümünü temizle
        </button>
      </div>
      <div class="rows" id="taskRows"></div>
    </section>
  </main>

  <!-- Mobil alt nav -->
  <nav class="dock" id="dock">
    <button class="dock-btn on" data-view="gen">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M12 4v16M4 12h16"/></svg>
      Oluştur
    </button>
    <button class="dock-btn" data-view="stage">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="12.5" rx="2.5"/><path d="M8 20.5h8"/></svg>
      Sahne
      <span class="n" id="nActive2" hidden>0</span>
    </button>
    <button class="dock-btn" data-view="gallery">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="14" rx="2.5"/><path d="M8 21h8"/><path d="M10 9.5l4 2.5-4 2.5z"/></svg>
      Galeri
      <span class="n" id="nGallery2" hidden>0</span>
    </button>
    <button class="dock-btn" data-view="tasks">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 7h16M4 12h16M4 17h10"/></svg>
      Görevler
    </button>
  </nav>
</div>

<div class="toasts" id="toasts"></div>

<script>
const RATES = { "480P": 7, "720P": 13, "1080P": 25 };
const ORDER = ["auth", "upload", "submit", "polling", "download", "done"];
const el = (id) => document.getElementById(id);

const state = {
  resolution: "480P",
  ratio: "adaptive",
  duration: 6,
  startFile: null,
  endFile: null,
  selectedJobId: null,
  jobs: [],
  timer: null,
  view: "gen"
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
  setTimeout(() => t.remove(), 3200);
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text || "");
    toast("Panoya kopyalandı");
  } catch (e) { toast("Kopyalanamadı", true); }
}

/* ---------- tema ---------- */
(function initTheme() {
  const saved = localStorage.getItem("k3-theme");
  const pref = saved || (window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  document.documentElement.setAttribute("data-theme", pref);
  updateThemeMeta(pref);
})();
function updateThemeMeta(mode) {
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", mode === "dark" ? "#0c0a09" : "#f7f4ef");
  el("themeIcon").innerHTML = mode === "dark"
    ? '<path d="M12 3v2m0 14v2M5.6 5.6l1.4 1.4M17 17l1.4 1.4M3 12h2m14 0h2M5.6 18.4 7 17M17 7l1.4-1.4"/><circle cx="12" cy="12" r="4.2"/>'
    : '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>';
}
el("themeBtn").addEventListener("click", () => {
  const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("k3-theme", next);
  updateThemeMeta(next);
});

/* ---------- görünümler ---------- */
function setView(v) {
  state.view = v;
  document.querySelectorAll(".view").forEach((s) => s.classList.toggle("on", s.id === "view-" + v));
  document.querySelectorAll(".tab, .dock-btn").forEach((b) => b.classList.toggle("on", b.dataset.view === v));
  window.scrollTo({ top: 0, behavior: "smooth" });
}
document.querySelectorAll(".tab, .dock-btn").forEach((b) =>
  b.addEventListener("click", () => setView(b.dataset.view))
);

/* ---------- kontroller ---------- */
el("resGrid").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-res]");
  if (!b) return;
  state.resolution = b.dataset.res;
  el("resGrid").querySelectorAll(".opt").forEach((x) => x.classList.toggle("on", x === b));
  refreshCost();
});

el("ratioGrid").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-ratio]");
  if (!b) return;
  state.ratio = b.dataset.ratio;
  el("ratioGrid").querySelectorAll(".opt").forEach((x) => x.classList.toggle("on", x === b));
});

el("durRange").addEventListener("input", (e) => {
  state.duration = Number(e.target.value);
  el("durNum").textContent = state.duration;
  refreshCost();
});

el("promptInput").addEventListener("input", (e) => {
  el("charCount").textContent = e.target.value.length + " karakter";
});
el("charCount").textContent = el("promptInput").value.length + " karakter";

function refreshCost() {
  const rate = RATES[state.resolution] || 7;
  const total = state.duration * rate;
  const txt = total + " kredi";
  el("costTag").textContent = txt + " (" + state.duration + "sn × " + rate + ")";
  el("sendCost").textContent = txt;
}
refreshCost();

function refreshMode() {
  let label = "Text to Video";
  if (state.startFile && state.endFile) label = "Start + End Frame";
  else if (state.startFile) label = "Start Frame";
  else if (state.endFile) label = "End Frame";
  el("modeTag").textContent = label;
}

function bindDrop(dropId, inputId, key) {
  const drop = el(dropId), input = el(inputId);

  const render = (file) => {
    state[key] = file || null;
    refreshMode();
    drop.querySelectorAll("img.pv, .pv-bar").forEach((n) => n.remove());
    if (file) {
      const img = document.createElement("img");
      img.className = "pv";
      img.src = URL.createObjectURL(file);
      img.alt = file.name;
      const bar = document.createElement("div");
      bar.className = "pv-bar";
      bar.innerHTML = '<span>' + esc(file.name.slice(0, 14)) + '</span><button type="button" aria-label="Kaldır">✕</button>';
      bar.querySelector("button").addEventListener("click", (ev) => {
        ev.preventDefault(); ev.stopPropagation();
        input.value = ""; render(null);
      });
      drop.appendChild(img);
      drop.appendChild(bar);
    }
  };

  input.addEventListener("change", () => input.files && input.files[0] && render(input.files[0]));
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (e) => {
    e.preventDefault(); drop.classList.remove("over");
    if (e.dataTransfer.files && e.dataTransfer.files[0]) render(e.dataTransfer.files[0]);
  });
}
bindDrop("dropStart", "inStart", "startFile");
bindDrop("dropEnd", "inEnd", "endFile");

/* ---------- render başlat ---------- */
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
    if (!res.ok) throw new Error(data.error || "İstek başlatılamadı.");
    state.selectedJobId = data.job_id;
    await sync();
    ensurePolling();
    toast("Görev kuyruğa alındı");
    setView("stage");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

/* ---------- çizim ---------- */
function updateSteps(step, status) {
  const idx = ORDER.indexOf(step);
  el("stepsBox").querySelectorAll(".step").forEach((item) => {
    const si = ORDER.indexOf(item.dataset.step);
    item.classList.remove("on", "ok");
    if (status === "failed" && si === idx) item.classList.add("on");
    else if (status === "completed" || (idx > -1 && si < idx)) item.classList.add("ok");
    else if (si === idx) item.classList.add("on");
  });
}

function paint(job, ids) {
  const vid = el(ids.video), blank = el(ids.blank), load = el(ids.loading);
  if (!job) {
    vid.hidden = true; vid.removeAttribute("src");
    blank.hidden = false; load.hidden = true;
    return;
  }
  if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
    blank.hidden = true; load.hidden = true;
    const src = job.local_videos[0];
    if (vid.getAttribute("data-src") !== src) {
      vid.setAttribute("data-src", src);
      vid.src = src; vid.load();
      vid.play().catch(() => {});
    }
    vid.hidden = false;
  } else if (job.status === "failed") {
    vid.hidden = true; blank.hidden = true; load.hidden = false;
    el(ids.title).textContent = "Render başarısız";
    el(ids.sub).textContent = job.error || "Bilinmeyen hata";
  } else {
    vid.hidden = true; blank.hidden = true; load.hidden = false;
    el(ids.title).textContent = job.step_label || "İşleniyor...";
    el(ids.sub).textContent = job.step === "polling"
      ? "Sunucu render ediyor... (" + (job.poll_elapsed || 0) + " sn)"
      : "İşlem adımları canlı takip ediliyor.";
  }
}

function renderLog(id, job) {
  const box = el(id);
  box.innerHTML = (job.logs || []).map((l) =>
    '<div class="log' + (l.includes("HATA:") ? " e" : "") + '">' + esc(l) + "</div>"
  ).join("") || '<div class="log">[hazır] Bekleniyor...</div>';
  box.scrollTop = box.scrollHeight;
}

function renderSelected(job) {
  if (!job) return;
  if (job.email) el("emailTxt").textContent = job.email;
  if (job.credits !== null && job.credits !== undefined) el("creditTxt").textContent = job.credits;
  el("timerTxt").textContent = (job.elapsed || 0) + "s";
  el("lamp").className = "lamp " + (job.status === "running" || job.status === "queued" ? "live" : "ok");

  updateSteps(job.step, job.status);
  paint(job, { video: "vid1", blank: "blank1", loading: "loading1", title: "t1", sub: "s1" });
  paint(job, { video: "vid2", blank: "blank2", loading: "loading2", title: "t2", sub: "s2" });
  renderLog("logBox", job);
  renderLog("logBox2", job);

  const dl = el("dlMain");
  if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
    dl.href = job.local_videos[0]; dl.hidden = false;
  } else { dl.hidden = true; }

  el("infoBox").innerHTML = [
    ["Durum", job.status],
    ["Mod", job.mode_label],
    ["Çözünürlük", job.resolution],
    ["Süre", job.duration + " sn"],
    ["Oran", job.ratio],
    ["Task ID", job.task_id || "—"],
    ["E-posta", job.email || "—"],
    ["Geçen süre", (job.elapsed || 0) + " sn"]
  ].map(([k, v]) =>
    '<div class="log"><span style="color:var(--ink-3)">' + esc(k) + ':</span> ' + esc(v) + "</div>"
  ).join("");
}

function meta(j) {
  return '<span class="c ' + j.status + '">' + j.status + "</span>" +
    '<span class="c">' + esc(j.mode_label) + "</span>" +
    '<span class="c">' + esc(j.resolution) + "</span>" +
    '<span class="c">' + j.duration + "sn</span>" +
    '<span class="c">' + (j.elapsed || 0) + "s</span>";
}

function renderMini(jobs) {
  const box = el("miniList");
  if (!jobs.length) { box.innerHTML = '<div class="log">Henüz görev yok.</div>'; return; }
  box.innerHTML = jobs.slice(0, 10).map((j) => (
    '<div class="task ' + (j.id === state.selectedJobId ? "on" : "") + '" data-id="' + j.id + '">' +
      '<div class="task-top"><div class="chips">' + meta(j) + '</div>' +
      '<button class="x" data-del="' + j.id + '" title="Görevi kaldır" aria-label="Görevi kaldır">' +
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>' +
      "</button></div>" +
      '<div class="task-p" title="' + esc(j.prompt) + '">' + esc(j.prompt) + "</div>" +
    "</div>"
  )).join("");

  box.querySelectorAll(".task").forEach((c) => c.addEventListener("click", (e) => {
    if (e.target.closest("[data-del]")) return;
    state.selectedJobId = c.dataset.id;
    renderSelected(state.jobs.find((x) => x.id === state.selectedJobId));
    renderMini(state.jobs);
    renderPicker(state.jobs);
  }));
  box.querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation(); removeJob(b.dataset.del);
  }));
}

function renderPicker(jobs) {
  const sel = el("jobPicker");
  sel.innerHTML = '<option value="">Görev seç…</option>' + jobs.map((j) =>
    '<option value="' + j.id + '"' + (j.id === state.selectedJobId ? " selected" : "") + ">" +
    esc((j.prompt || "görev").slice(0, 28)) + " · " + j.status + "</option>"
  ).join("");
  sel.onchange = () => {
    state.selectedJobId = sel.value || null;
    renderSelected(state.jobs.find((x) => x.id === state.selectedJobId));
  };
}

function renderGallery(jobs) {
  const done = jobs.filter((j) => j.status === "completed" && j.local_videos && j.local_videos.length);
  el("nGallery").hidden = !done.length;
  el("nGallery").textContent = done.length;
  el("nGallery2").hidden = !done.length;
  el("nGallery2").textContent = done.length;

  const grid = el("galGrid");
  if (!done.length) {
    grid.innerHTML = '<div class="empty-note">Tamamlanan videolar burada listelenecek.</div>';
    return;
  }
  grid.innerHTML = done.map((j) => (
    '<article class="gcard">' +
      '<div class="gmedia"><video src="' + j.local_videos[0] + '" controls muted loop playsinline preload="metadata"></video></div>' +
      '<div class="gbody">' +
        '<div class="chips"><span class="c completed">' + esc(j.resolution) + "</span>" +
          '<span class="c">' + j.duration + " sn</span>" +
          '<span class="c">' + esc(j.ratio) + "</span>" +
          '<span class="c">' + esc(j.mode_label) + "</span></div>" +
        '<div class="gp" title="' + esc(j.prompt) + '">' + esc(j.prompt) + "</div>" +
        '<div class="gactions">' +
          '<button class="x" data-gcopy="' + j.id + '">Prompt kopyala</button>' +
          '<a class="dl-btn" href="' + j.local_videos[0] + '" download>MP4 indir</a>' +
        "</div>" +
      "</div>" +
    "</article>"
  )).join("");

  grid.querySelectorAll("[data-gcopy]").forEach((b) => b.addEventListener("click", () => {
    const j = state.jobs.find((x) => x.id === b.dataset.gcopy);
    if (j) copyText(j.prompt);
  }));
}

function renderRows(jobs) {
  const rows = el("taskRows");
  if (!jobs.length) { rows.innerHTML = '<div class="empty-note">Görev listesi boş.</div>'; return; }
  rows.innerHTML = jobs.map((j) => (
    '<div class="row" data-row="' + j.id + '">' +
      '<div class="row-main"><div class="p" title="' + esc(j.prompt) + '">' + esc(j.prompt) + "</div>" +
        '<div class="m">' + esc(j.resolution) + " · " + j.duration + "sn · " + esc(j.ratio) + " · " + esc(j.mode_label) + " · " + (j.elapsed || 0) + "s</div></div>" +
      '<div class="chips">' + meta(j) + "</div>" +
      '<div class="row-acts">' +
        (j.status === "completed" && j.local_videos && j.local_videos[0]
          ? '<a class="x" href="' + j.local_videos[0] + '" download title="İndir">' +
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14"/></svg></a>'
          : "") +
        '<button class="x" data-open="' + j.id + '" title="Sahnede aç">' +
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="5" width="19" height="12.5" rx="2.5"/><path d="M8 20.5h8"/></svg>' +
        "</button>" +
        '<button class="x" data-delrow="' + j.id + '" title="Görevi kaldır">' +
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>' +
        "</button>" +
      "</div>" +
    "</div>"
  )).join("");

  rows.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", () => {
    state.selectedJobId = b.dataset.open;
    renderSelected(state.jobs.find((x) => x.id === state.selectedJobId));
    renderPicker(state.jobs);
    renderMini(state.jobs);
    setView("stage");
  }));
  rows.querySelectorAll("[data-delrow]").forEach((b) => b.addEventListener("click", () => removeJob(b.dataset.delrow)));
}

/* ---------- görev kaldırma ---------- */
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
    toast("Görev kaldırıldı");
    await sync();
  } catch (err) { toast(err.message, true); }
}

el("delSelected").addEventListener("click", () => {
  if (!state.selectedJobId) { toast("Önce bir görev seç", true); return; }
  removeJob(state.selectedJobId);
});

el("clearAll").addEventListener("click", async () => {
  try {
    const res = await fetch("/api/jobs", { method: "DELETE" });
    const data = await res.json();
    toast((data.deleted ? data.deleted.length : 0) + " görev temizlendi");
    state.selectedJobId = null;
    await sync();
  } catch (err) { toast("Temizlenemedi", true); }
});

/* ---------- polling ---------- */
async function sync() {
  try {
    const res = await fetch("/api/jobs");
    const data = await res.json();
    const jobs = data.jobs || [];
    state.jobs = jobs;

    const active = jobs.filter((j) => j.status === "running" || j.status === "queued");
    el("nActive").hidden = !active.length;
    el("nActive").textContent = active.length;
    el("nActive2").hidden = !active.length;
    el("nActive2").textContent = active.length;

    if (!state.selectedJobId && jobs.length) state.selectedJobId = (active[0] || jobs[0]).id;
    const selected = jobs.find((j) => j.id === state.selectedJobId) || null;
    if (selected) renderSelected(selected);
    else paint(null, { video: "vid2", blank: "blank2", loading: "loading2", title: "t2", sub: "s2" });

    renderMini(jobs);
    renderPicker(jobs);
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
