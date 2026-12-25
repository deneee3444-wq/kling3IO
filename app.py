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
# Tek ikon (sekme ikonu = uygulama ikonu)
# ---------------------------------------------------------------------------
APP_ICON_SVG = r"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#111827"/>
      <stop offset="0.55" stop-color="#0b1020"/>
      <stop offset="1" stop-color="#05060a"/>
    </linearGradient>
    <linearGradient id="aur" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#f7d79a"/>
      <stop offset="0.45" stop-color="#eab86c"/>
      <stop offset="1" stop-color="#7b6bff"/>
    </linearGradient>
    <radialGradient id="glow" cx="0.3" cy="0.2" r="0.9">
      <stop offset="0" stop-color="#eab86c" stop-opacity="0.55"/>
      <stop offset="1" stop-color="#eab86c" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect width="256" height="256" rx="60" fill="url(#bg)"/>
  <rect width="256" height="256" rx="60" fill="url(#glow)"/>
  <circle cx="128" cy="128" r="96" fill="none" stroke="url(#aur)" stroke-width="6" stroke-opacity="0.32"/>
  <path d="M92 74h22v50l52-50h30l-56 52 58 56h-31l-53-52v52H92z" fill="url(#aur)"/>
  <circle cx="72" cy="74" r="7" fill="#eab86c" fill-opacity="0.85"/>
  <circle cx="184" cy="182" r="7" fill="#7b6bff" fill-opacity="0.85"/>
</svg>"""

ICON_PNG_TEMPLATE = None  # PNG, Pillow varsa üretilir; yoksa SVG fallback dönülür

MANIFEST = {
    "id": "k3l",
    "name": "K3 Render Studio",
    "short_name": "K3",
    "start_url": "/",
    "display": "standalone",
    "background_color": "#05060a",
    "theme_color": "#05060a",
    "icons": [
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"},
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
        radius = int(s * 0.234)

        for y in range(s):
            t = y / s
            r = int(17 + (5 - 17) * t)
            g = int(24 + (6 - 24) * t)
            b = int(39 + (10 - 39) * t)
            d.line([(0, y), (s, y)], fill=(r, g, b, 255))

        mask = Image.new("L", (s, s), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, s - 1, s - 1], radius=radius, fill=255)
        img.putalpha(mask)

        d.rounded_rectangle(
            [int(s * 0.04), int(s * 0.04), int(s * 0.96), int(s * 0.96)],
            radius=int(radius * 0.85),
            outline=(234, 184, 108, 90),
            width=int(s * 0.016),
        )
        gold = (234, 184, 108, 255)
        d.rectangle([int(s * 0.36), int(s * 0.29), int(s * 0.445), int(s * 0.72)], fill=gold)
        d.line([int(s * 0.445), int(s * 0.505), int(s * 0.63), int(s * 0.29)], fill=gold, width=int(s * 0.086))
        d.line([int(s * 0.445), int(s * 0.505), int(s * 0.65), int(s * 0.72)], fill=(123, 117, 255, 255), width=int(s * 0.086))
        d.ellipse([int(s * 0.245), int(s * 0.255), int(s * 0.305), int(s * 0.315)], fill=gold)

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
# Arayüz
# ---------------------------------------------------------------------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="dark">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover" />
<meta name="theme-color" content="#05060a" />
<title>K3 Render Studio</title>

<!-- Sekme ikonu ve uygulama ikonu AYNI kaynaktan -->
<link rel="icon" type="image/svg+xml" href="/icon.svg" />
<link rel="icon" type="image/png" sizes="192x192" href="/icon-192.png" />
<link rel="shortcut icon" href="/favicon.ico" />
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png" />
<link rel="manifest" href="/manifest.webmanifest" />
<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-title" content="K3" />
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />

<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@400;500;600;700;800&display=swap" rel="stylesheet" />

<style>
  :root {
    --bg: #05060a;
    --bg-2: #0a0c14;
    --surface: rgba(17, 20, 30, 0.78);
    --surface-2: rgba(24, 28, 40, 0.72);
    --stroke: rgba(255, 255, 255, 0.08);
    --stroke-2: rgba(255, 255, 255, 0.16);
    --text: #f4f6fb;
    --text-2: #9aa3b8;
    --text-3: #616b80;
    --gold: #eab86c;
    --gold-2: #f7d79a;
    --violet: #7b6bff;
    --ok: #34d399;
    --err: #f87171;
    --r-xl: 22px;
    --r-lg: 16px;
    --r-md: 12px;
    --r-sm: 9px;
    --sans: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    --mono: 'JetBrains Mono', ui-monospace, monospace;
    --shadow: 0 26px 70px rgba(0, 0, 0, 0.55);
    --safe-b: env(safe-area-inset-bottom, 0px);
  }

  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html, body { margin: 0; padding: 0; max-width: 100%; overflow-x: hidden; }
  body {
    min-height: 100dvh;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    background-image:
      radial-gradient(60% 42% at 8% -6%, rgba(234, 184, 108, 0.12), transparent 62%),
      radial-gradient(52% 40% at 96% -2%, rgba(123, 107, 255, 0.14), transparent 62%),
      radial-gradient(70% 50% at 50% 108%, rgba(123, 107, 255, 0.08), transparent 60%);
    background-attachment: fixed;
  }
  ::selection { background: rgba(234, 184, 108, 0.28); }
  button, input, textarea, select { font: inherit; color: inherit; }
  a { color: inherit; text-decoration: none; }

  /* ---------- App shell ---------- */
  .app {
    display: grid;
    grid-template-columns: 76px minmax(0, 1fr);
    min-height: 100dvh;
  }

  /* ---------- Rail nav ---------- */
  .rail {
    position: sticky;
    top: 0;
    height: 100dvh;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 6px;
    padding: 16px 10px;
    background: linear-gradient(180deg, rgba(12, 14, 22, 0.9), rgba(7, 8, 13, 0.75));
    border-right: 1px solid var(--stroke);
    backdrop-filter: blur(18px);
    z-index: 30;
  }
  .rail-logo {
    width: 44px; height: 44px;
    border-radius: 14px;
    display: grid; place-items: center;
    margin-bottom: 14px;
    background: linear-gradient(140deg, rgba(234,184,108,0.22), rgba(123,107,255,0.22));
    border: 1px solid rgba(234, 184, 108, 0.35);
    box-shadow: 0 10px 30px rgba(234, 184, 108, 0.16);
    transition: transform .18s ease;
  }
  .rail-logo:hover { transform: translateY(-1px) scale(1.03); }
  .rail-logo svg { width: 30px; height: 30px; display: block; }
  .rail-btn {
    position: relative;
    width: 52px; height: 52px;
    border: 1px solid transparent;
    border-radius: 16px;
    background: transparent;
    color: var(--text-3);
    display: grid; place-items: center;
    cursor: pointer;
    transition: background .18s ease, color .18s ease, border-color .18s ease;
  }
  .rail-btn svg { width: 22px; height: 22px; }
  .rail-btn:hover { color: var(--text); background: rgba(255,255,255,0.05); }
  .rail-btn.active {
    color: var(--gold);
    background: rgba(234, 184, 108, 0.12);
    border-color: rgba(234, 184, 108, 0.32);
  }
  .rail-btn .badge {
    position: absolute;
    top: 4px; right: 4px;
    min-width: 18px; height: 18px;
    padding: 0 5px;
    border-radius: 999px;
    background: var(--gold);
    color: #0a0a0f;
    font: 600 10px/18px var(--mono);
    text-align: center;
  }
  .rail-spacer { flex: 1; }
  .rail-tip {
    position: absolute;
    left: 62px;
    white-space: nowrap;
    padding: 6px 10px;
    border-radius: 9px;
    background: rgba(12, 14, 20, 0.96);
    border: 1px solid var(--stroke);
    font-size: 11.5px;
    font-family: var(--mono);
    color: var(--text);
    opacity: 0;
    transform: translateX(-6px);
    pointer-events: none;
    transition: all .16s ease;
    z-index: 60;
  }
  .rail-btn:hover .rail-tip { opacity: 1; transform: translateX(0); }

  /* ---------- Main ---------- */
  .main { display: flex; flex-direction: column; min-width: 0; }

  .topbar {
    position: sticky;
    top: 0;
    z-index: 25;
    display: flex;
    align-items: center;
    gap: 14px;
    padding: 12px 20px;
    background: rgba(5, 6, 10, 0.72);
    border-bottom: 1px solid var(--stroke);
    backdrop-filter: blur(20px);
  }
  .tb-title { display: flex; flex-direction: column; min-width: 0; }
  .tb-title h1 {
    margin: 0;
    font-size: 16px;
    font-weight: 700;
    letter-spacing: -0.01em;
    line-height: 1.2;
  }
  .tb-title span {
    font-family: var(--mono);
    font-size: 10.5px;
    color: var(--text-3);
    letter-spacing: 0.04em;
    text-transform: uppercase;
  }
  .tb-right { margin-left: auto; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }

  .chip {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 7px 12px;
    border-radius: 999px;
    background: var(--surface);
    border: 1px solid var(--stroke);
    font-family: var(--mono);
    font-size: 11px;
    color: var(--text-2);
    max-width: 240px;
  }
  .chip span.t { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .chip strong { color: var(--gold); font-weight: 600; }
  .dot { width: 7px; height: 7px; border-radius: 50%; flex: 0 0 auto; }
  .dot.ok { background: var(--ok); box-shadow: 0 0 9px var(--ok); }
  .dot.live { background: var(--gold); box-shadow: 0 0 9px var(--gold); animation: pulse 1.4s ease-in-out infinite; }
  @keyframes pulse { 50% { opacity: .35; } }

  .content { padding: 20px; padding-bottom: calc(28px + var(--safe-b)); }

  .view { display: none; }
  .view.active { display: block; animation: fade .22s ease; }
  @keyframes fade { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }

  /* ---------- Generate layout ---------- */
  .grid { display: grid; grid-template-columns: minmax(320px, 400px) minmax(0, 1fr); gap: 16px; align-items: start; }

  .card {
    background: var(--surface);
    border: 1px solid var(--stroke);
    border-radius: var(--r-xl);
    box-shadow: var(--shadow);
    backdrop-filter: blur(22px);
    display: flex;
    flex-direction: column;
    min-width: 0;
    overflow: hidden;
  }
  .card-pad { padding: 16px; display: flex; flex-direction: column; gap: 14px; }
  .card-sticky { position: sticky; top: 74px; }

  .label-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 8px;
  }
  .label {
    font-size: 10.5px;
    font-weight: 700;
    letter-spacing: 0.1em;
    text-transform: uppercase;
    color: var(--text-3);
  }
  .pill-badge {
    font-family: var(--mono);
    font-size: 10.5px;
    padding: 3px 9px;
    border-radius: 999px;
    color: var(--gold);
    background: rgba(234, 184, 108, 0.13);
    border: 1px solid rgba(234, 184, 108, 0.3);
  }

  /* dropzones */
  .drop-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
  .drop {
    position: relative;
    min-height: 104px;
    border-radius: var(--r-md);
    border: 1.5px dashed var(--stroke-2);
    background: rgba(6, 8, 13, 0.62);
    display: grid;
    place-items: center;
    text-align: center;
    padding: 10px;
    cursor: pointer;
    overflow: hidden;
    transition: border-color .2s, background .2s, transform .2s;
  }
  .drop:hover, .drop.dragover { border-color: var(--gold); background: rgba(234, 184, 108, 0.07); transform: translateY(-1px); }
  .drop input { display: none; }
  .drop-ic {
    width: 30px; height: 30px;
    border-radius: 10px;
    display: grid; place-items: center;
    margin: 0 auto 6px;
    color: var(--gold);
    background: rgba(234, 184, 108, 0.12);
  }
  .drop-ic svg { width: 16px; height: 16px; }
  .drop-t { font-size: 12px; font-weight: 600; }
  .drop-s { font-size: 10.5px; color: var(--text-3); }
  .drop img.prev { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .prev-bar {
    position: absolute;
    left: 6px; right: 6px; bottom: 6px;
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
    padding: 4px 8px;
    border-radius: 8px;
    background: rgba(4, 6, 10, 0.82);
    backdrop-filter: blur(8px);
    font-family: var(--mono);
    font-size: 10px;
    z-index: 2;
  }
  .prev-bar button { background: none; border: 0; color: var(--err); cursor: pointer; font-size: 13px; line-height: 1; }

  /* prompt */
  .prompt-wrap { position: relative; }
  textarea {
    width: 100%;
    min-height: 108px;
    resize: vertical;
    padding: 12px 13px 12px;
    border-radius: var(--r-md);
    border: 1px solid var(--stroke);
    background: rgba(5, 7, 12, 0.9);
    color: var(--text);
    font-size: 13.5px;
    line-height: 1.55;
    outline: none;
    transition: border-color .2s, box-shadow .2s;
  }
  textarea::placeholder { color: var(--text-3); }
  textarea:focus { border-color: rgba(234, 184, 108, 0.55); box-shadow: 0 0 0 3px rgba(234, 184, 108, 0.12); }

  .seg {
    display: flex;
    gap: 6px;
    padding: 5px;
    border-radius: 14px;
    background: rgba(5, 7, 12, 0.85);
    border: 1px solid var(--stroke);
    flex-wrap: wrap;
  }
  .seg button {
    flex: 1 1 auto;
    min-width: 68px;
    border: 1px solid transparent;
    background: transparent;
    border-radius: 10px;
    padding: 9px 10px;
    font-family: var(--mono);
    font-size: 11.5px;
    font-weight: 500;
    color: var(--text-2);
    cursor: pointer;
    transition: all .16s ease;
  }
  .seg button:hover { color: var(--text); background: rgba(255,255,255,0.05); }
  .seg button.on {
    color: var(--gold);
    background: rgba(234, 184, 108, 0.14);
    border-color: rgba(234, 184, 108, 0.38);
  }

  .range {
    display: flex;
    align-items: center;
    gap: 12px;
    padding: 11px 13px;
    border-radius: var(--r-md);
    border: 1px solid var(--stroke);
    background: rgba(5, 7, 12, 0.85);
  }
  input[type=range] {
    -webkit-appearance: none;
    appearance: none;
    flex: 1;
    height: 4px;
    border-radius: 999px;
    background: linear-gradient(90deg, var(--gold), var(--violet));
    outline: none;
  }
  input[type=range]::-webkit-slider-thumb {
    -webkit-appearance: none;
    width: 20px; height: 20px;
    border-radius: 50%;
    background: #fff;
    border: 3px solid var(--gold);
    box-shadow: 0 4px 14px rgba(234, 184, 108, 0.4);
    cursor: pointer;
  }
  input[type=range]::-moz-range-thumb {
    width: 16px; height: 16px;
    border-radius: 50%;
    background: #fff;
    border: 3px solid var(--gold);
    cursor: pointer;
  }
  .range-val { font-family: var(--mono); font-size: 12.5px; font-weight: 600; color: var(--gold); min-width: 46px; text-align: right; }

  .switch-row {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 11px 13px;
    border-radius: var(--r-md);
    border: 1px solid var(--stroke);
    background: rgba(5, 7, 12, 0.72);
  }
  .switch-row b { display: block; font-size: 12.5px; font-weight: 600; }
  .switch-row small { font-family: var(--mono); font-size: 10px; color: var(--text-3); }
  .sw { position: relative; width: 46px; height: 26px; flex: 0 0 auto; }
  .sw input { opacity: 0; width: 0; height: 0; }
  .sw i {
    position: absolute; inset: 0;
    border-radius: 999px;
    background: rgba(255,255,255,0.14);
    cursor: pointer;
    transition: background .2s;
  }
  .sw i::after {
    content: "";
    position: absolute;
    top: 3px; left: 3px;
    width: 20px; height: 20px;
    border-radius: 50%;
    background: #fff;
    transition: transform .2s, background .2s;
  }
  .sw input:checked + i { background: linear-gradient(120deg, var(--gold), #d4943a); }
  .sw input:checked + i::after { transform: translateX(20px); background: #090a0f; }

  .cta {
    width: 100%;
    border: 0;
    border-radius: 14px;
    padding: 15px 18px;
    font-size: 14.5px;
    font-weight: 700;
    color: #0a0a0f;
    background: linear-gradient(120deg, #f7d79a, #eab86c 45%, #b98ef0 100%);
    box-shadow: 0 14px 34px rgba(234, 184, 108, 0.26);
    cursor: pointer;
    display: flex; align-items: center; justify-content: center; gap: 10px;
    transition: transform .16s ease, box-shadow .2s ease, opacity .2s ease;
  }
  .cta:hover:not(:disabled) { transform: translateY(-2px); box-shadow: 0 18px 40px rgba(234, 184, 108, 0.34); }
  .cta:disabled { opacity: .55; cursor: not-allowed; }
  .cta svg { width: 18px; height: 18px; }
  .cost { font-family: var(--mono); font-size: 11px; color: var(--gold); }

  /* ---------- Stage ---------- */
  .stage-head {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 12px 14px;
    border-bottom: 1px solid var(--stroke);
    flex-wrap: wrap;
  }
  .stage-head .label { margin: 0; }
  .screen {
    position: relative;
    width: 100%;
    aspect-ratio: 16 / 9;
    max-height: 62vh;
    background:
      radial-gradient(circle at 50% 45%, rgba(234,184,108,0.09), transparent 62%),
      #030407;
    display: grid;
    place-items: center;
    overflow: hidden;
  }
  .screen video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; background: #000; }
  .empty { text-align: center; padding: 22px; max-width: 460px; }
  .empty .tagline {
    display: inline-block;
    padding: 5px 12px; border-radius: 999px;
    font-family: var(--mono); font-size: 10.5px; letter-spacing: .06em;
    color: var(--gold);
    background: rgba(234,184,108,0.1);
    border: 1px solid rgba(234,184,108,0.3);
    margin-bottom: 12px;
  }
  .empty h2 { margin: 0 0 8px; font-size: 21px; font-weight: 700; letter-spacing: -0.02em; }
  .empty p { margin: 0; font-size: 13px; color: var(--text-2); }
  .ring {
    width: 46px; height: 46px; margin: 0 auto 14px;
    border-radius: 50%;
    border: 3px solid rgba(255,255,255,0.1);
    border-top-color: var(--gold);
    animation: spin .9s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  .stepper { display: grid; grid-template-columns: repeat(5, 1fr); gap: 8px; padding: 14px; }
  .step {
    padding: 9px 10px;
    border-radius: var(--r-sm);
    border: 1px solid var(--stroke);
    background: rgba(6, 8, 13, 0.6);
    font-size: 11px;
    color: var(--text-3);
    transition: all .2s ease;
  }
  .step b { display: block; font-family: var(--mono); font-size: 9.5px; font-weight: 600; opacity: .8; margin-bottom: 2px; }
  .step.active { border-color: rgba(234,184,108,0.55); background: rgba(234,184,108,0.1); color: var(--gold); }
  .step.done { border-color: rgba(52,211,153,0.36); color: var(--ok); }
  .step.error { border-color: rgba(248,113,113,0.5); color: var(--err); }

  .dock { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; padding: 0 14px 14px; }
  .box {
    border: 1px solid var(--stroke);
    border-radius: var(--r-md);
    background: rgba(5, 7, 12, 0.82);
    display: flex; flex-direction: column;
    min-width: 0;
    overflow: hidden;
  }
  .box-head {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 9px 11px;
    border-bottom: 1px solid var(--stroke);
  }
  .box-scroll { max-height: 168px; overflow-y: auto; padding: 9px 11px; display: flex; flex-direction: column; gap: 7px; }
  .console { font-family: var(--mono); font-size: 10.5px; line-height: 1.55; color: #a8b1c5; overflow-wrap: anywhere; }
  .console .err { color: var(--err); }

  .task {
    padding: 10px;
    border-radius: var(--r-sm);
    border: 1px solid var(--stroke);
    background: rgba(24, 28, 40, 0.6);
    display: flex; flex-direction: column; gap: 7px;
    cursor: pointer;
    transition: border-color .16s, background .16s;
  }
  .task:hover { border-color: var(--stroke-2); }
  .task.sel { border-color: rgba(234,184,108,0.5); background: rgba(234,184,108,0.07); }
  .task-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .tags { display: flex; gap: 5px; flex-wrap: wrap; }
  .tag {
    font-family: var(--mono); font-size: 10px;
    padding: 2px 7px; border-radius: 6px;
    background: rgba(255,255,255,0.06); color: var(--text-2);
  }
  .tag.running { color: var(--gold); background: rgba(234,184,108,0.14); }
  .tag.queued { color: var(--violet); background: rgba(123,107,255,0.16); }
  .tag.completed { color: var(--ok); background: rgba(52,211,153,0.14); }
  .tag.failed { color: var(--err); background: rgba(248,113,113,0.14); }
  .task-prompt { font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .ic-btn {
    border: 1px solid var(--stroke);
    background: rgba(255,255,255,0.04);
    border-radius: 8px;
    padding: 5px 8px;
    color: var(--text-3);
    cursor: pointer;
    display: inline-grid; place-items: center;
    transition: all .16s ease;
  }
  .ic-btn svg { width: 14px; height: 14px; }
  .ic-btn:hover { color: var(--text); border-color: var(--stroke-2); }
  .ic-btn.danger:hover { color: var(--err); border-color: rgba(248,113,113,0.45); background: rgba(248,113,113,0.1); }
  .ic-btn.ghost-gold { color: var(--gold); border-color: rgba(234,184,108,0.35); background: rgba(234,184,108,0.1); }

  .dl {
    display: inline-flex; align-items: center; gap: 7px;
    padding: 9px 13px;
    border-radius: 10px;
    font-size: 12px; font-weight: 600;
    color: #0a0a0f;
    background: linear-gradient(120deg, #f7d79a, #eab86c);
    border: 0;
    cursor: pointer;
  }
  .dl svg { width: 14px; height: 14px; }

  /* ---------- Gallery / Tasks views ---------- */
  .page-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 12px; margin-bottom: 16px; flex-wrap: wrap; }
  .page-head h2 { margin: 0; font-size: 22px; font-weight: 700; letter-spacing: -0.02em; }
  .page-head p { margin: 4px 0 0; font-size: 12.5px; color: var(--text-3); }

  .gal { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 14px; }
  .gal-card {
    border: 1px solid var(--stroke);
    border-radius: var(--r-lg);
    background: var(--surface);
    overflow: hidden;
    display: flex; flex-direction: column;
    transition: transform .18s ease, border-color .18s ease;
  }
  .gal-card:hover { transform: translateY(-2px); border-color: var(--stroke-2); }
  .gal-media { position: relative; aspect-ratio: 16 / 9; background: #000; }
  .gal-media video { width: 100%; height: 100%; object-fit: contain; display: block; }
  .gal-body { padding: 12px; display: flex; flex-direction: column; gap: 10px; }
  .gal-prompt {
    font-size: 12.5px;
    display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical;
    overflow: hidden; overflow-wrap: anywhere;
  }
  .gal-actions { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }

  .rows { display: flex; flex-direction: column; gap: 10px; }
  .row {
    display: flex; align-items: center; gap: 12px;
    padding: 13px 14px;
    border: 1px solid var(--stroke);
    border-radius: var(--r-md);
    background: var(--surface);
    flex-wrap: wrap;
  }
  .row-main { flex: 1; min-width: 200px; }
  .row-main .p { font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .row-main .m { font-family: var(--mono); font-size: 10.5px; color: var(--text-3); margin-top: 4px; }
  .row-actions { display: flex; gap: 6px; align-items: center; }

  .hint { font-size: 12.5px; color: var(--text-3); padding: 18px; text-align: center; }

  /* ---------- Toast ---------- */
  .toasts {
    position: fixed;
    left: 50%;
    bottom: calc(20px + var(--safe-b));
    transform: translateX(-50%);
    display: flex; flex-direction: column; gap: 8px;
    z-index: 90;
    width: min(420px, calc(100vw - 32px));
    pointer-events: none;
  }
  .toast {
    padding: 11px 14px;
    border-radius: 12px;
    background: rgba(12, 15, 22, 0.96);
    border: 1px solid var(--stroke-2);
    font-size: 12.5px;
    box-shadow: 0 18px 44px rgba(0,0,0,.5);
    animation: toastIn .22s ease;
  }
  .toast.err { border-color: rgba(248,113,113,0.5); color: #fecaca; }
  @keyframes toastIn { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: none; } }

  /* ---------- Mobile ---------- */
  @media (max-width: 1080px) {
    .grid { grid-template-columns: minmax(0, 1fr); }
    .card-sticky { position: static; }
    .screen { max-height: none; }
  }
  @media (max-width: 860px) {
    .app { grid-template-columns: minmax(0, 1fr); }
    .rail {
      position: fixed;
      inset: auto 0 0 0;
      height: auto;
      flex-direction: row;
      justify-content: space-around;
      align-items: center;
      gap: 0;
      padding: 8px 10px calc(8px + var(--safe-b));
      border-right: 0;
      border-top: 1px solid var(--stroke);
      background: rgba(6, 8, 13, 0.92);
    }
    .rail-logo { display: none; }
    .rail-spacer { display: none; }
    .rail-btn { width: 100%; height: 52px; border-radius: 14px; }
    .rail-btn .badge { top: 6px; right: calc(50% - 24px); }
    .rail-tip { display: none; }
    .topbar { padding: 10px 14px; gap: 10px; }
    .tb-title span { display: none; }
    .content { padding: 14px; padding-bottom: calc(96px + var(--safe-b)); }
    .chip { max-width: none; padding: 6px 10px; }
    .dock { grid-template-columns: minmax(0, 1fr); }
    .stepper { grid-template-columns: repeat(2, 1fr); }
    .gal { grid-template-columns: minmax(0, 1fr); }
    .cta { position: sticky; bottom: calc(76px + var(--safe-b)); z-index: 5; }
  }
  @media (max-width: 420px) {
    .topbar .chip.opt { display: none; }
    .drop { min-height: 92px; }
    .empty h2 { font-size: 18px; }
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
      <linearGradient id="lgA" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="#f7d79a"/><stop offset="0.5" stop-color="#eab86c"/><stop offset="1" stop-color="#7b6bff"/>
      </linearGradient>
    </defs>
    <path d="M92 74h22v50l52-50h30l-56 52 58 56h-31l-53-52v52H92z" fill="url(#lgA)"/>
    <circle cx="72" cy="74" r="7" fill="#eab86c"/>
    <circle cx="184" cy="182" r="7" fill="#7b6bff"/>
  </symbol>
</svg>

<div class="app">
  <!-- ---------- Rail ---------- -->
  <aside class="rail">
    <div class="rail-logo" title="K3 Render Studio">
      <svg><use href="#logo"/></svg>
    </div>

    <button class="rail-btn active" data-view="gen">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <path d="M12 3v4m0 10v4M3 12h4m10 0h4"/><circle cx="12" cy="12" r="3.4"/>
      </svg>
      <span class="rail-tip">Oluştur</span>
    </button>

    <button class="rail-btn" data-view="stage">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <rect x="2.5" y="4.5" width="19" height="13" rx="2.5"/><path d="M8 20.5h8"/>
      </svg>
      <span class="badge" id="navActive" hidden>0</span>
      <span class="rail-tip">Sahne</span>
    </button>

    <button class="rail-btn" data-view="gallery">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <rect x="3" y="3" width="7.5" height="7.5" rx="2"/><rect x="13.5" y="3" width="7.5" height="7.5" rx="2"/>
        <rect x="3" y="13.5" width="7.5" height="7.5" rx="2"/><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="2"/>
      </svg>
      <span class="badge" id="navGallery" hidden>0</span>
      <span class="rail-tip">Galeri</span>
    </button>

    <button class="rail-btn" data-view="tasks">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
        <path d="M4 7h16M4 12h16M4 17h10"/>
      </svg>
      <span class="rail-tip">Görevler</span>
    </button>
  </aside>

  <!-- ---------- Main ---------- -->
  <div class="main">
    <header class="topbar">
      <div class="tb-title">
        <h1>K3 Render Studio</h1>
        <span>Wan 3.0 · Kling 3.0</span>
      </div>
      <div class="tb-right">
        <div class="chip opt"><span class="dot ok" id="statusDot"></span><span class="t" id="emailBadge">Oturum bekleniyor</span></div>
        <div class="chip">Kredi <strong id="creditBadge">—</strong></div>
        <div class="chip">Süre <strong id="timerBadge">0s</strong></div>
      </div>
    </header>

    <div class="content">
      <!-- ================= GENERATE ================= -->
      <section class="view active" id="view-gen">
        <div class="grid">
          <!-- Controls -->
          <div class="card card-sticky">
            <form class="card-pad" id="genForm" autocomplete="off">
              <div>
                <div class="label-row">
                  <span class="label">Referans Kareler</span>
                  <span class="pill-badge" id="modeBadge">Text to Video</span>
                </div>
                <div class="drop-grid">
                  <label class="drop" id="startDrop">
                    <input type="file" id="startInput" accept="image/*" />
                    <div>
                      <div class="drop-ic">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
                      </div>
                      <div class="drop-t">Start Frame</div>
                      <div class="drop-s">Opsiyonel</div>
                    </div>
                  </label>
                  <label class="drop" id="endDrop">
                    <input type="file" id="endInput" accept="image/*" />
                    <div>
                      <div class="drop-ic">
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>
                      </div>
                      <div class="drop-t">End Frame</div>
                      <div class="drop-s">Opsiyonel</div>
                    </div>
                  </label>
                </div>
              </div>

              <div>
                <div class="label-row">
                  <span class="label">Sahne Promptu</span>
                  <button type="button" class="ic-btn" id="copyPrompt" title="Promptu kopyala">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
                      <rect x="9" y="9" width="11" height="11" rx="2.5"/><path d="M15 5.5A2.5 2.5 0 0 0 12.5 3h-6A3.5 3.5 0 0 0 3 6.5v6A2.5 2.5 0 0 0 5.5 15"/>
                    </svg>
                  </button>
                </div>
                <textarea id="promptInput" placeholder="Sahneyi, hareketi ve kamerayı tarif et...">hello</textarea>
              </div>

              <div>
                <div class="label-row">
                  <span class="label">Çözünürlük</span>
                  <span class="cost" id="costEstimate">42 kredi</span>
                </div>
                <div class="seg" id="resSeg">
                  <button type="button" class="on" data-res="480P">480P</button>
                  <button type="button" data-res="720P">720P</button>
                  <button type="button" data-res="1080P">1080P</button>
                </div>
              </div>

              <div>
                <div class="label-row"><span class="label">Süre</span></div>
                <div class="range">
                  <input type="range" id="durRange" min="2" max="15" value="6" />
                  <span class="range-val" id="durVal">6 sn</span>
                </div>
              </div>

              <div>
                <div class="label-row"><span class="label">En / Boy Oranı</span></div>
                <div class="seg" id="ratioSeg">
                  <button type="button" class="on" data-ratio="adaptive">adaptive</button>
                  <button type="button" data-ratio="16:9">16:9</button>
                  <button type="button" data-ratio="9:16">9:16</button>
                  <button type="button" data-ratio="1:1">1:1</button>
                  <button type="button" data-ratio="4:3">4:3</button>
                  <button type="button" data-ratio="3:4">3:4</button>
                </div>
              </div>

              <div class="switch-row">
                <div>
                  <b>Webshare Proxy (-rotate)</b>
                  <small>socks5h://p.webshare.io:80</small>
                </div>
                <label class="sw">
                  <input type="checkbox" id="proxyToggle" {{ 'checked' if proxy_default else '' }} />
                  <i></i>
                </label>
              </div>

              <button type="submit" class="cta" id="submitBtn">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M5 12h14M13 6l6 6-6 6"/>
                </svg>
                <span>Kareleri Oluştur</span>
              </button>
            </form>
          </div>

          <!-- Stage preview -->
          <div class="card">
            <div class="stage-head">
              <span class="label">Canlı Sahne</span>
              <a class="dl" id="stageDl" hidden download>
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14"/></svg>
                MP4 İndir
              </a>
            </div>

            <div class="screen">
              <div class="empty" id="emptyStage">
                <span class="tagline">WAN 3.0 · STANDARD</span>
                <h2>Sinematik video sahnesi</h2>
                <p>Görsel yüklemezsen Text-to-Video, yalnızca Start yüklersen Start Frame, ikisini birden yüklersen Start + End akar.</p>
              </div>
              <div class="empty" id="loadingStage" hidden>
                <div class="ring"></div>
                <h2 id="loadTitle">Hazırlanıyor...</h2>
                <p id="loadSub">İşlem adımları canlı takip ediliyor.</p>
              </div>
              <video id="resultVideo" hidden controls autoplay muted loop playsinline></video>
            </div>

            <div class="stepper">
              <div class="step" data-step="auth"><b>01</b>Mail & OTP</div>
              <div class="step" data-step="upload"><b>02</b>Görsel</div>
              <div class="step" data-step="submit"><b>03</b>İstek</div>
              <div class="step" data-step="polling"><b>04</b>Render</div>
              <div class="step" data-step="download"><b>05</b>İndirme</div>
            </div>

            <div class="dock">
              <div class="box">
                <div class="box-head"><span class="label">Son Görevler</span></div>
                <div class="box-scroll" id="miniTasks"></div>
              </div>
              <div class="box">
                <div class="box-head"><span class="label">Canlı Günlük</span></div>
                <div class="box-scroll console" id="consoleBox">
                  <div>[hazır] Stüdyo başlatıldı.</div>
                </div>
              </div>
            </div>
          </div>
        </div>
      </section>

      <!-- ================= STAGE ================= -->
      <section class="view" id="view-stage">
        <div class="page-head">
          <div>
            <h2>Sahne</h2>
            <p>Seçili görevin canlı durumu ve çıktısı.</p>
          </div>
          <div class="row-actions">
            <select class="seg" id="jobPicker" style="padding:5px 10px"></select>
            <button class="ic-btn danger" id="removeSelected" title="Seçili görevi kaldır">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
                <path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/>
              </svg>
            </button>
          </div>
        </div>
        <div class="card">
          <div class="screen" id="stage2Screen">
            <div class="empty" id="emptyStage2">
              <span class="tagline">BEKLEMEDE</span>
              <h2>Henüz seçili görev yok</h2>
              <p>Oluştur sekmesinden yeni bir görev başlatabilirsin.</p>
            </div>
            <div class="empty" id="loadingStage2" hidden>
              <div class="ring"></div>
              <h2 id="loadTitle2">Hazırlanıyor...</h2>
              <p id="loadSub2">İşlem adımları canlı takip ediliyor.</p>
            </div>
            <video id="resultVideo2" hidden controls autoplay muted loop playsinline></video>
          </div>
        </div>
      </section>

      <!-- ================= GALLERY ================= -->
      <section class="view" id="view-gallery">
        <div class="page-head">
          <div>
            <h2>Galeri</h2>
            <p>Tamamlanan videolar.</p>
          </div>
        </div>
        <div class="gal" id="galGrid"></div>
      </section>

      <!-- ================= TASKS ================= -->
      <section class="view" id="view-tasks">
        <div class="page-head">
          <div>
            <h2>Görevler</h2>
            <p>Tüm görevleri yönet, kaldır.</p>
          </div>
          <button class="ic-btn ghost-gold" id="clearDone">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">
              <path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/>
            </svg>
            Tümünü temizle
          </button>
        </div>
        <div class="rows" id="taskRows"></div>
      </section>
    </div>
  </div>
</div>

<div class="toasts" id="toasts"></div>

<script>
const RATES = { "480P": 7, "720P": 13, "1080P": 25 };
const STEP_ORDER = ["auth", "upload", "submit", "polling", "download", "done"];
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

async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text || "");
    if (btn) {
      btn.classList.add("copied");
      setTimeout(() => btn.classList.remove("copied"), 900);
    }
    toast("Kopyalandı");
  } catch (e) { toast("Kopyalanamadı", true); }
}

/* ---------- views ---------- */
function setView(v) {
  state.view = v;
  document.querySelectorAll(".view").forEach((s) => s.classList.toggle("active", s.id === "view-" + v));
  document.querySelectorAll(".rail-btn").forEach((b) => b.classList.toggle("active", b.dataset.view === v));
  window.scrollTo({ top: 0, behavior: "smooth" });
}
document.querySelectorAll(".rail-btn").forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));

/* ---------- controls ---------- */
el("resSeg").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-res]");
  if (!b) return;
  state.resolution = b.dataset.res;
  el("resSeg").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
  refreshCost();
});

el("ratioSeg").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-ratio]");
  if (!b) return;
  state.ratio = b.dataset.ratio;
  el("ratioSeg").querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
});

el("durRange").addEventListener("input", (e) => {
  state.duration = Number(e.target.value);
  el("durVal").textContent = state.duration + " sn";
  refreshCost();
});

function refreshCost() {
  const rate = RATES[state.resolution] || 7;
  el("costEstimate").textContent = (state.duration * rate) + " kredi (" + state.duration + "sn × " + rate + ")";
}
refreshCost();

el("copyPrompt").addEventListener("click", (e) => copyText(el("promptInput").value, e.currentTarget));

function refreshMode() {
  let label = "Text to Video";
  if (state.startFile && state.endFile) label = "Start + End Frame";
  else if (state.startFile) label = "Start Frame";
  else if (state.endFile) label = "End Frame";
  el("modeBadge").textContent = label;
}

function bindDrop(dropId, inputId, key) {
  const drop = el(dropId), input = el(inputId);

  const render = (file) => {
    state[key] = file || null;
    refreshMode();
    drop.querySelectorAll("img.prev, .prev-bar").forEach((n) => n.remove());
    if (file) {
      const img = document.createElement("img");
      img.className = "prev";
      img.src = URL.createObjectURL(file);
      const bar = document.createElement("div");
      bar.className = "prev-bar";
      bar.innerHTML = '<span>' + esc(file.name.slice(0, 12)) + '</span><button type="button" aria-label="Kaldır">✕</button>';
      bar.querySelector("button").addEventListener("click", (ev) => {
        ev.preventDefault(); ev.stopPropagation();
        input.value = ""; render(null);
      });
      drop.appendChild(img);
      drop.appendChild(bar);
    }
  };

  input.addEventListener("change", () => input.files && input.files[0] && render(input.files[0]));
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("dragover"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("dragover"));
  drop.addEventListener("drop", (e) => {
    e.preventDefault(); drop.classList.remove("dragover");
    if (e.dataTransfer.files && e.dataTransfer.files[0]) render(e.dataTransfer.files[0]);
  });
}
bindDrop("startDrop", "startInput", "startFile");
bindDrop("endDrop", "endInput", "endFile");

/* ---------- submit ---------- */
el("genForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = el("submitBtn");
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

/* ---------- rendering ---------- */
function updateStepper(step, status) {
  const idx = STEP_ORDER.indexOf(step);
  document.querySelectorAll(".step").forEach((item) => {
    const sIdx = STEP_ORDER.indexOf(item.dataset.step);
    item.classList.remove("active", "done", "error");
    if (status === "failed" && sIdx === idx) item.classList.add("error");
    else if (status === "completed" || (idx > -1 && sIdx < idx)) item.classList.add("done");
    else if (sIdx === idx) item.classList.add("active");
  });
}

function paintStage(job, ids) {
  const vid = el(ids.video), empty = el(ids.empty), load = el(ids.loading);
  if (!job) {
    vid.hidden = true; vid.removeAttribute("src");
    empty.hidden = false; load.hidden = true;
    return;
  }
  if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
    empty.hidden = true; load.hidden = true;
    const src = job.local_videos[0];
    if (vid.getAttribute("data-src") !== src) {
      vid.setAttribute("data-src", src);
      vid.src = src; vid.load();
      vid.play().catch(() => {});
    }
    vid.hidden = false;
  } else if (job.status === "failed") {
    vid.hidden = true; empty.hidden = true; load.hidden = false;
    el(ids.title).textContent = "İşlem başarısız";
    el(ids.sub).textContent = job.error || "Bilinmeyen hata";
  } else {
    vid.hidden = true; empty.hidden = true; load.hidden = false;
    el(ids.title).textContent = job.step_label || "İşleniyor...";
    el(ids.sub).textContent = job.step === "polling"
      ? "Sunucu render ediyor... (" + (job.poll_elapsed || 0) + " sn)"
      : "İşlem adımları canlı takip ediliyor.";
  }
}

function renderSelected(job) {
  if (!job) return;
  if (job.email) el("emailBadge").textContent = job.email;
  if (job.credits !== null && job.credits !== undefined) el("creditBadge").textContent = job.credits;
  el("timerBadge").textContent = (job.elapsed || 0) + "s";
  el("statusDot").className = "dot " + (job.status === "running" || job.status === "queued" ? "live" : "ok");

  updateStepper(job.step, job.status);
  paintStage(job, { video: "resultVideo", empty: "emptyStage", loading: "loadingStage", title: "loadTitle", sub: "loadSub" });
  paintStage(job, { video: "resultVideo2", empty: "emptyStage2", loading: "loadingStage2", title: "loadTitle2", sub: "loadSub2" });

  const dl = el("stageDl");
  if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
    dl.href = job.local_videos[0]; dl.hidden = false;
  } else { dl.hidden = true; }

  const box = el("consoleBox");
  box.innerHTML = (job.logs || []).map((l) =>
    '<div class="' + (l.includes("HATA:") ? "err" : "") + '">' + esc(l) + "</div>"
  ).join("") || "<div>[hazır] Bekleniyor...</div>";
  box.scrollTop = box.scrollHeight;
}

function taskMeta(j) {
  return '<span class="tag ' + j.status + '">' + j.status + "</span>" +
    '<span class="tag">' + esc(j.mode_label) + "</span>" +
    '<span class="tag">' + esc(j.resolution) + "</span>" +
    '<span class="tag">' + j.duration + "sn</span>" +
    '<span class="tag">' + (j.elapsed || 0) + "s</span>";
}

function renderMini(jobs) {
  const box = el("miniTasks");
  if (!jobs.length) { box.innerHTML = '<div class="hint" style="padding:8px">Henüz görev yok.</div>'; return; }
  box.innerHTML = jobs.slice(0, 8).map((j) => (
    '<div class="task ' + (j.id === state.selectedJobId ? "sel" : "") + '" data-id="' + j.id + '">' +
      '<div class="task-top"><div class="tags">' + taskMeta(j) + '</div>' +
      '<button class="ic-btn danger" data-del="' + j.id + '" title="Görevi kaldır">' +
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>' +
      '</button></div>' +
      '<div class="task-prompt" title="' + esc(j.prompt) + '">' + esc(j.prompt) + '</div>' +
    '</div>'
  )).join("");

  box.querySelectorAll(".task").forEach((c) => c.addEventListener("click", (e) => {
    if (e.target.closest("[data-del]")) return;
    state.selectedJobId = c.dataset.id;
    const j = state.jobs.find((x) => x.id === state.selectedJobId);
    renderSelected(j);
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
    const j = state.jobs.find((x) => x.id === state.selectedJobId);
    renderSelected(j);
  };
}

function renderGallery(jobs) {
  const done = jobs.filter((j) => j.status === "completed" && j.local_videos && j.local_videos.length);
  el("navGallery").hidden = !done.length;
  el("navGallery").textContent = done.length;
  const grid = el("galGrid");
  if (!done.length) { grid.innerHTML = '<div class="hint">Tamamlanan videolar burada listelenecek.</div>'; return; }
  grid.innerHTML = done.map((j) => (
    '<article class="gal-card">' +
      '<div class="gal-media"><video src="' + j.local_videos[0] + '" controls muted loop playsinline preload="metadata"></video></div>' +
      '<div class="gal-body">' +
        '<div class="tags"><span class="tag completed">' + esc(j.resolution) + "</span>" +
          '<span class="tag">' + j.duration + " sn</span>" +
          '<span class="tag">' + esc(j.ratio) + "</span>" +
          '<span class="tag">' + esc(j.mode_label) + "</span></div>" +
        '<div class="gal-prompt" title="' + esc(j.prompt) + '">' + esc(j.prompt) + "</div>" +
        '<div class="gal-actions">' +
          '<button class="ic-btn" data-gcopy="' + j.id + '">Prompt kopyala</button>' +
          '<a class="dl" href="' + j.local_videos[0] + '" download>MP4 indir</a>' +
        "</div>" +
      "</div>" +
    "</article>"
  )).join("");

  grid.querySelectorAll("[data-gcopy]").forEach((b) => b.addEventListener("click", () => {
    const j = state.jobs.find((x) => x.id === b.dataset.gcopy);
    if (j) copyText(j.prompt, b);
  }));
}

function renderRows(jobs) {
  const rows = el("taskRows");
  if (!jobs.length) { rows.innerHTML = '<div class="hint">Görev listesi boş.</div>'; return; }
  rows.innerHTML = jobs.map((j) => (
    '<div class="row" data-row="' + j.id + '">' +
      '<div class="row-main"><div class="p" title="' + esc(j.prompt) + '">' + esc(j.prompt) + "</div>" +
        '<div class="m">' + esc(j.resolution) + " · " + j.duration + "sn · " + esc(j.ratio) + " · " + esc(j.mode_label) + " · " + (j.elapsed || 0) + "s</div></div>" +
      '<div class="tags">' + taskMeta(j) + "</div>" +
      '<div class="row-actions">' +
        (j.status === "completed" && j.local_videos && j.local_videos[0]
          ? '<a class="ic-btn ghost-gold" href="' + j.local_videos[0] + '" download title="İndir">' +
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v11m0 0 4-4m-4 4-4-4M5 19h14"/></svg></a>'
          : "") +
        '<button class="ic-btn" data-open="' + j.id + '" title="Sahnede aç">' +
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="2.5" y="4.5" width="19" height="13" rx="2.5"/><path d="M8 20.5h8"/></svg>' +
        '</button>' +
        '<button class="ic-btn danger" data-delrow="' + j.id + '" title="Görevi kaldır">' +
          '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 7h16M9 7V5h6v2M6 7l1 13h10l1-13"/></svg>' +
        '</button>' +
      "</div>" +
    "</div>"
  )).join("");

  rows.querySelectorAll("[data-open]").forEach((b) => b.addEventListener("click", () => {
    state.selectedJobId = b.dataset.open;
    const j = state.jobs.find((x) => x.id === state.selectedJobId);
    renderSelected(j); renderPicker(state.jobs); renderMini(state.jobs);
    setView("stage");
  }));
  rows.querySelectorAll("[data-delrow]").forEach((b) => b.addEventListener("click", () => removeJob(b.dataset.delrow)));
}

/* ---------- delete ---------- */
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

el("removeSelected").addEventListener("click", () => {
  if (!state.selectedJobId) { toast("Önce görev seç", true); return; }
  removeJob(state.selectedJobId);
});

el("clearDone").addEventListener("click", async () => {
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
    el("navActive").hidden = !active.length;
    el("navActive").textContent = active.length;

    if (!state.selectedJobId && jobs.length) state.selectedJobId = (active[0] || jobs[0]).id;
    const selected = jobs.find((j) => j.id === state.selectedJobId) || null;
    if (selected) renderSelected(selected);
    else paintStage(null, { video: "resultVideo2", empty: "emptyStage2", loading: "loadingStage2", title: "loadTitle2", sub: "loadSub2" });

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
