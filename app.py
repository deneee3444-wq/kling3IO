import json
import threading
import time
import uuid
from pathlib import Path
from flask import Flask, jsonify, render_template_string, request, send_from_directory

import kling3IO

app = Flask(__name__)
BASE_DIR = Path(__file__).resolve().parent

# Runtime-only in-memory JSON store (no local JSON file on disk)
JOBS = {}
JOBS_LOCK = threading.Lock()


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


def run_generation_job(
    job_id,
    prompt,
    resolution,
    duration,
    ratio,
    use_proxy,
    start_file_data,
    end_file_data,
):
    try:
        kling3IO.PROXY_MODE = bool(use_proxy)
        update_job(job_id, status="running", step="auth", step_label="Hesap & OTP aliniyor")
        append_log(job_id, f"Proxy Mode: {'ACIK (socks5h -rotate)' if use_proxy else 'KAPALI'}")

        ua, sec_ch_ua = kling3IO.random_chrome_profile()
        device_id = kling3IO.secrets.token_hex(32)
        fingerprint = kling3IO.secrets.token_hex(32)

        mail_session = kling3IO.create_session()
        kling_session = kling3IO.create_session()
        kling3IO.init_kling_cookies(kling_session)

        headers = kling3IO.build_kling_headers(ua, sec_ch_ua)
        tz_headers = kling3IO.build_kling_headers(
            ua, sec_ch_ua, extra={"x-browser-time-zone": "Europe/Istanbul"}
        )

        # 1. Mail al
        email = kling3IO.get_new_email(mail_session, ua)
        update_job(job_id, email=email)
        append_log(job_id, f"Mail olusturuldu: {email}")

        # 2. OTP iste
        otp_req = kling_session.post(
            f"{kling3IO.KLING_API_BASE}/api/auth/otp/request",
            headers=headers,
            json={
                "email": email,
                "deviceId": device_id,
                "locale": "en",
                "browserRisk": {
                    "fingerprint": fingerprint,
                    "privateMode": "not_detected",
                },
            },
            timeout=30,
        )
        if not otp_req.ok:
            append_log(job_id, f"OTP yaniti ({otp_req.status_code}): {otp_req.text}")
        otp_req.raise_for_status()
        append_log(job_id, "OTP kodu istendi, gelen kutusu bekleniyor...")

        # 3. OTP bekle
        otp_code = kling3IO.wait_for_otp_code(mail_session, ua)
        append_log(job_id, f"OTP kodu alindi: {otp_code}")

        # 4. OTP dogrula
        verify_res = kling_session.post(
            f"{kling3IO.KLING_API_BASE}/api/auth/otp/verify",
            headers=headers,
            json={
                "email": email,
                "code": otp_code,
                "redirectTo": f"{kling3IO.KLING_WEB_BASE}/?auth=success",
            },
            timeout=30,
        )
        verify_res.raise_for_status()

        # 5. Session & User ID
        no_cache_headers = kling3IO.build_kling_headers(
            ua,
            sec_ch_ua,
            content_type=None,
            extra={"cache-control": "no-cache", "pragma": "no-cache"},
        )
        session_res = kling_session.get(
            f"{kling3IO.KLING_API_BASE}/api/auth/session",
            headers=no_cache_headers,
            timeout=30,
        )
        session_res.raise_for_status()
        user_id = session_res.json().get("data", {}).get("user", {}).get("id")

        # 6. Kredi bilgisi
        credits_res = kling_session.get(
            f"{kling3IO.KLING_API_BASE}/api/credits/me",
            params={"sessionUserId": user_id, "verify": 1, "refresh": 1, "_": int(time.time() * 1000)},
            headers=tz_headers,
            timeout=30,
        )
        credits_res.raise_for_status()
        credits_val = credits_res.json().get("credits")
        update_job(job_id, credits=credits_val)
        append_log(job_id, f"Oturum acildi | Kredi: {credits_val}")

        # 7. Gorselleri yukle (yalnizca secilenler)
        first_frame_url = None
        last_frame_url = None
        if start_file_data or end_file_data:
            update_job(job_id, step="upload", step_label="Gorsel yukleniyor")
            if start_file_data:
                fname, ftype, fbytes = start_file_data
                first_frame_url = kling3IO.upload_image(kling_session, headers, fname, ftype, fbytes)
                append_log(job_id, f"Start frame yuklendi: {fname}")
            if end_file_data:
                fname, ftype, fbytes = end_file_data
                last_frame_url = kling3IO.upload_image(kling_session, headers, fname, ftype, fbytes)
                append_log(job_id, f"End frame yuklendi: {fname}")

        # 8. Uretimi baslat
        update_job(job_id, step="submit", step_label="Render baslatiliyor")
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
            raise RuntimeError(f"Olusturma hatasi: {create_res}")

        task_id = create_res.get("taskId") or create_res.get("id")
        update_job(
            job_id,
            task_id=task_id,
            step="polling",
            step_label="Video olusturuluyor",
            poll_started_at=time.time(),
        )
        append_log(job_id, f"Task olusturuldu: {task_id} ({resolution}, {duration}sn, {ratio})")

        # 9. Polling
        final_task = kling3IO.poll_video_task(kling_session, tz_headers, task_id=task_id, poll_interval=5)
        result_urls = final_task.get("resultUrls") or []
        if not result_urls:
            raise RuntimeError(f"Video sonucu bos dondu: {json.dumps(final_task, ensure_ascii=False)}")

        update_job(
            job_id,
            step="download",
            step_label="Video indiriliyor",
            poll_finished_at=time.time(),
            result_urls=result_urls,
        )
        append_log(job_id, f"Video hazir: {result_urls[0]}")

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
            step_label="Tamamlandi",
            finished_at=time.time(),
            local_videos=local_videos,
        )
    except Exception as exc:
        append_log(job_id, f"HATA: {exc}")
        update_job(
            job_id,
            status="failed",
            step="error",
            step_label="Hata olustu",
            finished_at=time.time(),
            error=str(exc),
        )


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Kling3 Studio — Wan 3.0</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@400;500;600;700&family=Syne:wght@600;700;800&display=swap" rel="stylesheet" />
  <style>
    :root {
      --bg-void: #05060a;
      --bg-panel: rgba(13, 15, 22, 0.88);
      --bg-card: rgba(19, 22, 32, 0.72);
      --border-subtle: rgba(255, 255, 255, 0.08);
      --border-strong: rgba(255, 255, 255, 0.16);
      --text-primary: #f5f6fa;
      --text-secondary: #98a1b5;
      --text-muted: #5d6579;
      --accent: #eab86c;
      --accent-soft: rgba(234, 184, 108, 0.14);
      --accent-glow: rgba(234, 184, 108, 0.28);
      --indigo: #7280ff;
      --success: #34d399;
      --danger: #f87171;
      --radius-lg: 18px;
      --radius-md: 12px;
      --radius-sm: 9px;
      --font-display: 'Syne', sans-serif;
      --font-sans: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif;
      --font-mono: 'JetBrains Mono', monospace;
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }

    html, body {
      max-width: 100%;
      overflow-x: hidden;
      background-color: var(--bg-void);
      color: var(--text-primary);
      font-family: var(--font-sans);
      -webkit-font-smoothing: antialiased;
      line-height: 1.45;
    }

    body {
      min-height: 100vh;
      background-image:
        radial-gradient(ellipse 65% 45% at 12% -5%, rgba(234, 184, 108, 0.10), transparent 60%),
        radial-gradient(ellipse 55% 45% at 92% 0%, rgba(114, 128, 255, 0.10), transparent 60%),
        linear-gradient(180deg, rgba(255,255,255,0.015) 0%, transparent 100%);
    }

    .shell {
      max-width: 1460px;
      margin: 0 auto;
      padding: 12px 18px;
      height: 100vh;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }

    /* Topbar */
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding-bottom: 10px;
      border-bottom: 1px solid var(--border-subtle);
      flex-shrink: 0;
      flex-wrap: wrap;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
    }

    .brand-mark {
      width: 36px;
      height: 36px;
      border-radius: 10px;
      background: linear-gradient(135deg, #f5ce8a 0%, #c88935 100%);
      display: grid;
      place-items: center;
      color: #090a0e;
      font-family: var(--font-display);
      font-weight: 800;
      font-size: 16px;
      box-shadow: 0 6px 20px var(--accent-glow);
    }

    .brand-text h1 {
      font-family: var(--font-display);
      font-size: 18px;
      font-weight: 700;
      letter-spacing: -0.02em;
      line-height: 1.1;
    }

    .brand-text span {
      font-size: 11px;
      color: var(--text-secondary);
      letter-spacing: 0.06em;
      text-transform: uppercase;
    }

    .top-right {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      min-width: 0;
      max-width: 100%;
    }

    .chip {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 6px 11px;
      border-radius: 999px;
      background: var(--bg-panel);
      border: 1px solid var(--border-subtle);
      font-size: 11.5px;
      color: var(--text-secondary);
      font-family: var(--font-mono);
      max-width: 100%;
      min-width: 0;
      overflow: hidden;
    }

    .chip span:not(.dot) {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .chip .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--success);
      box-shadow: 0 0 8px var(--success);
      flex-shrink: 0;
    }

    .chip.amber strong { color: var(--accent); font-weight: 600; }

    /* Workspace Grid */
    .studio-grid {
      display: grid;
      grid-template-columns: 390px minmax(0, 1fr);
      gap: 14px;
      flex: 1;
      min-height: 0;
    }

    .panel {
      background: var(--bg-panel);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-lg);
      backdrop-filter: blur(20px);
      padding: 14px;
      box-shadow: 0 24px 60px rgba(0, 0, 0, 0.5);
      min-height: 0;
      min-width: 0;
      max-width: 100%;
      display: flex;
      flex-direction: column;
    }

    .control-scroll {
      overflow-y: auto;
      padding-right: 2px;
      display: flex;
      flex-direction: column;
      gap: 11px;
      flex: 1;
      min-height: 0;
    }

    .section-label {
      font-size: 10.5px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--text-secondary);
      margin-bottom: 6px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }

    .mode-pill-badge {
      font-family: var(--font-mono);
      font-size: 10.5px;
      padding: 2px 8px;
      border-radius: 999px;
      background: var(--accent-soft);
      color: var(--accent);
      border: 1px solid rgba(234, 184, 108, 0.3);
      text-transform: none;
      letter-spacing: 0;
    }

    /* Frames */
    .frames-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
    }

    .dropzone {
      position: relative;
      border: 1px dashed var(--border-strong);
      border-radius: var(--radius-md);
      background: rgba(8, 10, 16, 0.7);
      min-height: 82px;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      text-align: center;
      padding: 8px;
      cursor: pointer;
      overflow: hidden;
      transition: border-color 0.2s ease, background 0.2s ease;
    }

    .dropzone:hover, .dropzone.dragover {
      border-color: var(--accent);
      background: rgba(234, 184, 108, 0.05);
    }

    .dropzone input[type="file"] { display: none; }

    .dropzone-icon {
      width: 26px;
      height: 26px;
      border-radius: 8px;
      background: rgba(255, 255, 255, 0.05);
      display: grid;
      place-items: center;
      color: var(--accent);
      margin-bottom: 4px;
      font-size: 14px;
    }

    .dropzone-title { font-size: 12px; font-weight: 600; color: var(--text-primary); }
    .dropzone-sub { font-size: 10px; color: var(--text-muted); }

    .dropzone img.preview-img {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: cover;
    }

    .preview-overlay {
      position: absolute;
      inset: auto 6px 6px 6px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 4px 8px;
      border-radius: 7px;
      background: rgba(6, 7, 11, 0.85);
      backdrop-filter: blur(8px);
      font-size: 10px;
      font-family: var(--font-mono);
      color: var(--text-primary);
      z-index: 2;
    }

    .clear-img {
      background: none;
      border: 0;
      color: var(--danger);
      cursor: pointer;
      font-size: 12px;
      font-weight: 700;
    }

    /* Prompt */
    textarea {
      width: 100%;
      min-height: 70px;
      resize: vertical;
      background: rgba(7, 9, 14, 0.9);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      color: var(--text-primary);
      font-family: var(--font-sans);
      font-size: 13px;
      padding: 9px 11px;
      outline: none;
      transition: border-color 0.2s ease, box-shadow 0.2s ease;
    }

    textarea:focus {
      border-color: rgba(234, 184, 108, 0.55);
      box-shadow: 0 0 0 3px rgba(234, 184, 108, 0.12);
    }

    /* Pills */
    .pill-row { display: flex; flex-wrap: wrap; gap: 6px; }

    .pill {
      appearance: none;
      border: 1px solid var(--border-subtle);
      background: rgba(9, 11, 17, 0.85);
      color: var(--text-secondary);
      font-family: var(--font-mono);
      font-size: 11.5px;
      font-weight: 500;
      padding: 5px 10px;
      border-radius: var(--radius-sm);
      cursor: pointer;
      transition: all 0.15s ease;
    }

    .pill:hover { border-color: var(--border-strong); color: var(--text-primary); }
    .pill.active {
      background: var(--accent-soft);
      border-color: rgba(234, 184, 108, 0.5);
      color: var(--accent);
    }

    .range-wrap {
      display: flex;
      align-items: center;
      gap: 10px;
      background: rgba(9, 11, 17, 0.85);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      padding: 7px 11px;
    }

    input[type="range"] { flex: 1; accent-color: var(--accent); cursor: pointer; }
    .range-val {
      font-family: var(--font-mono);
      font-size: 12.5px;
      font-weight: 600;
      color: var(--accent);
      min-width: 42px;
      text-align: right;
    }

    .cost-badge { font-family: var(--font-mono); font-size: 11px; color: var(--accent); }

    /* Proxy Switch */
    .toggle-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 8px 11px;
      background: rgba(9, 11, 17, 0.78);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
    }

    .toggle-info strong { display: block; font-size: 12.5px; font-weight: 600; }
    .toggle-info span { font-size: 10.5px; color: var(--text-muted); font-family: var(--font-mono); }

    .switch { position: relative; width: 42px; height: 22px; flex-shrink: 0; }
    .switch input { opacity: 0; width: 0; height: 0; }
    .slider {
      position: absolute; inset: 0;
      background: rgba(255, 255, 255, 0.14);
      border-radius: 999px;
      cursor: pointer;
      transition: 0.2s;
    }
    .slider::before {
      content: "";
      position: absolute;
      height: 16px; width: 16px;
      left: 3px; bottom: 3px;
      background: #fff;
      border-radius: 50%;
      transition: 0.2s;
    }
    .switch input:checked + .slider { background: var(--accent); }
    .switch input:checked + .slider::before { transform: translateX(20px); background: #090a0f; }

    .generate-btn {
      width: 100%;
      border: 0;
      border-radius: var(--radius-md);
      padding: 12px 16px;
      background: linear-gradient(135deg, #f5ce8a 0%, #d4943a 100%);
      color: #090a0e;
      font-family: var(--font-display);
      font-size: 14px;
      font-weight: 700;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      box-shadow: 0 10px 26px rgba(234, 184, 108, 0.24);
      transition: transform 0.15s ease, box-shadow 0.2s ease, opacity 0.2s ease;
      margin-top: auto;
    }
    .generate-btn:hover:not(:disabled) {
      transform: translateY(-1px);
      box-shadow: 0 14px 32px rgba(234, 184, 108, 0.34);
    }
    .generate-btn:disabled { opacity: 0.55; cursor: not-allowed; }

    /* Right Panel Tabs */
    .stage-tabs {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 10px;
      flex-shrink: 0;
      flex-wrap: wrap;
    }

    .tab-group {
      display: inline-flex;
      gap: 6px;
      padding: 4px;
      border-radius: 12px;
      background: rgba(7, 8, 13, 0.85);
      border: 1px solid var(--border-subtle);
    }

    .tab-btn {
      appearance: none;
      border: 0;
      background: transparent;
      color: var(--text-secondary);
      font-family: var(--font-sans);
      font-size: 12.5px;
      font-weight: 600;
      padding: 6px 14px;
      border-radius: 8px;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      transition: all 0.18s ease;
    }

    .tab-btn.active {
      background: var(--accent-soft);
      color: var(--accent);
      border: 1px solid rgba(234, 184, 108, 0.32);
    }

    .count-pill {
      font-family: var(--font-mono);
      font-size: 10.5px;
      padding: 1px 6px;
      border-radius: 999px;
      background: rgba(255, 255, 255, 0.08);
      color: var(--text-primary);
    }

    .view-pane {
      display: flex;
      flex-direction: column;
      gap: 10px;
      flex: 1;
      min-height: 0;
      min-width: 0;
    }

    /* Cinema Screen */
    .cinema-screen {
      position: relative;
      width: 100%;
      flex: 1;
      min-height: 190px;
      border-radius: var(--radius-md);
      background:
        radial-gradient(circle at 50% 45%, rgba(234, 184, 108, 0.07), transparent 65%),
        #040508;
      border: 1px solid var(--border-subtle);
      overflow: hidden;
      display: flex;
      align-items: center;
      justify-content: center;
    }

    .cinema-screen video {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      max-width: 100%;
      max-height: 100%;
      object-fit: contain;
      background: #000;
      display: block;
    }

    .empty-stage { text-align: center; padding: 20px; max-width: 420px; }
    .empty-badge {
      display: inline-block;
      padding: 4px 10px;
      border-radius: 999px;
      border: 1px solid rgba(234, 184, 108, 0.3);
      background: rgba(234, 184, 108, 0.08);
      color: var(--accent);
      font-family: var(--font-mono);
      font-size: 10.5px;
      margin-bottom: 10px;
    }
    .empty-stage h2 { font-family: var(--font-display); font-size: 20px; margin-bottom: 6px; }
    .empty-stage p { font-size: 13px; color: var(--text-secondary); }

    .loader-ring {
      width: 42px; height: 42px;
      border-radius: 50%;
      border: 3px solid rgba(255, 255, 255, 0.1);
      border-top-color: var(--accent);
      animation: spin 0.9s linear infinite;
      margin: 0 auto 12px;
    }
    @keyframes spin { to { transform: rotate(360deg); } }

    /* Stepper */
    .stepper {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 7px;
      flex-shrink: 0;
    }

    .step-item {
      padding: 7px 10px;
      border-radius: var(--radius-sm);
      background: rgba(8, 9, 14, 0.72);
      border: 1px solid var(--border-subtle);
      font-size: 11px;
      color: var(--text-muted);
    }
    .step-item strong { display: block; font-family: var(--font-mono); font-size: 9.5px; opacity: 0.75; }
    .step-item.active { border-color: rgba(234, 184, 108, 0.55); background: rgba(234, 184, 108, 0.08); color: var(--accent); }
    .step-item.done { border-color: rgba(52, 211, 153, 0.35); color: var(--success); }
    .step-item.error { border-color: rgba(248, 113, 113, 0.45); color: var(--danger); }

    /* Bottom split: Task Cards + Live Log */
    .bottom-dock {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      height: 136px;
      flex-shrink: 0;
      min-width: 0;
    }

    .dock-box {
      background: rgba(6, 7, 12, 0.85);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      padding: 9px 11px;
      display: flex;
      flex-direction: column;
      min-height: 0;
      min-width: 0;
    }

    .dock-scroll {
      flex: 1;
      overflow-y: auto;
      overflow-x: hidden;
      min-height: 0;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }

    .console-box {
      font-family: var(--font-mono);
      font-size: 10.5px;
      line-height: 1.45;
      color: #a9b2c6;
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .console-line.err { color: var(--danger); }

    /* Task Card */
    .task-card {
      padding: 8px 10px;
      border-radius: var(--radius-sm);
      background: var(--bg-card);
      border: 1px solid var(--border-subtle);
      display: flex;
      flex-direction: column;
      gap: 5px;
      cursor: pointer;
      transition: border-color 0.15s ease;
    }
    .task-card:hover, .task-card.selected { border-color: rgba(234, 184, 108, 0.45); }

    .task-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
    }

    .meta-tags {
      display: flex;
      align-items: center;
      gap: 5px;
      flex-wrap: wrap;
    }

    .tag {
      font-family: var(--font-mono);
      font-size: 10px;
      padding: 2px 6px;
      border-radius: 6px;
      background: rgba(255, 255, 255, 0.06);
      color: var(--text-secondary);
    }
    .tag.running { color: var(--accent); background: rgba(234, 184, 108, 0.12); }
    .tag.completed { color: var(--success); background: rgba(52, 211, 153, 0.12); }
    .tag.failed { color: var(--danger); background: rgba(248, 113, 113, 0.12); }

    .task-prompt-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      min-width: 0;
    }

    .task-prompt {
      font-size: 12px;
      color: var(--text-primary);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      min-width: 0;
      flex: 1;
    }

    .copy-btn {
      appearance: none;
      border: 1px solid var(--border-subtle);
      background: rgba(255, 255, 255, 0.04);
      color: var(--text-secondary);
      font-family: var(--font-mono);
      font-size: 10px;
      padding: 3px 8px;
      border-radius: 6px;
      cursor: pointer;
      flex-shrink: 0;
      transition: all 0.15s ease;
    }
    .copy-btn:hover { border-color: var(--accent); color: var(--accent); }
    .copy-btn.copied { border-color: var(--success); color: var(--success); }

    /* Gallery View */
    .gallery-grid {
      flex: 1;
      overflow-y: auto;
      overflow-x: hidden;
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
      gap: 12px;
      align-content: start;
      min-height: 0;
      padding-right: 2px;
    }

    .gallery-card {
      background: var(--bg-card);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      overflow: hidden;
      display: flex;
      flex-direction: column;
    }

    .gallery-media {
      position: relative;
      width: 100%;
      aspect-ratio: 16 / 9;
      background: #000;
    }

    .gallery-media video {
      width: 100%;
      height: 100%;
      object-fit: contain;
      display: block;
    }

    .gallery-body {
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }

    .gallery-prompt {
      font-size: 12.5px;
      color: var(--text-primary);
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
      overflow-wrap: anywhere;
    }

    .gallery-actions {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }

    .btn-ghost {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 10px;
      border-radius: 7px;
      border: 1px solid rgba(234, 184, 108, 0.4);
      background: rgba(234, 184, 108, 0.12);
      color: var(--accent);
      font-size: 11px;
      font-weight: 600;
      text-decoration: none;
      cursor: pointer;
    }
    .btn-ghost:hover { background: rgba(234, 184, 108, 0.22); }

    .hidden { display: none !important; }

    @media (max-width: 1040px) {
      .shell { height: auto; overflow-x: hidden; overflow-y: visible; padding: 12px; }
      .studio-grid { grid-template-columns: minmax(0, 1fr); }
      .cinema-screen { flex: none; aspect-ratio: 16 / 9; min-height: 210px; }
      .bottom-dock { grid-template-columns: minmax(0, 1fr); height: auto; }
      .dock-box { max-height: 150px; }
      .stepper { grid-template-columns: repeat(2, 1fr); }
    }
  </style>
</head>
<body>
  <div class="shell">
    <header class="topbar">
      <div class="brand">
        <div class="brand-mark">K3</div>
        <div class="brand-text">
          <h1>Kling3 Studio</h1>
          <span>Wan 3.0 Cinema Pipeline</span>
        </div>
      </div>

      <div class="top-right">
        <div class="chip"><span class="dot"></span><span id="emailBadge">Yeni oturum hazir</span></div>
        <div class="chip amber">Kredi: <strong id="creditBadge">—</strong></div>
        <div class="chip">Sure: <strong id="timerBadge">0s</strong></div>
      </div>
    </header>

    <main class="studio-grid">
      <!-- Left Control Deck (Single Unified Tab) -->
      <section class="panel">
        <form id="genForm" class="control-scroll">
          <div>
            <div class="section-label">
              <span>Referans Kareler</span>
              <span class="mode-pill-badge" id="detectedModeBadge">Text to Video</span>
            </div>
            <div class="frames-grid">
              <label class="dropzone" id="startDrop">
                <input type="file" id="startInput" accept="image/*" />
                <div class="dropzone-icon">+</div>
                <div class="dropzone-title">Start Frame</div>
                <div class="dropzone-sub">Opsiyonel</div>
              </label>

              <label class="dropzone" id="endDrop">
                <input type="file" id="endInput" accept="image/*" />
                <div class="dropzone-icon">+</div>
                <div class="dropzone-title">End Frame</div>
                <div class="dropzone-sub">Opsiyonel</div>
              </label>
            </div>
          </div>

          <div>
            <div class="section-label">
              <span>Sahne Promptu</span>
              <button type="button" class="copy-btn" id="copyInputPrompt">Kopyala</button>
            </div>
            <textarea id="promptInput" placeholder="Sahneyi, hareketi ve kamerayi tarif et...">hello</textarea>
          </div>

          <div>
            <div class="section-label">
              <span>Cozunurluk</span>
              <span class="cost-badge" id="costEstimate">42 kredi (6 sn x 7)</span>
            </div>
            <div class="pill-row" id="resPills">
              <button type="button" class="pill active" data-res="480P">480P</button>
              <button type="button" class="pill" data-res="720P">720P</button>
              <button type="button" class="pill" data-res="1080P">1080P</button>
            </div>
          </div>

          <div>
            <div class="section-label"><span>Sure (Saniye)</span></div>
            <div class="range-wrap">
              <input type="range" id="durationSlider" min="2" max="15" value="6" />
              <span class="range-val" id="durationVal">6 sn</span>
            </div>
          </div>

          <div>
            <div class="section-label"><span>En / Boy Orani</span></div>
            <div class="pill-row" id="ratioPills">
              <button type="button" class="pill active" data-ratio="adaptive">adaptive</button>
              <button type="button" class="pill" data-ratio="16:9">16:9</button>
              <button type="button" class="pill" data-ratio="9:16">9:16</button>
              <button type="button" class="pill" data-ratio="1:1">1:1</button>
              <button type="button" class="pill" data-ratio="4:3">4:3</button>
              <button type="button" class="pill" data-ratio="3:4">3:4</button>
            </div>
          </div>

          <div class="toggle-row">
            <div class="toggle-info">
              <strong>Webshare Proxy (-rotate)</strong>
              <span>socks5h://p.webshare.io:80</span>
            </div>
            <label class="switch">
              <input type="checkbox" id="proxyToggle" {{ 'checked' if proxy_default else '' }} />
              <span class="slider"></span>
            </label>
          </div>

          <button type="submit" class="generate-btn" id="submitBtn">
            <span>Sahneyi Olustur</span>
          </button>
        </form>
      </section>

      <!-- Right Stage & Gallery -->
      <section class="panel">
        <div class="stage-tabs">
          <div class="tab-group" id="rightTabs">
            <button type="button" class="tab-btn active" data-tab="stage">
              Sahne & Gorevler <span class="count-pill" id="activeCount">0</span>
            </button>
            <button type="button" class="tab-btn" data-tab="gallery">
              Galeri <span class="count-pill" id="galleryCount">0</span>
            </button>
          </div>
          <a class="btn-ghost hidden" id="stageDownloadBtn" href="#" download>Secili MP4 Indir</a>
        </div>

        <!-- Stage View -->
        <div class="view-pane" id="stageView">
          <div class="cinema-screen">
            <div class="empty-stage" id="emptyStage">
              <div class="empty-badge">WAN 3.0 STANDARD</div>
              <h2>Sinematik Video Sahnesi</h2>
              <p>Gorsel yuklemeden yazarsan Text-to-Video, tek Start yuklersen Start Frame, ikisini de yuklersen Start + End calisir.</p>
            </div>
            <div class="empty-stage hidden" id="loadingStage">
              <div class="loader-ring"></div>
              <h2 id="loadingTitle">Hazirlaniyor...</h2>
              <p id="loadingSub">Islem adimlari canli takip ediliyor.</p>
            </div>
            <video id="resultVideo" class="hidden" controls autoplay muted loop playsinline></video>
          </div>

          <div class="stepper">
            <div class="step-item" data-step="auth"><strong>01</strong>Mail & OTP</div>
            <div class="step-item" data-step="upload"><strong>02</strong>Gorsel</div>
            <div class="step-item" data-step="submit"><strong>03</strong>Istek</div>
            <div class="step-item" data-step="polling"><strong>04</strong>Render</div>
            <div class="step-item" data-step="done"><strong>05</strong>Indirildi</div>
          </div>

          <div class="bottom-dock">
            <div class="dock-box">
              <div class="section-label" style="margin-bottom:4px;"><span>Gorev Kutulari</span></div>
              <div class="dock-scroll" id="taskList"></div>
            </div>
            <div class="dock-box">
              <div class="section-label" style="margin-bottom:4px;"><span>Canli Gunluk</span></div>
              <div class="dock-scroll console-box" id="consoleBox">
                <div>[hazir] Studyo baslatildi.</div>
              </div>
            </div>
          </div>
        </div>

        <!-- Gallery View -->
        <div class="view-pane hidden" id="galleryView">
          <div class="gallery-grid" id="galleryGrid"></div>
        </div>
      </section>
    </main>
  </div>

  <script>
    const state = {
      resolution: "480P",
      ratio: "adaptive",
      duration: 6,
      startFile: null,
      endFile: null,
      selectedJobId: null,
      jobs: [],
      pollTimer: null,
    };

    const RATES = { "480P": 7, "720P": 13, "1080P": 25 };
    const STEP_ORDER = ["auth", "upload", "submit", "polling", "download", "done"];
    const el = (id) => document.getElementById(id);

    function escapeHtml(str) {
      return String(str || "").replace(/[&<>"']/g, (c) => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[c]));
    }

    async function copyText(text, btn) {
      try {
        await navigator.clipboard.writeText(text);
        if (btn) {
          const orig = btn.textContent;
          btn.textContent = "Kopyalandi ✓";
          btn.classList.add("copied");
          setTimeout(() => {
            btn.textContent = orig;
            btn.classList.remove("copied");
          }, 1400);
        }
      } catch (e) {}
    }

    el("copyInputPrompt").addEventListener("click", (e) => {
      copyText(el("promptInput").value, e.currentTarget);
    });

    function updateDetectedMode() {
      const hasStart = !!state.startFile;
      const hasEnd = !!state.endFile;
      let label = "Text to Video";
      if (hasStart && hasEnd) label = "Start + End Frame";
      else if (hasStart) label = "Start Frame";
      else if (hasEnd) label = "End Frame";
      el("detectedModeBadge").textContent = label;
    }

    function updateCostEstimate() {
      const rate = RATES[state.resolution] || 7;
      el("costEstimate").textContent = `${state.duration * rate} kredi (${state.duration} sn x ${rate})`;
    }

    el("resPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.resolution = btn.dataset.res;
      el("resPills").querySelectorAll(".pill").forEach((b) => b.classList.toggle("active", b === btn));
      updateCostEstimate();
    });

    el("ratioPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.ratio = btn.dataset.ratio;
      el("ratioPills").querySelectorAll(".pill").forEach((b) => b.classList.toggle("active", b === btn));
    });

    el("durationSlider").addEventListener("input", (e) => {
      state.duration = Number(e.target.value);
      el("durationVal").textContent = `${state.duration} sn`;
      updateCostEstimate();
    });

    el("rightTabs").addEventListener("click", (e) => {
      const btn = e.target.closest(".tab-btn");
      if (!btn) return;
      const tab = btn.dataset.tab;
      el("rightTabs").querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b === btn));
      el("stageView").classList.toggle("hidden", tab !== "stage");
      el("galleryView").classList.toggle("hidden", tab !== "gallery");
    });

    function bindDropzone(dropId, inputId, stateKey) {
      const drop = el(dropId);
      const input = el(inputId);

      const renderPreview = (file) => {
        state[stateKey] = file;
        updateDetectedMode();
        drop.querySelectorAll("img.preview-img, .preview-overlay").forEach((n) => n.remove());
        if (!file) return;
        const img = document.createElement("img");
        img.src = URL.createObjectURL(file);
        img.className = "preview-img";
        const overlay = document.createElement("div");
        overlay.className = "preview-overlay";
        overlay.innerHTML = `<span>${escapeHtml(file.name.slice(0, 14))}</span><button type="button" class="clear-img">✕</button>`;
        overlay.querySelector(".clear-img").addEventListener("click", (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          input.value = "";
          renderPreview(null);
        });
        drop.appendChild(img);
        drop.appendChild(overlay);
      };

      input.addEventListener("change", () => {
        if (input.files && input.files[0]) renderPreview(input.files[0]);
      });
      drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("dragover"); });
      drop.addEventListener("dragleave", () => drop.classList.remove("dragover"));
      drop.addEventListener("drop", (e) => {
        e.preventDefault();
        drop.classList.remove("dragover");
        if (e.dataTransfer.files && e.dataTransfer.files[0]) renderPreview(e.dataTransfer.files[0]);
      });
    }

    bindDropzone("startDrop", "startInput", "startFile");
    bindDropzone("endDrop", "endInput", "endFile");

    function updateStepper(currentStep, status) {
      const idx = STEP_ORDER.indexOf(currentStep);
      document.querySelectorAll(".step-item").forEach((item) => {
        const sIdx = STEP_ORDER.indexOf(item.dataset.step);
        item.classList.remove("active", "done", "error");
        if (status === "failed" && sIdx === idx) item.classList.add("error");
        else if (status === "completed" || (idx > -1 && sIdx < idx)) item.classList.add("done");
        else if (sIdx === idx) item.classList.add("active");
      });
    }

    function renderSelectedJob(job) {
      if (!job) return;
      if (job.email) el("emailBadge").textContent = job.email;
      if (job.credits !== null && job.credits !== undefined) el("creditBadge").textContent = job.credits;
      el("timerBadge").textContent = `${job.elapsed || 0}s`;
      updateStepper(job.step, job.status);

      const box = el("consoleBox");
      box.innerHTML = (job.logs || []).map((line) => {
        const isErr = line.includes("HATA:");
        return `<div class="console-line ${isErr ? "err" : ""}">${escapeHtml(line)}</div>`;
      }).join("") || "<div>[hazir] Bekleniyor...</div>";
      box.scrollTop = box.scrollHeight;

      const vid = el("resultVideo");
      if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
        el("emptyStage").classList.add("hidden");
        el("loadingStage").classList.add("hidden");
        const targetSrc = job.local_videos[0];
        if (vid.getAttribute("data-src") !== targetSrc) {
          vid.setAttribute("data-src", targetSrc);
          vid.muted = true;
          vid.controls = true;
          vid.src = targetSrc;
          vid.load();
          vid.play().catch(() => {});
        }
        vid.classList.remove("hidden");
        el("stageDownloadBtn").href = targetSrc;
        el("stageDownloadBtn").classList.remove("hidden");
      } else if (job.status === "failed") {
        vid.classList.add("hidden");
        el("stageDownloadBtn").classList.add("hidden");
        el("emptyStage").classList.add("hidden");
        el("loadingStage").classList.remove("hidden");
        el("loadingTitle").textContent = "Islem Basarisiz";
        el("loadingSub").textContent = job.error || "Bilinmeyen hata";
      } else {
        vid.classList.add("hidden");
        el("stageDownloadBtn").classList.add("hidden");
        el("emptyStage").classList.add("hidden");
        el("loadingStage").classList.remove("hidden");
        el("loadingTitle").textContent = job.step_label || "Isleniyor...";
        el("loadingSub").textContent = job.step === "polling"
          ? `Sunucu render ediyor... (${job.poll_elapsed || 0} sn)`
          : "Islem adimlari canli takip ediliyor.";
      }
    }

    function renderTaskCards(jobs) {
      const list = el("taskList");
      if (!jobs.length) {
        list.innerHTML = `<div style="font-size:11.5px;color:var(--text-muted);padding:4px;">Henuz gorev yok.</div>`;
        return;
      }
      list.innerHTML = jobs.map((j) => `
        <div class="task-card ${j.id === state.selectedJobId ? "selected" : ""}" data-job-id="${j.id}">
          <div class="task-top">
            <div class="meta-tags">
              <span class="tag ${j.status}">${j.status}</span>
              <span class="tag">${escapeHtml(j.mode_label)}</span>
              <span class="tag">${escapeHtml(j.resolution)}</span>
              <span class="tag">${j.duration}sn</span>
              <span class="tag">${j.elapsed || 0}s</span>
            </div>
            <button type="button" class="copy-btn" data-copy-id="${j.id}">Kopyala</button>
          </div>
          <div class="task-prompt-row">
            <div class="task-prompt" title="${escapeHtml(j.prompt)}">${escapeHtml(j.prompt)}</div>
          </div>
        </div>
      `).join("");

      list.querySelectorAll(".task-card").forEach((card) => {
        card.addEventListener("click", (e) => {
          if (e.target.closest(".copy-btn")) return;
          state.selectedJobId = card.dataset.jobId;
          const job = state.jobs.find((x) => x.id === state.selectedJobId);
          renderSelectedJob(job);
          renderTaskCards(state.jobs);
        });
      });

      list.querySelectorAll(".copy-btn").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const job = state.jobs.find((x) => x.id === btn.dataset.copyId);
          if (job) copyText(job.prompt, btn);
        });
      });
    }

    function renderGallery(jobs) {
      const done = jobs.filter((j) => j.status === "completed" && j.local_videos && j.local_videos.length);
      el("galleryCount").textContent = String(done.length);
      const grid = el("galleryGrid");
      if (!done.length) {
        grid.innerHTML = `<div style="font-size:13px;color:var(--text-muted);padding:16px;">Tamamlanan videolar burada listelenecek.</div>`;
        return;
      }
      grid.innerHTML = done.map((j) => `
        <article class="gallery-card">
          <div class="gallery-media">
            <video src="${j.local_videos[0]}" controls muted loop playsinline preload="metadata"></video>
          </div>
          <div class="gallery-body">
            <div class="meta-tags">
              <span class="tag completed">${escapeHtml(j.resolution)}</span>
              <span class="tag">${j.duration} sn</span>
              <span class="tag">${escapeHtml(j.ratio)}</span>
              <span class="tag">${escapeHtml(j.mode_label)}</span>
            </div>
            <div class="gallery-prompt" title="${escapeHtml(j.prompt)}">${escapeHtml(j.prompt)}</div>
            <div class="gallery-actions">
              <button type="button" class="copy-btn" data-gallery-copy="${j.id}">Prompt Kopyala</button>
              <a class="btn-ghost" href="${j.local_videos[0]}" download>MP4 Indir</a>
            </div>
          </div>
        </article>
      `).join("");

      grid.querySelectorAll("[data-gallery-copy]").forEach((btn) => {
        btn.addEventListener("click", () => {
          const job = state.jobs.find((x) => x.id === btn.dataset.galleryCopy);
          if (job) copyText(job.prompt, btn);
        });
      });
    }

    async function syncJobs() {
      try {
        const res = await fetch("/api/jobs");
        const data = await res.json();
        const jobs = data.jobs || [];
        state.jobs = jobs;

        const activeJobs = jobs.filter((j) => j.status === "running" || j.status === "queued");
        el("activeCount").textContent = String(activeJobs.length);

        if (!state.selectedJobId && jobs.length) {
          state.selectedJobId = (activeJobs[0] || jobs[0]).id;
        }
        const selected = jobs.find((j) => j.id === state.selectedJobId) || jobs[0];
        if (selected) {
          state.selectedJobId = selected.id;
          renderSelectedJob(selected);
        }

        renderTaskCards(jobs);
        renderGallery(jobs);

        if (!activeJobs.length && state.pollTimer) {
          clearInterval(state.pollTimer);
          state.pollTimer = null;
        }
      } catch (err) {
        console.error(err);
      }
    }

    function ensurePolling() {
      if (!state.pollTimer) {
        state.pollTimer = setInterval(syncJobs, 1500);
      }
    }

    el("genForm").addEventListener("submit", async (e) => {
      e.preventDefault();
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
      if (!res.ok) {
        alert(data.error || "Istek baslatilamadi.");
        return;
      }
      state.selectedJobId = data.job_id;
      await syncJobs();
      ensurePolling();
    });

    // Hydrate runtime state immediately on page load / refresh
    window.addEventListener("DOMContentLoaded", async () => {
      await syncJobs();
      if (state.jobs.some((j) => j.status === "running" || j.status === "queued")) {
        ensurePolling();
      }
    });
  </script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(HTML_PAGE, proxy_default=kling3IO.PROXY_MODE)


@app.route("/api/generate", methods=["POST"])
def api_generate():
    prompt = (request.form.get("prompt") or "hello").strip()
    resolution = request.form.get("resolution", "480P")
    duration = int(request.form.get("duration", 6))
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
            "step_label": "Baslatiliyor...",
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
        args=(
            job_id,
            prompt,
            resolution,
            duration,
            ratio,
            use_proxy,
            start_file_data,
            end_file_data,
        ),
        daemon=True,
    )
    t.start()
    return jsonify({"job_id": job_id})


@app.route("/api/jobs")
def api_jobs_list():
    with JOBS_LOCK:
        items = [serialize_job(j) for j in JOBS.values()]
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return jsonify({"jobs": items})


@app.route("/api/jobs/<job_id>")
def api_job_status(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Job bulunamadi"}), 404
        return jsonify(serialize_job(job))


@app.route("/videos/<path:filename>")
def serve_video(filename):
    return send_from_directory(BASE_DIR, filename)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
