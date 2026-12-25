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

VALID_RATIOS = ["adaptive", "16:9", "9:16", "1:1", "4:3", "3:4"]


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


def _delete_job_files(job):
    for rel in job.get("local_videos") or []:
        name = rel.rsplit("/", 1)[-1]
        fpath = BASE_DIR / name
        try:
            if fpath.is_file():
                fpath.unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# WORKER
# ---------------------------------------------------------------------------
def run_generation_job(job_id, prompt, resolution, duration, ratio, use_proxy, start_file_data, end_file_data):
    try:
        kling3IO.PROXY_MODE = bool(use_proxy)
        update_job(job_id, status="running", step="auth", step_label="Hesap & OTP alınıyor")
        append_log(job_id, f"Proxy Mode: {'AÇIK (socks5h -rotate)' if use_proxy else 'KAPALI'}")
        append_log(job_id, f"Parametreler: {resolution} | {duration}sn | {ratio}")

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
# ===== İKON SİSTEMİ — TEK KAYNAK, TEK GEOMETRİ ============================
# ---------------------------------------------------------------------------
ICON_VIEW = 1024
ICON_RADIUS = 232

ICON_BG_TOP = "#1b1b22"
ICON_BG_BOT = "#0a0a0e"
ICON_AC_A = "#ff8a5b"
ICON_AC_B = "#ffc46b"
ICON_AC_C = "#ff5e7e"

ICON_STROKE = 92
ICON_PAD = 0.80
ICON_APERTURE_R = 296


def _icon_geometry(scale):
    c = ICON_VIEW / 2.0

    def tx(x):
        return c + (x - c) * scale

    def ty(y):
        return c + (y - c) * scale

    spine_x = tx(384.0)
    joint_x = tx(500.0)
    arm_x = tx(672.0)
    top_y = ty(300.0)
    mid_y = ty(512.0)
    bot_y = ty(724.0)

    return {
        "spine": ((spine_x, top_y), (spine_x, bot_y)),
        "arm_up": ((joint_x, mid_y), (arm_x, top_y)),
        "arm_down": ((joint_x, mid_y), (arm_x, bot_y)),
        "aperture_c": (c, c),
        "aperture_r": tx(c + ICON_APERTURE_R) - c,
    }


def _icon_defs(bleed=False):
    r = 0 if bleed else ICON_RADIUS
    return f"""
  <defs>
    <linearGradient id="kbg" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="{ICON_BG_TOP}"/>
      <stop offset="1" stop-color="{ICON_BG_BOT}"/>
    </linearGradient>
    <linearGradient id="kfg" x1="0" y1="1" x2="1" y2="0">
      <stop offset="0" stop-color="{ICON_AC_A}"/>
      <stop offset="0.52" stop-color="{ICON_AC_B}"/>
      <stop offset="1" stop-color="{ICON_AC_C}"/>
    </linearGradient>
    <linearGradient id="kring" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#ffffff" stop-opacity="0.16"/>
      <stop offset="1" stop-color="#ffffff" stop-opacity="0.02"/>
    </linearGradient>
  </defs>
  <rect x="0" y="0" width="{ICON_VIEW}" height="{ICON_VIEW}" rx="{r}" ry="{r}" fill="url(#kbg)"/>"""


def _icon_glyph_svg(scale):
    g = _icon_geometry(scale)
    w = ICON_STROKE
    cap = w / 2.0
    parts = []

    cx, cy = g["aperture_c"]
    parts.append(
        f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{g["aperture_r"]:.1f}" '
        f'fill="none" stroke="url(#kring)" stroke-width="20"/>'
    )

    for name in ("spine", "arm_up", "arm_down"):
        (x1, y1), (x2, y2) = g[name]
        dx, dy = x2 - x1, y2 - y1
        ln = (dx * dx + dy * dy) ** 0.5 or 1.0
        ux, uy = dx / ln, dy / ln
        sx, sy = x1 + ux * cap, y1 + uy * cap
        ex, ey = x2 - ux * cap, y2 - uy * cap
        parts.append(
            f'<path d="M{sx:.1f} {sy:.1f} L{ex:.1f} {ey:.1f}" stroke="url(#kfg)" '
            f'stroke-width="{w}" stroke-linecap="round" fill="none"/>'
        )

    jx, jy = g["arm_up"][0]
    parts.append(
        f'<circle cx="{jx:.1f}" cy="{jy:.1f}" r="{cap:.1f}" fill="url(#kfg)"/>'
    )
    return "\n  ".join(parts)


def icon_svg(variant="standard"):
    scale = ICON_PAD
    bleed = variant == "maskable"
    bg_top, bg_bot = ICON_BG_TOP, ICON_BG_BOT
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {ICON_VIEW} {ICON_VIEW}" '
        f'width="{ICON_VIEW}" height="{ICON_VIEW}" shape-rendering="geometricPrecision">'
        f"{_icon_defs(bleed)}\n  {_icon_glyph_svg(scale)}\n</svg>"
    )


def icon_svg_data_uri(variant="standard", theme="dark"):
    from urllib.parse import quote

    return "data:image/svg+xml," + quote(icon_svg(variant), safe="")


_PNG_CACHE = {}
_PNG_LOCK = threading.Lock()


def _hex_rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def render_icon_png(size=192, variant="standard", rounded=True, theme="dark"):
    key = (size, variant, rounded, theme)
    with _PNG_LOCK:
        if key in _PNG_CACHE:
            return _PNG_CACHE[key]

    try:
        from io import BytesIO

        from PIL import Image, ImageDraw

        S = size * 4
        img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)

        top = _hex_rgb(ICON_BG_TOP)
        bot = _hex_rgb(ICON_BG_BOT)
        for y in range(S):
            t = y / max(S - 1, 1)
            col = tuple(int(top[i] + (bot[i] - top[i]) * t) for i in range(3))
            d.line([(0, y), (S, y)], fill=col + (255,))

        radius = 0 if (not rounded or variant == "maskable") else int(S * (ICON_RADIUS / ICON_VIEW))
        if radius > 0:
            mask = Image.new("L", (S, S), 0)
            ImageDraw.Draw(mask).rounded_rectangle([0, 0, S - 1, S - 1], radius=radius, fill=255)
            img.putalpha(mask)

        g = _icon_geometry(ICON_PAD)

        def px(x):
            return x / ICON_VIEW * S

        def py(y):
            return y / ICON_VIEW * S

        acx, acy = g["aperture_c"]
        ar = g["aperture_r"]
        ring_col = (255, 255, 255, 26)
        d.ellipse(
            [px(acx - ar), py(acy - ar), px(acx + ar), py(acy + ar)],
            outline=ring_col, width=max(1, int(20 / ICON_VIEW * S)),
        )

        w = max(1, int(ICON_STROKE / ICON_VIEW * S))
        cap = w / 2.0
        fg_a = _hex_rgb(ICON_AC_A)
        fg_m = _hex_rgb(ICON_AC_B)
        fg_c = _hex_rgb(ICON_AC_C)

        def blend(t):
            if t < 0.52:
                u = t / 0.52
                return tuple(int(fg_a[i] + (fg_m[i] - fg_a[i]) * u) for i in range(3)) + (255,)
            u = (t - 0.52) / 0.48
            return tuple(int(fg_m[i] + (fg_c[i] - fg_m[i]) * u) for i in range(3)) + (255,)

        def seg(p1, p2):
            x1, y1 = px(p1[0]), py(p1[1])
            x2, y2 = px(p2[0]), py(p2[1])
            dx, dy = x2 - x1, y2 - y1
            ln = (dx * dx + dy * dy) ** 0.5 or 1.0
            ux, uy = dx / ln, dy / ln
            sx, sy = x1 + ux * cap, y1 + uy * cap
            ex, ey = x2 - ux * cap, y2 - uy * cap
            steps = 72
            for i in range(steps):
                t0, t1 = i / steps, (i + 1) / steps
                mx0, my0 = sx + (ex - sx) * t0, sy + (ey - sy) * t0
                mx1, my1 = sx + (ex - sx) * t1, sy + (ey - sy) * t1
                d.line([(mx0, my0), (mx1, my1)], fill=blend(t0), width=w)
            d.ellipse([sx - cap, sy - cap, sx + cap, sy + cap], fill=blend(0))
            d.ellipse([ex - cap, ey - cap, ex + cap, ey + cap], fill=blend(1))

        seg(*g["spine"])
        seg(*g["arm_up"])
        seg(*g["arm_down"])

        jx, jy = g["arm_up"][0]
        d.ellipse([px(jx) - cap, py(jy) - cap, px(jx) + cap, py(jy) + cap], fill=blend(0))

        out = img.resize((size, size), Image.LANCZOS)
        buf = BytesIO()
        out.save(buf, format="PNG", optimize=True)
        data = buf.getvalue()

        with _PNG_LOCK:
            _PNG_CACHE[key] = data
        return data
    except Exception:
        with _PNG_LOCK:
            _PNG_CACHE[key] = None
        return None


MANIFEST = {
    "id": "/",
    "name": "Kling 3",
    "short_name": "K3",
    "description": "Kling 3 Video Studio",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "display_override": ["standalone", "minimal-ui"],
    "background_color": "#0e0e12",
    "theme_color": "#0e0e12",
    "orientation": "any",
    "icons": [
        {"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        {"src": "/icon-maskable.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "maskable"},
        {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        {"src": "/apple-touch-icon.png", "sizes": "180x180", "type": "image/png", "purpose": "any"},
    ],
}


# ---------------------------------------------------------------------------
# ROUTES — İKONLAR
# ---------------------------------------------------------------------------
def _svg_response(svg, cache="public, max-age=86400"):
    return Response(svg, mimetype="image/svg+xml", headers={"Cache-Control": cache})


def _png_or_svg(size, variant, rounded, fallback_svg, theme="dark"):
    png = render_icon_png(size, variant, rounded, theme)
    if png:
        return Response(png, mimetype="image/png", headers={"Cache-Control": "public, max-age=86400"})
    return _svg_response(fallback_svg)


@app.route("/icon.svg")
def app_icon_svg():
    return _svg_response(icon_svg("standard"))


@app.route("/icon-maskable.svg")
def app_icon_maskable_svg():
    return _svg_response(icon_svg("maskable"))


@app.route("/icon-tight.svg")
def app_icon_tight_svg():
    return _svg_response(icon_svg("standard"))


@app.route("/favicon.svg")
def favicon_svg():
    return _svg_response(icon_svg("standard"))


@app.route("/favicon.ico")
def favicon():
    try:
        from io import BytesIO

        from PIL import Image

        sizes = [16, 32, 48]
        images = []
        for s in sizes:
            data = render_icon_png(s, "standard", rounded=True)
            if data:
                images.append(Image.open(BytesIO(data)).convert("RGBA"))
        if images:
            buf = BytesIO()
            images[0].save(buf, format="ICO", sizes=[(s, s) for s in sizes], append_images=images[1:])
            return Response(buf.getvalue(), mimetype="image/x-icon",
                            headers={"Cache-Control": "public, max-age=86400"})
    except Exception:
        pass
    return _svg_response(icon_svg("standard"))


@app.route("/favicon-32.png")
def favicon_32():
    return _png_or_svg(32, "standard", True, icon_svg("standard"))


@app.route("/apple-touch-icon.png")
@app.route("/apple-touch-icon-precomposed.png")
def apple_touch_icon():
    return _png_or_svg(180, "standard", False, icon_svg("standard"))


@app.route("/icon-192.png")
def icon_192():
    return _png_or_svg(192, "standard", True, icon_svg("standard"))


@app.route("/icon-512.png")
def icon_512():
    return _png_or_svg(512, "standard", True, icon_svg("standard"))


@app.route("/icon-maskable-192.png")
def icon_maskable_192():
    return _png_or_svg(192, "maskable", False, icon_svg("maskable"))


@app.route("/icon-maskable-512.png")
def icon_maskable_512():
    return _png_or_svg(512, "maskable", False, icon_svg("maskable"))


@app.route("/manifest.webmanifest")
def manifest():
    return Response(json.dumps(MANIFEST), mimetype="application/manifest+json")


# ---------------------------------------------------------------------------
# ROUTES — UYGULAMA
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template_string(
        HTML_PAGE,
        proxy_default=kling3IO.PROXY_MODE,
        ICON_STD_DATA_URI=icon_svg_data_uri("standard"),
        ICON_LIGHT_DATA_URI=icon_svg_data_uri("standard", "light"),
    )


@app.route("/api/generate", methods=["POST"])
def api_generate():
    prompt = (request.form.get("prompt") or "hello").strip()
    resolution = request.form.get("resolution", "480P")
    try:
        duration = int(request.form.get("duration", 6))
    except ValueError:
        duration = 6

    ratio = request.form.get("ratio", "adaptive")
    if ratio not in VALID_RATIOS:
        ratio = "adaptive"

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
# ARAYÜZ
# ---------------------------------------------------------------------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="dark">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, maximum-scale=5" />
<meta name="theme-color" content="#0e0e12" />
<meta name="color-scheme" content="dark light" />
<title>Kling 3</title>

<link rel="icon" type="image/svg+xml" href="/favicon.svg" />
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png" />
<link rel="shortcut icon" href="/favicon.ico" />
<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png" />
<link rel="apple-touch-icon-precomposed" href="/apple-touch-icon-precomposed.png" />
<link rel="mask-icon" href="/favicon.svg" color="#ff8a5b" />
<link rel="manifest" href="/manifest.webmanifest" />

<meta name="apple-mobile-web-app-capable" content="yes" />
<meta name="mobile-web-app-capable" content="yes" />
<meta name="apple-mobile-web-app-title" content="Kling 3" />
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />

<script>
try {
  var t = localStorage.getItem('k3t');
  if (!t) t = matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', t);
  var m = document.querySelector('meta[name="theme-color"]');
  if (m) m.setAttribute('content', t === 'light' ? '#f2f3f7' : '#0e0e12');
} catch (e) {}
</script>

<style>
  /* ===================================================================
     TASARIM TOKENLARI
     =================================================================== */
  :root, html[data-theme="dark"] {
    color-scheme: dark;

    --bg:        #0e0e12;
    --bg-2:      #17171d;
    --bg-3:      #1f1f27;
    --bg-glass:  rgba(23, 23, 29, 0.74);
    --bg-hover:  #23232c;

    --ln:        rgba(255, 255, 255, 0.07);
    --ln-2:      rgba(255, 255, 255, 0.16);

    --tx:        #f5f5f7;
    --tx-2:      #a1a1ad;
    --tx-3:      #6f6f7e;
    --tx-inv:    #0e0e12;

    --ac:        #ff8a5b;
    --ac-2:      #ffc46b;
    --ac-ink:    #1a0f08;
    --ac-soft:   rgba(255, 138, 91, 0.16);

    --ok:        #34d399;
    --ok-soft:   rgba(52, 211, 153, 0.16);
    --err:       #ff6b6b;
    --err-soft:  rgba(255, 107, 107, 0.16);

    --stage:     #08080b;
    --stage-vid: #000000;
    --stage-tx:  #fafafa;
    --stage-tx2: rgba(250, 250, 250, 0.58);
    --stage-ln:  rgba(255, 255, 255, 0.10);
    --stage-ctl: rgba(11, 11, 13, 0.78);
    --stage-veil: rgba(6, 6, 9, 0.62);
    --stage-ic:  rgba(255, 255, 255, 0.06);
    --stage-icb: rgba(255, 255, 255, 0.10);
    --stage-ict: rgba(255, 255, 255, 0.44);
    --stage-ring: rgba(255, 255, 255, 0.12);

    --shadow:    0 10px 34px rgba(0, 0, 0, 0.30);
    --shadow-lg: 0 18px 50px rgba(0, 0, 0, 0.42);
    --glow:      0 18px 50px rgba(255, 138, 91, 0.30);

    --sb: env(safe-area-inset-bottom, 0px);
    --st: env(safe-area-inset-top, 0px);
    --sl: env(safe-area-inset-left, 0px);
    --sr: env(safe-area-inset-right, 0px);
    --gut: clamp(12px, 3.6vw, 20px);
    --r-card: clamp(18px, 4.2vw, 24px);
    --r-in:   clamp(13px, 3.4vw, 17px);
    --tap: 44px;

    --sans: -apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Inter', 'Segoe UI', Roboto, system-ui, sans-serif;
    --mono: ui-monospace, 'SF Mono', 'JetBrains Mono', Menlo, monospace;
  }

  html[data-theme="light"] {
    color-scheme: light;

    --bg:        #f2f3f7;
    --bg-2:      #ffffff;
    --bg-3:      #eaecf2;
    --bg-glass:  rgba(255, 255, 255, 0.80);
    --bg-hover:  #eef0f6;

    --ln:        rgba(12, 14, 26, 0.09);
    --ln-2:      rgba(12, 14, 26, 0.18);

    --tx:        #0c0c14;
    --tx-2:      #565666;
    --tx-3:      #8c8c9c;
    --tx-inv:    #ffffff;

    --ac:        #f4692f;
    --ac-2:      #f7a53d;
    --ac-ink:    #ffffff;
    --ac-soft:   rgba(244, 105, 47, 0.12);

    --ok:        #0f9d58;
    --ok-soft:   rgba(15, 157, 88, 0.13);
    --err:       #e5484d;
    --err-soft:  rgba(229, 72, 77, 0.13);

    --stage:     #dfe1ea;
    --stage-vid: #f7f8fb;
    --stage-tx:  #14141c;
    --stage-tx2: rgba(20, 20, 28, 0.62);
    --stage-ln:  rgba(12, 14, 26, 0.14);
    --stage-ctl: rgba(255, 255, 255, 0.86);
    --stage-veil: rgba(226, 228, 237, 0.72);
    --stage-ic:  rgba(12, 14, 26, 0.05);
    --stage-icb: rgba(12, 14, 26, 0.10);
    --stage-ict: rgba(12, 14, 26, 0.48);
    --stage-ring: rgba(12, 14, 26, 0.14);

    --shadow:    0 8px 26px rgba(16, 24, 40, 0.08);
    --shadow-lg: 0 16px 44px rgba(16, 24, 40, 0.14);
    --glow:      0 16px 40px rgba(244, 105, 47, 0.24);
  }

  *, *::before, *::after { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  html { -webkit-text-size-adjust: 100%; }

  /* ---------- SAYFA KAYDIRMA (mobil uyumlu) ---------- */
  html, body {
    margin: 0; padding: 0;
    width: 100%; max-width: 100%;
  }

  html {
    height: 100%;
    overflow-x: hidden;
    overflow-y: auto;
    scroll-behavior: smooth;
    -webkit-overflow-scrolling: touch;
  }

  body {
    min-height: 100%;
    min-height: 100dvh;
    background-color: var(--bg);
    color: var(--tx);
    font-family: var(--sans);
    font-size: clamp(13.5px, 3.6vw, 16px);
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
    overflow-x: hidden;
    overflow-y: visible;
    overscroll-behavior-y: auto;
    touch-action: pan-y;
    background-image:
      radial-gradient(60vw 60vw at 8% -10%, color-mix(in srgb, var(--ac) 14%, transparent), transparent 70%),
      radial-gradient(50vw 50vw at 100% 0%, color-mix(in srgb, var(--ac-2) 10%, transparent), transparent 72%);
    background-repeat: no-repeat;
    background-attachment: scroll;
    transition: background-color .28s ease, color .28s ease;
    -webkit-overflow-scrolling: touch;
  }
  body * { min-width: 0; max-width: 100%; }

  button, input, textarea, select { font: inherit; color: inherit; }
  button { touch-action: manipulation; cursor: pointer; }
  a { color: inherit; text-decoration: none; }
  img, video, svg { display: block; max-width: 100%; }
  ::selection { background: var(--ac); color: var(--ac-ink); }
  ::-webkit-scrollbar { width: 0; height: 0; }

  .brand b, .jp, .jm, .smsg .h, .smsg .p, .logs, .tg, .empty .h, .empty .p {
    overflow-wrap: anywhere;
    word-break: break-word;
  }

  .app {
    min-height: 100dvh;
    width: 100%;
    display: flex;
    flex-direction: column;
    padding-left: var(--sl);
    padding-right: var(--sr);
  }

  /* ---------- HEADER ---------- */
  .bar {
    position: sticky; top: 0; z-index: 50;
    padding-top: var(--st);
    background: var(--bg-glass);
    backdrop-filter: saturate(180%) blur(26px);
    -webkit-backdrop-filter: saturate(180%) blur(26px);
    border-bottom: 1px solid var(--ln);
    transition: background-color .28s ease, border-color .28s ease;
  }
  .bar-in {
    width: 100%; max-width: 1180px;
    margin: 0 auto;
    display: flex; align-items: center; gap: 8px;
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
  .brand { display: flex; flex-direction: column; flex: 1 1 auto; min-width: 0; }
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
  .bar-right { display: flex; align-items: center; gap: 8px; flex: 0 0 auto; }

  .pill {
    display: inline-flex; align-items: center; gap: 6px;
    height: 34px; padding: 0 11px;
    border-radius: 11px;
    background: var(--bg-2);
    border: 1px solid var(--ln);
    font-family: var(--mono);
    font-size: clamp(10.5px, 2.9vw, 12px);
    font-weight: 500;
    color: var(--tx-2);
    max-width: 44vw;
    transition: background-color .28s ease, border-color .28s ease, color .28s ease;
  }
  .pill b { color: var(--tx); font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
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
    transition: transform .14s cubic-bezier(.3,1.3,.5,1), color .16s ease,
                border-color .16s ease, background-color .28s ease;
  }
  .btn-i svg { width: 18px; height: 18px; }
  .btn-i:active { transform: scale(.9); }
  @media (hover: hover) {
    .btn-i:hover { color: var(--tx); border-color: var(--ln-2); background: var(--bg-hover); }
    .btn-i.bad:hover { color: var(--err); border-color: var(--err); background: var(--err-soft); }
    .btn-i.good:hover { color: var(--ac); border-color: var(--ac); background: var(--ac-soft); }
  }

  #themeBtn .i-sun { display: block; }
  #themeBtn .i-moon { display: none; }
  html[data-theme="light"] #themeBtn .i-sun { display: none; }
  html[data-theme="light"] #themeBtn .i-moon { display: block; }

  .rail { display: none; }
  @media (min-width: 760px) {
    .rail {
      display: flex; align-items: center; gap: 4px;
      margin-left: 10px; padding: 4px;
      border-radius: 15px;
      background: var(--bg-2);
      border: 1px solid var(--ln);
      flex: 0 0 auto;
      transition: background-color .28s ease, border-color .28s ease;
    }
    .rail button {
      position: relative;
      width: 44px; height: 36px;
      display: grid; place-items: center;
      border: 0; border-radius: 11px;
      background: transparent; color: var(--tx-3);
      transition: background-color .18s ease, color .18s ease;
    }
    .rail button svg { width: 18px; height: 18px; }
    .rail button:hover { color: var(--tx-2); background: var(--bg-hover); }
    .rail button.on { background: var(--tx); color: var(--tx-inv); }
    .rail button .n {
      position: absolute; top: 2px; right: 4px;
      min-width: 15px; height: 15px; padding: 0 4px;
      border-radius: 99px;
      background: var(--ac); color: var(--ac-ink);
      font: 700 9px/15px var(--mono); text-align: center;
    }
  }

  .wrap {
    flex: 1 1 auto;
    width: 100%; max-width: 1180px;
    margin: 0 auto;
    padding: var(--gut);
    padding-bottom: calc(96px + var(--sb));
    min-width: 0;
  }
  @media (min-width: 760px) { .wrap { padding-bottom: 36px; } }

  .view { display: none; }
  .view.on { display: block; animation: enter .26s cubic-bezier(.2,.8,.3,1); }
  @keyframes enter { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: none; } }

  .card {
    background: var(--bg-2);
    border: 1px solid var(--ln);
    border-radius: var(--r-card);
    overflow: hidden;
    box-shadow: var(--shadow);
    width: 100%;
    transition: background-color .28s ease, border-color .28s ease, box-shadow .28s ease;
  }
  .row {
    padding: clamp(13px, 3.6vw, 16px);
    border-bottom: 1px solid var(--ln);
    width: 100%;
    transition: border-color .28s ease;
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
    color: var(--tx);
    font-size: 16px;
    line-height: 1.58;
    outline: none;
    transition: border-color .18s ease, box-shadow .18s ease, background-color .28s ease, color .28s ease;
  }
  @media (max-width: 380px) { textarea { font-size: 15px; } }
  textarea::placeholder { color: var(--tx-3); }
  textarea:focus {
    border-color: var(--ac);
    background: var(--bg-2);
    box-shadow: 0 0 0 3px var(--ac-soft);
  }
  .ta-n {
    position: absolute; right: 12px; bottom: 8px;
    font-family: var(--mono);
    font-size: 10.5px;
    color: var(--tx-3);
    pointer-events: none;
  }

  /* ---------- SEGMENTED ---------- */
  .seg {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 4px;
    padding: 4px;
    border-radius: var(--r-in);
    background: var(--bg-3);
    width: 100%;
    transition: background-color .28s ease;
  }
  .seg button {
    width: 100%; min-width: 0;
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
    transition: background-color .2s ease, color .2s ease, transform .12s ease, box-shadow .2s ease;
  }
  .seg button:active { transform: scale(.96); }
  .seg button.on { background: var(--bg-2); color: var(--tx); box-shadow: var(--shadow); }
  @media (hover: hover) { .seg button:hover:not(.on) { color: var(--tx); } }
  @media (max-width: 340px) { .seg button { font-size: 11.5px; padding: 6px 2px; } }

  /* ---------- ORAN IZGARASI ---------- */
  .ratio-grid {
    display: grid;
    grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: clamp(6px, 2vw, 8px);
    width: 100%;
  }
  @media (min-width: 560px) {
    .ratio-grid { grid-template-columns: repeat(6, minmax(0, 1fr)); }
  }
  .ratio-btn {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 7px;
    padding: 10px 4px 9px;
    min-height: 62px;
    border-radius: var(--r-in);
    border: 1px solid var(--ln);
    background: var(--bg-3);
    color: var(--tx-2);
    font-family: var(--mono);
    font-size: clamp(9.5px, 2.6vw, 11px);
    font-weight: 600;
    letter-spacing: 0.02em;
    line-height: 1;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    transition: border-color .16s ease, background-color .2s ease, color .2s ease, transform .12s ease;
  }
  .ratio-btn:active { transform: scale(.96); }
  .ratio-btn.on {
    border-color: var(--ac);
    background: var(--ac-soft);
    color: var(--ac);
  }
  @media (hover: hover) {
    .ratio-btn:hover:not(.on) {
      color: var(--tx);
      border-color: var(--ln-2);
      background: var(--bg-hover);
    }
  }
  .ratio-btn .box {
    width: auto;
    height: 22px;
    aspect-ratio: 1 / 1;
    border-radius: 3px;
    border: 1.5px solid currentColor;
    opacity: .75;
    flex: 0 0 auto;
  }
  .ratio-btn.on .box { opacity: 1; }

  .dur { display: flex; align-items: center; gap: clamp(10px, 3vw, 15px); width: 100%; }
  .dur b {
    flex: 0 0 auto;
    min-width: clamp(44px, 12vw, 54px);
    font-size: clamp(24px, 8vw, 34px);
    font-weight: 700;
    letter-spacing: -0.045em;
    font-variant-numeric: tabular-nums;
    line-height: 1;
    white-space: nowrap;
    color: var(--tx);
  }
  .dur b i {
    font-family: var(--mono); font-style: normal;
    font-size: clamp(10px, 2.8vw, 12px);
    font-weight: 500;
    color: var(--tx-3);
    margin-left: 1px;
  }
  input[type=range] {
    -webkit-appearance: none; appearance: none;
    flex: 1 1 auto;
    width: 100%; min-width: 0;
    height: 34px;
    background: transparent;
    outline: none;
    touch-action: pan-y;
    margin: 0;
  }
  input[type=range]::-webkit-slider-runnable-track {
    height: 4px; border-radius: 99px;
    background: linear-gradient(90deg, var(--ac) var(--p, 30%), var(--ln-2) var(--p, 30%));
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

  /* ---------- DROPS ---------- */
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
    display: grid; place-items: center;
    cursor: pointer;
    transition: border-color .18s ease, background-color .28s ease, transform .12s ease;
  }
  .drop:active { transform: scale(.98); }
  .drop.over { border-color: var(--ac); background: var(--ac-soft); }
  @media (hover: hover) {
    .drop:hover { border-color: var(--ac); background: var(--ac-soft); }
    .drop:hover .plus { color: var(--ac); border-color: var(--ac); background: var(--bg-2); }
  }
  .drop.over .plus { color: var(--ac); border-color: var(--ac); background: var(--bg-2); }
  .drop input { display: none; }
  .drop .plus {
    width: clamp(34px, 10vw, 38px);
    height: clamp(34px, 10vw, 38px);
    border-radius: 34%;
    display: grid; place-items: center;
    background: var(--bg-2);
    color: var(--tx-3);
    border: 1px solid var(--ln);
    transition: color .18s ease, border-color .18s ease, background-color .28s ease;
  }
  .drop .plus svg { width: 18px; height: 18px; }
  .drop img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
  .drop .cap {
    position: absolute; left: 8px; bottom: 7px; z-index: 3;
    padding: 3px 7px;
    border-radius: 7px;
    background: var(--stage-ctl);
    color: var(--stage-tx);
    font-family: var(--mono);
    font-size: clamp(8.5px, 2.4vw, 9.5px);
    letter-spacing: .05em;
    backdrop-filter: blur(8px);
    max-width: calc(100% - 16px);
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    transition: background-color .28s ease, color .28s ease;
  }
  .drop .x {
    position: absolute; top: 6px; right: 6px; z-index: 4;
    width: 28px; height: 28px;
    border-radius: 50%;
    display: grid; place-items: center;
    border: 0;
    background: var(--stage-ctl);
    color: var(--stage-tx);
    backdrop-filter: blur(8px);
    transition: background-color .28s ease, color .28s ease;
  }
  .drop .x svg { width: 13px; height: 13px; }

  .sw-row {
    display: flex; align-items: center; justify-content: space-between;
    gap: clamp(10px, 3vw, 14px);
    width: 100%;
  }
  .sw-row .lb { display: flex; align-items: center; gap: 10px; color: var(--tx-2); flex: 1 1 auto; min-width: 0; }
  .sw-row .lb > svg { width: 19px; height: 19px; color: var(--tx-3); flex: 0 0 auto; }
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
    color: var(--tx-3); font-weight: 400;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .sw { position: relative; width: 50px; height: 30px; flex: 0 0 auto; }
  .sw input { opacity: 0; width: 0; height: 0; position: absolute; }
  .sw i {
    position: absolute; inset: 0;
    border-radius: 99px;
    background: var(--ln-2);
    cursor: pointer;
    transition: background-color .22s ease;
  }
  .sw i::after {
    content: "";
    position: absolute; top: 3px; left: 3px;
    width: 24px; height: 24px;
    border-radius: 50%;
    background: #fff;
    box-shadow: 0 1px 4px rgba(0, 0, 0, .35);
    transition: transform .22s cubic-bezier(.3,1.35,.55,1);
  }
  .sw input:checked + i { background: linear-gradient(135deg, var(--ac), var(--ac-2)); }
  .sw input:checked + i::after { transform: translateX(20px); }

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
  @media (hover: hover) { .cta:hover:not(:disabled) { transform: translateY(-2px); } }
  .cta:active:not(:disabled) { transform: scale(.98); }

  .cols {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: clamp(12px, 3.2vw, 20px);
    align-items: start;
    width: 100%;
  }
  @media (min-width: 860px) { .cols { grid-template-columns: minmax(0, 1fr) minmax(340px, 400px); } }
  .stack {
    display: flex; flex-direction: column;
    gap: clamp(12px, 3vw, 14px);
    min-width: 0; width: 100%;
  }

  /* ===================================================================
     SAHNE / MEDIA PLAYER
     =================================================================== */
  .screen {
    position: relative;
    overflow: hidden;
    border-radius: var(--r-card);
    background: var(--stage);
    border: 1px solid var(--stage-ln);
    box-shadow: var(--shadow);
    width: 100%;
    aspect-ratio: 16 / 10;
    min-height: 0;
    isolation: isolate;
    transition: background-color .28s ease, border-color .28s ease, box-shadow .28s ease;
  }
  @media (min-width: 860px) { .screen { aspect-ratio: 4 / 3; } }

  .screen .stage-media {
    position: absolute;
    inset: 0;
    z-index: 1;
    width: 100%;
    height: 100%;
    display: none;
    background: var(--stage-vid);
    transition: background-color .28s ease;
  }
  .screen.has-media .stage-media { display: block; }

  .screen video {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: contain;
    background: var(--stage-vid);
    display: block;
    transition: background-color .28s ease;
  }

  .screen .smsg#stageIdle {
    position: absolute;
    inset: 0;
    z-index: 2;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    padding: clamp(16px, 4vw, 22px);
    pointer-events: none;
  }
  .screen.has-media .smsg#stageIdle { display: none; }

  .screen .overlay {
    position: absolute;
    inset: 0;
    z-index: 3;
    display: none;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    text-align: center;
    padding: clamp(16px, 4vw, 22px);
    background: var(--stage-veil);
    backdrop-filter: blur(10px) saturate(120%);
    -webkit-backdrop-filter: blur(10px) saturate(120%);
    color: var(--stage-tx);
    transition: background-color .28s ease, color .28s ease;
  }
  .screen.working .overlay { display: flex; }

  .ring {
    width: 44px; height: 44px; margin: 0 auto 14px;
    border-radius: 50%;
    border: 3px solid var(--stage-ring);
    border-top-color: var(--ac);
    animation: spin .8s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  .smsg {
    text-align: center;
    max-width: 100%;
    width: 100%;
    color: var(--stage-tx);
  }
  .smsg .h {
    font-size: clamp(14px, 3.9vw, 16px);
    font-weight: 700;
    color: var(--stage-tx);
    letter-spacing: -0.02em;
    padding: 0 4px;
  }
  .smsg .p {
    font-size: clamp(11.5px, 3.1vw, 12px);
    color: var(--stage-tx2);
    margin-top: 4px;
    padding: 0 4px;
  }
  .idle {
    width: clamp(50px, 14vw, 58px);
    height: clamp(50px, 14vw, 58px);
    margin: 0 auto 14px;
    border-radius: 32%;
    display: grid; place-items: center;
    background: var(--stage-ic);
    border: 1px solid var(--stage-icb);
    color: var(--stage-ict);
    transition: background-color .28s ease, border-color .28s ease, color .28s ease;
  }
  .idle svg { width: 24px; height: 24px; }

  .track { display: flex; gap: 6px; width: 100%; }
  .track i {
    flex: 1 1 0; min-width: 0; height: 3px;
    border-radius: 99px;
    background: var(--ln);
    transition: background-color .35s ease;
  }
  .track i.ok { background: var(--ac); }
  .track i.on {
    background: linear-gradient(90deg, var(--ac), var(--ac-2));
    animation: blink 1.1s ease-in-out infinite;
  }

  /* ---------- LİSTELER + LOG KUTUSU ---------- */
  .jlist {
    display: flex; flex-direction: column;
    gap: clamp(9px, 2.6vw, 10px);
    width: 100%;
    touch-action: pan-y;
    -webkit-overflow-scrolling: touch;
  }
  .ggrid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: clamp(10px, 2.8vw, 12px);
    width: 100%;
    touch-action: pan-y;
    -webkit-overflow-scrolling: touch;
  }
  @media (min-width: 520px) { .ggrid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
  @media (min-width: 980px) { .ggrid { grid-template-columns: repeat(3, minmax(0, 1fr)); } }

  .jcard {
    display: flex; align-items: center;
    gap: clamp(9px, 2.8vw, 11px);
    padding: clamp(11px, 3.2vw, 13px);
    border-radius: clamp(15px, 4vw, 18px);
    border: 1px solid var(--ln);
    background: var(--bg-2);
    width: 100%; min-width: 0;
    transition: border-color .16s ease, background-color .28s ease, transform .12s ease;
  }
  .jcard:active { transform: scale(.99); }
  .jcard.on { border-color: var(--ac); background: color-mix(in srgb, var(--ac) 8%, var(--bg-2)); }
  .jmain { flex: 1 1 auto; min-width: 0; }
  .jtagrow {
    display: flex; align-items: center; gap: 5px;
    margin-bottom: 5px;
    flex-wrap: wrap; min-width: 0;
  }
  .jp {
    font-size: clamp(12.5px, 3.5vw, 13.5px);
    font-weight: 500;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    min-width: 0;
    color: var(--tx);
  }
  .jm {
    font-family: var(--mono);
    font-size: clamp(10px, 2.8vw, 10.5px);
    color: var(--tx-3);
    margin-top: 4px;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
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
    white-space: nowrap; flex: 0 0 auto;
    max-width: 100%; overflow: hidden; text-overflow: ellipsis;
    transition: background-color .28s ease, color .28s ease;
  }
  .tg.running { background: var(--ac-soft); color: var(--ac); }
  .tg.completed { background: var(--ok-soft); color: var(--ok); }
  .tg.failed { background: var(--err-soft); color: var(--err); }

  .sq {
    width: 42px; height: 42px;
    flex: 0 0 auto;
    display: grid; place-items: center;
    border-radius: 12px;
    border: 1px solid var(--ln);
    background: var(--bg-2);
    color: var(--tx-3);
    transition: color .16s ease, border-color .16s ease, background-color .28s ease;
  }
  .sq svg { width: 16px; height: 16px; }
  @media (hover: hover) {
    .sq:hover { color: var(--tx); border-color: var(--ln-2); background: var(--bg-hover); }
    .sq.bad:hover { color: var(--err); border-color: var(--err); background: var(--err-soft); }
    .sq.good:hover { color: var(--ac); border-color: var(--ac); background: var(--ac-soft); }
  }
  .sq:active { transform: scale(.94); }
  .sq[disabled] { opacity: .35; cursor: not-allowed; }

  .logs {
    max-height: clamp(160px, 30vh, 240px);
    overflow-y: auto; overflow-x: hidden;
    padding: 12px 13px;
    border-radius: var(--r-in);
    border: 1px solid var(--ln);
    background: var(--bg-3);
    font-family: var(--mono);
    font-size: clamp(10.5px, 2.9vw, 11px);
    line-height: 1.72;
    color: var(--tx-2);
    overflow-wrap: anywhere;
    -webkit-overflow-scrolling: touch;
    overscroll-behavior: contain;
    touch-action: pan-y;
    scroll-padding-block: 8px;
    transition: background-color .28s ease, border-color .28s ease, color .28s ease;
  }
  .logs .e { color: var(--err); }
  .logs .ok { color: var(--ok); }

  .gcard {
    background: var(--bg-2);
    border: 1px solid var(--ln);
    border-radius: var(--r-card);
    overflow: hidden;
    width: 100%; min-width: 0;
    box-shadow: var(--shadow);
    transition: background-color .28s ease, border-color .28s ease;
  }
  .gvid-wrap {
    position: relative;
    width: 100%;
    aspect-ratio: 16 / 9;
    background: var(--stage);
    transition: background-color .28s ease;
  }
  .gvid-wrap video {
    position: absolute;
    inset: 0;
    width: 100%; height: 100%;
    object-fit: contain;
    background: var(--stage-vid);
    display: block;
    transition: background-color .28s ease;
  }
  .gbody {
    padding: clamp(11px, 3vw, 13px);
    display: flex; flex-direction: column; gap: 10px;
    min-width: 0;
  }
  .gbody .sq { width: 100%; height: 42px; border-radius: 12px; }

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
    transition: background-color .28s ease, border-color .28s ease;
  }
  .empty .ic svg { width: 24px; height: 24px; }
  .empty .h { font-size: clamp(14px, 3.9vw, 15px); font-weight: 700; letter-spacing: -0.01em; color: var(--tx); }
  .empty .p { font-size: clamp(11.5px, 3.2vw, 12.5px); color: var(--tx-3); margin-top: 5px; }

  .sec-head {
    display: flex; align-items: center; justify-content: space-between;
    gap: 12px;
    margin: 2px 2px 4px 2px;
    width: 100%;
  }
  .sec-head > div { min-width: 0; }
  .sec-head .t { font-size: clamp(17px, 5vw, 20px); font-weight: 700; letter-spacing: -0.025em; line-height: 1.2; color: var(--tx); }
  .sec-head .s { font-size: clamp(11px, 3vw, 12px); color: var(--tx-3); margin-top: 2px; }

  .nav {
    position: fixed;
    left: 0; right: 0; bottom: 0;
    z-index: 60;
    display: flex; gap: 4px;
    padding: 5px 5px calc(5px + var(--sb));
    border-radius: 20px 20px 0 0;
    background: var(--bg-glass);
    border: 1px solid var(--ln);
    border-bottom: 0;
    backdrop-filter: saturate(180%) blur(26px);
    -webkit-backdrop-filter: saturate(180%) blur(26px);
    box-shadow: 0 -8px 30px rgba(0, 0, 0, .30);
    transition: background-color .28s ease, border-color .28s ease;
  }
  @media (min-width: 760px) { .nav { display: none; } }
  .nav button {
    flex: 1 1 0; min-width: 0;
    position: relative;
    display: flex; flex-direction: column;
    align-items: center; justify-content: center; gap: 3px;
    height: 54px; padding: 0 2px;
    border: 0; border-radius: 15px;
    background: transparent; color: var(--tx-3);
    font-size: clamp(9.5px, 2.7vw, 11px);
    font-weight: 600;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    transition: background-color .18s ease, color .18s ease;
  }
  .nav button svg { width: 20px; height: 20px; flex: 0 0 auto; }
  .nav button.on { background: var(--ac-soft); color: var(--ac); }
  .nav button .n {
    position: absolute; top: 5px;
    left: calc(50% + 6px);
    min-width: 16px; height: 16px; padding: 0 4px;
    border-radius: 99px;
    background: var(--ac); color: var(--ac-ink);
    font: 700 9px/16px var(--mono);
    text-align: center;
  }

  .toast {
    position: fixed;
    left: 50%; top: calc(var(--st) + 62px);
    z-index: 80;
    min-width: 140px;
    max-width: min(90vw, 360px);
    padding: 11px 16px;
    border-radius: 15px;
    background: var(--bg-2);
    border: 1px solid var(--ln-2);
    box-shadow: var(--shadow-lg);
    font-size: clamp(12px, 3.3vw, 13px);
    font-weight: 500;
    text-align: center;
    color: var(--tx);
    opacity: 0; visibility: hidden;
    transform: translateX(-50%) translateY(-14px) scale(.96);
    transition: opacity .24s ease, transform .26s cubic-bezier(.2,1.1,.4,1), visibility .24s,
                background-color .28s ease, border-color .28s ease, color .28s ease;
    pointer-events: none;
  }
  .toast.show { opacity: 1; visibility: visible; transform: translateX(-50%) translateY(0) scale(1); }
  .toast.bad { border-color: color-mix(in srgb, var(--err) 55%, transparent); color: var(--err); }
  .toast.ok { border-color: color-mix(in srgb, var(--ok) 50%, transparent); }
  .toast .t { font-weight: 700; }
  .toast .s { font-size: 12px; font-weight: 400; color: var(--tx-2); margin-top: 2px; }

  /* ---------- MOBİL ---------- */
  @media (max-width: 759px) {
    .cols { display: flex; flex-direction: column; gap: 12px; }
    .cols > .stack:first-child { order: 2; }
    .cols > .stack:last-child { order: 1; }
    .stack { gap: 12px; }
    .screen { aspect-ratio: 16 / 10; height: auto; }
    .wrap { padding-bottom: calc(104px + var(--sb)); }
    .logs { max-height: 34vh; }
  }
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
    .ratio-btn { min-height: 58px; gap: 6px; padding: 9px 3px 8px; }
    .ratio-btn .box { height: 19px; }
  }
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
    .ratio-grid { gap: 5px; }
    .ratio-btn { min-height: 54px; font-size: 9px; gap: 5px; padding: 8px 2px 7px; }
    .ratio-btn .box { height: 16px; }
  }
  @media (max-width: 900px) and (orientation: landscape) and (max-height: 500px) {
    .screen { max-height: 68vh; }
    .wrap { padding-bottom: calc(84px + var(--sb)); }
    .nav button { height: 46px; }
    .nav button svg { width: 18px; height: 18px; }
  }
  @media (min-width: 1300px) {
    .wrap { max-width: 1240px; }
    .bar-in { max-width: 1240px; }
    .cols { grid-template-columns: minmax(0, 1fr) 420px; gap: 24px; }
  }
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
      <img class="mark" src="{{ ICON_STD_DATA_URI }}" alt="Kling 3" width="34" height="34" />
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
          <svg class="i-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
          <svg class="i-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>
        </button>
      </div>
    </div>
  </header>

  <main class="wrap">
    <section class="view on" id="view-create">
      <div class="cols">
        <div class="stack">
          <div class="card">
            <div class="row">
              <span class="label">Prompt</span>
              <div class="ta-wrap">
                <textarea id="prompt" placeholder="Bir güneşli sahilde yürüyen kadın, sinematik ışık, yavaş hareket..." rows="4">hello</textarea>
                <span class="ta-n" id="cnt">5</span>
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
              <span class="label">En / Boy Oranı</span>
              <div class="ratio-grid" id="ratioGrid">
                <button type="button" class="ratio-btn on" data-ratio="adaptive"><span class="box" style="aspect-ratio:16/9"></span>adaptive</button>
                <button type="button" class="ratio-btn" data-ratio="16:9"><span class="box" style="aspect-ratio:16/9"></span>16:9</button>
                <button type="button" class="ratio-btn" data-ratio="9:16"><span class="box" style="aspect-ratio:9/16"></span>9:16</button>
                <button type="button" class="ratio-btn" data-ratio="1:1"><span class="box" style="aspect-ratio:1/1"></span>1:1</button>
                <button type="button" class="ratio-btn" data-ratio="4:3"><span class="box" style="aspect-ratio:4/3"></span>4:3</button>
                <button type="button" class="ratio-btn" data-ratio="3:4"><span class="box" style="aspect-ratio:3/4"></span>3:4</button>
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
            <div class="stage-media" id="stageMedia"></div>
            <div class="smsg" id="stageIdle">
              <div class="idle">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m10 9 5 3-5 3z"/></svg>
              </div>
              <div class="h" id="screenTitle">Hazır</div>
              <div class="p" id="screenSub">Prompt yaz ve oluştur</div>
            </div>
            <div class="overlay" id="stageOverlay">
              <div class="ring"></div>
              <div class="smsg">
                <div class="h" id="overlayTitle">Çalışıyor</div>
                <div class="p" id="overlaySub">Lütfen bekle...</div>
              </div>
            </div>
          </div>

          <div class="card">
            <div class="row">
              <div class="track" id="track"><i></i><i></i><i></i><i></i><i></i></div>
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

const state = {
  view: 'create',
  res: '480P',
  ratio: 'adaptive',
  duration: 6,
  startFile: null,
  endFile: null,
  activeJob: null,
  jobs: [],
  jobsById: new Map(),
  jobsSig: '',
  renderedVideoUrl: null,
  renderedJobId: null,
};

let pollTimer = null;
let polling = false;
let jobsTimer = null;
let jobsLoading = false;
let scrolling = false;
let scrollStopT = null;

/* ---------- YATAY TAŞMA — sadece CSS ile, JS müdahalesi yok ---------- */
window.addEventListener('resize', () => paintRange(durRange), { passive: true });

/* ---------- THEME ---------- */
function applyTheme(next) {
  document.documentElement.setAttribute('data-theme', next);
  try { localStorage.setItem('k3t', next); } catch (e) {}
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', next === 'light' ? '#f2f3f7' : '#0e0e12');
  const mark = document.querySelector('.mark');
  if (mark) mark.src = next === 'light' ? '{{ ICON_LIGHT_DATA_URI }}' : '{{ ICON_STD_DATA_URI }}';
}
$('#themeBtn').addEventListener('click', () => {
  const cur = document.documentElement.getAttribute('data-theme') || 'dark';
  applyTheme(cur === 'dark' ? 'light' : 'dark');
});
try {
  matchMedia('(prefers-color-scheme: light)').addEventListener('change', (ev) => {
    let saved = null;
    try { saved = localStorage.getItem('k3t'); } catch (e) {}
    if (!saved) applyTheme(ev.matches ? 'light' : 'dark');
  });
} catch (e) {}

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
  if (!scrolling) scrolling = true;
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
  if (v === 'gallery') syncGallery();
  if (v !== 'create') refreshJobs();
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

/* ---------- ORAN ---------- */
$('#ratioGrid').addEventListener('click', (e) => {
  const btn = e.target.closest('.ratio-btn');
  if (!btn) return;
  state.ratio = btn.dataset.ratio;
  $('#ratioGrid').querySelectorAll('.ratio-btn').forEach(x => x.classList.toggle('on', x === btn));
});

/* ---------- PROMPT ---------- */
$('#prompt').addEventListener('input', (e) => { $('#cnt').textContent = e.target.value.length; });

/* ---------- DURATION ---------- */
const durRange = $('#durRange');
function paintRange(el) {
  if (!el) return;
  const min = +el.min, max = +el.max, val = +el.value;
  el.style.setProperty('--p', ((val - min) / (max - min)) * 100 + '%');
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
    if (drop._blobUrl) { URL.revokeObjectURL(drop._blobUrl); drop._blobUrl = null; }
    drop.querySelectorAll('img, .x').forEach(n => n.remove());
    if (!file) return;
    const url = URL.createObjectURL(file);
    drop._blobUrl = url;
    const img = document.createElement('img');
    img.src = url; img.alt = '';
    drop.appendChild(img);
    const x = document.createElement('button');
    x.type = 'button'; x.className = 'x'; x.setAttribute('aria-label', 'Görseli kaldır');
    x.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M18 6 6 18M6 6l12 12"/></svg>';
    x.addEventListener('click', (ev) => {
      ev.preventDefault(); ev.stopPropagation();
      state[key] = null; input.value = ''; render(null);
    });
    drop.appendChild(x);
  };

  input.addEventListener('change', (e) => {
    const f = e.target.files && e.target.files[0];
    if (!f) return;
    state[key] = f; render(f);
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
    state[key] = f; render(f);
  });
}
wireDrop('#dropStart', '#startImg', 'startFile');
wireDrop('#dropEnd', '#endImg', 'endFile');

/* ---------- STEP TRACK + STATUS ---------- */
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

function esc(s) {
  return String(s).replace(/[&<>"']/g, c => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));
}

/* ===================================================================
   ANA SAHNE VİDEOSU
   =================================================================== */
let stageVideo = null;

function ensureStageVideo() {
  if (stageVideo && document.body.contains(stageVideo)) return stageVideo;
  const holder = $('#stageMedia');
  holder.innerHTML = '';
  const v = document.createElement('video');
  v.setAttribute('playsinline', '');
  v.setAttribute('webkit-playsinline', '');
  v.playsInline = true;
  v.controls = true;
  v.preload = 'metadata';
  v.id = 'stageVideoEl';
  holder.appendChild(v);
  stageVideo = v;
  return v;
}

function showStageVideo(url) {
  if (!url) return;
  const v = ensureStageVideo();
  const absUrl = new URL(url, location.origin).href;

  const screen = $('#screen');
  screen.classList.add('has-media');
  screen.classList.remove('working');

  if (v.dataset.curUrl === absUrl && v.readyState >= 1) {
    return;
  }

  v.dataset.curUrl = absUrl;
  v.src = absUrl;
  try { v.load(); } catch (e) {}
  state.renderedVideoUrl = absUrl;

  const tryPlay = () => { const p = v.play(); if (p && p.catch) p.catch(() => {}); };
  if (v.readyState >= 2) tryPlay();
  else v.addEventListener('loadeddata', tryPlay, { once: true });
}

function clearStageVideo() {
  const screen = $('#screen');
  screen.classList.remove('has-media', 'working');

  const holder = $('#stageMedia');
  if (holder) {
    Array.from(holder.querySelectorAll('video')).forEach(v => {
      try {
        v.pause();
        v.removeAttribute('src');
        v.load();
      } catch (e) {}
      v.remove();
    });
  }
  if (stageVideo && document.body.contains(stageVideo)) {
    try { stageVideo.pause(); stageVideo.removeAttribute('src'); stageVideo.load(); } catch (e) {}
  }
  stageVideo = null;

  state.renderedVideoUrl = null;
  $('#screenTitle').textContent = 'Hazır';
  $('#screenSub').textContent = 'Prompt yaz ve oluştur';
}

function setWorking(title, sub) {
  $('#screen').classList.add('working');
  $('#overlayTitle').textContent = title || 'Çalışıyor';
  $('#overlaySub').textContent = sub || 'Lütfen bekle...';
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
  toast('Görev başlatılıyor', state.ratio + ' · ' + state.res + ' · ' + state.duration + 'sn');

  try {
    const res = await fetch('/api/generate', { method: 'POST', body: fd });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || ('Sunucu hatası: ' + res.status));

    state.activeJob = data.job_id;
    state.renderedJobId = null;
    clearStageVideo();
    setWorking('Görev başlatıldı', 'Bağlanıyor...');
    setView('create');
    startPolling();
    refreshJobs();
  } catch (err) {
    toast('Hata', err.message, 'bad');
  } finally {
    genBtn.disabled = false;
  }
});

/* ---------- POLLING ---------- */
function stopPolling() {
  if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  polling = false;
}
function startPolling() {
  stopPolling();
  if (!state.activeJob) return;
  polling = true;
  pollTimer = setTimeout(pollTick, 300);
}

let pollFails = 0;
async function pollTick() {
  pollTimer = null;
  if (!polling) return;
  const jobId = state.activeJob;
  if (!jobId) { stopPolling(); return; }
  const isBg = (document.hidden || state.view !== 'create');

  try {
    const r = await fetch('/api/jobs/' + jobId, { cache: 'no-store' });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    const job = await r.json();
    if (job.error) { stopPolling(); return; }
    pollFails = 0;

    if (job.status === 'completed') {
      const videoUrl = (job.local_videos || [])[0];
      if (videoUrl && state.view === 'create') {
        showStageVideo(videoUrl);
        state.renderedJobId = job.id;
      }
      paintTrack('done', 'completed');
      paintStatus('completed');
      $('#stepText').textContent = 'Tamamlandı';
      if (!isBg) toast('Video hazır', 'Süre: ' + job.elapsed + ' sn', 'ok');
      state.activeJob = null;
      stopPolling();
      refreshJobs();
      return;
    }

    if (job.status === 'failed') {
      $('#screen').classList.remove('working');
      paintTrack('error', 'failed');
      paintStatus('failed');
      $('#stepText').textContent = job.error || 'Hata';
      if (!isBg) toast('Hata', job.error || 'Oluşturma başarısız', 'bad');
      state.activeJob = null;
      stopPolling();
      refreshJobs();
      return;
    }

    if (!isBg) {
      paintTrack(job.step, job.status);
      paintStatus(job.status, job.step_label);
      $('#stepText').textContent = job.step_label || '';
      setWorking(job.step_label || 'Çalışıyor', 'Lütfen bekle...');

      const box = $('#logsBox');
      const html = (job.logs || []).map(l => {
        const cls = l.includes('HATA') ? 'e' : (l.includes('hazır') || l.includes('indirildi') ? 'ok' : '');
        return `<div class="${cls}">${esc(l)}</div>`;
      }).join('');
      if (box.dataset.sig !== html) {
        box.dataset.sig = html;
        box.innerHTML = html;
        box.scrollTop = box.scrollHeight;
      }
    }

    if (polling && state.activeJob === jobId) {
      pollTimer = setTimeout(pollTick, 2000);
    }
  } catch (e) {
    pollFails += 1;
    if (pollFails > 25) { stopPolling(); toast('Bağlantı koptu', 'Yeniden dene', 'bad'); return; }
    if (polling) pollTimer = setTimeout(pollTick, 3000);
  }
}

document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
  } else if (state.activeJob && polling) {
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = setTimeout(pollTick, 250);
  }
});

/* ===================================================================
   GÖREV LİSTESİ
   =================================================================== */
function jobsSignature(jobs) {
  return jobs.map(j =>
    [j.id, j.status, j.elapsed, (j.local_videos || []).length, j.step_label].join(':')
  ).join('|');
}

async function refreshJobs() {
  if (jobsLoading) return;
  jobsLoading = true;
  try {
    const r = await fetch('/api/jobs', { cache: 'no-store' });
    if (!r.ok) return;
    const d = await r.json();
    const list = d.jobs || [];
    state.jobs = list;
    state.jobsById = new Map(list.map(j => [j.id, j]));

    const sig = jobsSignature(list);
    if (sig !== state.jobsSig) {
      state.jobsSig = sig;
      syncJobList();
      syncGallery();
    }
    paintBadges();
  } catch (e) {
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

function createJobCard(job) {
  const el = document.createElement('div');
  el.className = 'jcard';
  el.dataset.id = job.id;
  el.innerHTML = `
    <div class="jmain" data-open="${esc(job.id)}">
      <div class="jtagrow">
        <span class="tg" data-f="status"></span>
        <span class="tg" data-f="mode"></span>
        <span class="tg" data-f="res"></span>
        <span class="tg" data-f="ratio"></span>
        <span class="tg" data-f="dur"></span>
      </div>
      <div class="jp" data-f="prompt"></div>
      <div class="jm" data-f="meta"></div>
    </div>
    <button class="sq bad" data-del="${esc(job.id)}" title="Kaldır" aria-label="Kaldır">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="m19 6-1 14H6L5 6"/></svg>
    </button>`;
  return el;
}

function patchJobCard(el, job) {
  const q = (f) => el.querySelector('[data-f="' + f + '"]');
  el.classList.toggle('on', state.activeJob === job.id);
  el.dataset.id = job.id;

  const st = q('status');
  const tagCls = job.status === 'running' ? 'running'
    : (job.status === 'completed' ? 'completed' : (job.status === 'failed' ? 'failed' : ''));
  st.className = 'tg ' + tagCls;
  st.textContent = statusLabel(job.status);

  q('mode').textContent = job.mode_label || '';
  q('res').textContent = job.resolution || '';
  q('ratio').textContent = job.ratio || '';
  q('dur').textContent = job.duration + 'sn';
  q('prompt').textContent = (job.prompt || '').slice(0, 80) || '(boş)';
  q('meta').textContent = (job.task_id ? job.task_id : '—') + ' · ' + job.elapsed + 's';

  const del = el.querySelector('[data-del]');
  del.disabled = !!(job.status === 'running' || job.status === 'queued');
  del.dataset.del = job.id;
}

function syncJobList() {
  const list = $('#jobList');
  const empty = $('#tasksEmpty');
  $('#tasksMeta').textContent = state.jobs.length + ' görev';

  if (!state.jobs.length) {
    list.innerHTML = '';
    empty.style.display = '';
    return;
  }
  empty.style.display = 'none';

  const existing = new Map();
  Array.from(list.children).forEach(ch => {
    if (ch.dataset && ch.dataset.id) existing.set(ch.dataset.id, ch);
  });

  const desiredSet = new Set(state.jobs.map(j => j.id));
  existing.forEach((node, id) => { if (!desiredSet.has(id)) node.remove(); });

  state.jobs.forEach((job, idx) => {
    let el = existing.get(job.id);
    if (!el) {
      el = createJobCard(job);
      existing.set(job.id, el);
    }
    const sig = [job.id, job.status, job.elapsed, (job.local_videos || []).length, job.step_label].join(':');
    if (el._sig !== sig) {
      patchJobCard(el, job);
      el._sig = sig;
    }
    const cur = list.children[idx];
    if (cur !== el) list.insertBefore(el, cur || null);
  });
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
      if (state.activeJob === id) { state.activeJob = null; stopPolling(); }
      if (state.renderedJobId === id) { state.renderedJobId = null; clearStageVideo(); }
      removeGalleryCard(id);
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
    const job = state.jobsById.get(id);
    state.activeJob = id;

    if (job && job.status === 'completed' && (job.local_videos || []).length) {
      showStageVideo(job.local_videos[0]);
      state.renderedJobId = id;
      setView('create');
      stopPolling();
      paintTrack('done', 'completed');
      paintStatus('completed');
      $('#stepText').textContent = 'Tamamlandı';
    } else if (job && job.status === 'failed') {
      setView('create');
      stopPolling();
      paintTrack('error', 'failed');
      paintStatus('failed');
      $('#stepText').textContent = job.error || 'Hata';
    } else {
      setView('create');
      startPolling();
    }
    syncJobList();
  }
});

$('#clearAll').addEventListener('click', async () => {
  try {
    const r = await fetch('/api/jobs', { method: 'DELETE' });
    if (!r.ok) throw new Error('Temizlenemedi');
    const d = await r.json().catch(() => ({}));
    const removed = d.deleted || [];
    if (removed.includes(state.activeJob)) { state.activeJob = null; stopPolling(); }
    if (removed.includes(state.renderedJobId)) { state.renderedJobId = null; clearStageVideo(); }
    removed.forEach(id => removeGalleryCard(id));
    toast('Tümü temizlendi', '', 'ok');
    state.jobsSig = '';
    await refreshJobs();
  } catch (err) {
    toast('Hata', err.message, 'bad');
  }
});

/* ===================================================================
   GALERİ
   =================================================================== */
function createGalleryCard(job) {
  const el = document.createElement('div');
  el.className = 'gcard';
  el.dataset.id = job.id;

  const wrapEl = document.createElement('div');
  wrapEl.className = 'gvid-wrap';

  const v = document.createElement('video');
  v.setAttribute('controls', '');
  v.setAttribute('playsinline', '');
  v.setAttribute('webkit-playsinline', '');
  v.playsInline = true;
  v.preload = 'metadata';
  v.setAttribute('data-src', job.local_videos[0]);
  v.src = job.local_videos[0];

  wrapEl.appendChild(v);

  const body = document.createElement('div');
  body.className = 'gbody';
  body.innerHTML = `
    <div class="jp" data-f="prompt"></div>
    <div class="jm" data-f="meta"></div>
    <button class="sq bad" data-del="${esc(job.id)}" aria-label="Kaldır">Kaldır</button>`;

  el.appendChild(wrapEl);
  el.appendChild(body);
  return el;
}

function patchGalleryCard(el, job) {
  const src = job.local_videos[0];
  const v = el.querySelector('video');
  if (v && v.getAttribute('data-src') !== src) {
    v.setAttribute('data-src', src);
    v.src = src;
    try { v.load(); } catch (e) {}
  }
  el.querySelector('[data-f="prompt"]').textContent = (job.prompt || '').slice(0, 60);
  el.querySelector('[data-f="meta"]').textContent =
    (job.resolution || '') + ' · ' + (job.ratio || '') + ' · ' + job.duration + 'sn · ' + job.elapsed + 's';
  const del = el.querySelector('[data-del]');
  if (del) del.dataset.del = job.id;
}

function removeGalleryCard(id) {
  const grid = $('#galleryGrid');
  const node = grid.querySelector('.gcard[data-id="' + CSS.escape(id) + '"]');
  if (node) node.remove();
  if (!grid.children.length) $('#galleryEmpty').style.display = '';
}

function syncGallery() {
  const grid = $('#galleryGrid');
  const empty = $('#galleryEmpty');
  const done = state.jobs.filter(j => j.status === 'completed' && (j.local_videos || []).length);

  $('#galleryMeta').textContent = done.length + ' video';

  if (!done.length) {
    Array.from(grid.children).forEach(ch => ch.remove());
    empty.style.display = '';
    return;
  }
  empty.style.display = 'none';

  if (state.view !== 'gallery') return;

  const existing = new Map();
  Array.from(grid.children).forEach(ch => {
    if (ch.dataset && ch.dataset.id) existing.set(ch.dataset.id, ch);
  });

  const desiredSet = new Set(done.map(j => j.id));
  existing.forEach((node, id) => { if (!desiredSet.has(id)) node.remove(); });

  done.forEach((job, idx) => {
    let el = existing.get(job.id);
    if (!el) {
      el = createGalleryCard(job);
      existing.set(job.id, el);
    } else {
      patchGalleryCard(el, job);
    }
    const cur = grid.children[idx];
    if (cur !== el) grid.insertBefore(el, cur || null);
  });
}

$('#galleryGrid').addEventListener('click', async (e) => {
  const delBtn = e.target.closest('[data-del]');
  if (!delBtn) return;
  const id = delBtn.dataset.del;
  try {
    const r = await fetch('/api/jobs/' + id, { method: 'DELETE' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.error || 'Silinemedi');
    if (state.renderedJobId === id) { state.renderedJobId = null; clearStageVideo(); }
    removeGalleryCard(id);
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
    if (running > 0) { el.hidden = false; el.textContent = String(running); }
    else { el.hidden = true; }
  });
}

/* ---------- ANKET DÖNGÜSÜ ---------- */
function scheduleJobsRefresh(delay) {
  clearTimeout(jobsTimer);
  jobsTimer = setTimeout(async () => {
    const playing = document.querySelector('video:not([paused])');
    const shouldSkip = document.hidden || polling || scrolling || !!playing;
    if (!shouldSkip) await refreshJobs();
    scheduleJobsRefresh(12000);
  }, delay);
}

/* ---------- INIT ---------- */
$('#proxyToggle').checked = {{ 'true' if proxy_default else 'false' }};
$('#cnt').textContent = String($('#prompt').value.length);
refreshJobs();
scheduleJobsRefresh(6000);
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# ENTRY POINT
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, threaded=True, debug=False)
