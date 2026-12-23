import json
import threading
import time
import uuid
from pathlib import Path
from flask import Flask, jsonify, render_template_string, request, send_from_directory

import kling3IO

app = Flask(__name__)
BASE_DIR = Path(__file__).resolve().parent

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


def run_generation_job(
    job_id,
    mode,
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
        credits_data = credits_res.json()
        credits_val = credits_data.get("credits")
        update_job(job_id, credits=credits_val)
        append_log(job_id, f"Oturum acildi | Kredi: {credits_val}")

        # 7. Gorselleri yukle
        first_frame_url = None
        last_frame_url = None
        if mode in ("start", "start_end"):
            update_job(job_id, step="upload", step_label="Gorsel yukleniyor")
            if start_file_data:
                fname, ftype, fbytes = start_file_data
            else:
                fname, ftype, fbytes = kling3IO.load_image_payload(None)
            first_frame_url = kling3IO.upload_image(kling_session, headers, fname, ftype, fbytes)
            append_log(job_id, f"Start frame yuklendi: {fname}")

        if mode == "start_end":
            if end_file_data:
                fname, ftype, fbytes = end_file_data
            else:
                fname, ftype, fbytes = kling3IO.load_image_payload(None)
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

        # 9. Polling (5 sn aralikla)
        final_task = kling3IO.poll_video_task(kling_session, tz_headers, task_id=task_id, poll_interval=5)
        result_urls = final_task.get("resultUrls") or []
        if not result_urls:
            raise RuntimeError(f"Video sonucu bos dondu: {json.dumps(final_task, ensure_ascii=False)}")

        update_job(job_id, step="download", step_label="Video indiriliyor", result_urls=result_urls)
        append_log(job_id, f"Video hazir: {result_urls[0]}")

        local_videos = []
        for idx, u in enumerate(result_urls, start=1):
            suffix = f"_{idx}" if len(result_urls) > 1 else ""
            out_name = f"{task_id}{suffix}.mp4"
            out_file = BASE_DIR / out_name
            kling3IO.download_video(kling_session, ua, u, out_file)
            local_videos.append(f"/videos/{out_name}")
            append_log(job_id, f"Dosya indirildi: {out_name}")

        # Kalan krediyi guncelle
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
            local_videos=local_videos,
        )
    except Exception as exc:
        append_log(job_id, f"HATA: {exc}")
        update_job(job_id, status="failed", step="error", step_label="Hata olustu", error=str(exc))


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Kling3 Studio — Wan 3.0 Cinema</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@400;500;600;700&family=Syne:wght@600;700;800&display=swap" rel="stylesheet" />
  <style>
    :root {
      --bg-void: #07080c;
      --bg-panel: rgba(15, 17, 25, 0.84);
      --bg-elevated: rgba(24, 27, 39, 0.78);
      --border-subtle: rgba(255, 255, 255, 0.08);
      --border-strong: rgba(255, 255, 255, 0.16);
      --text-primary: #f4f5f8;
      --text-secondary: #98a0b3;
      --text-muted: #60677a;
      --accent: #e8b86d;
      --accent-glow: rgba(232, 184, 109, 0.25);
      --accent-2: #6875f5;
      --success: #34d399;
      --danger: #f87171;
      --radius-lg: 20px;
      --radius-md: 14px;
      --radius-sm: 10px;
      --font-display: 'Syne', sans-serif;
      --font-sans: 'Plus Jakarta Sans', -apple-system, BlinkMacSystemFont, sans-serif;
      --font-mono: 'JetBrains Mono', monospace;
    }

    * {
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }

    body {
      min-height: 100vh;
      background-color: var(--bg-void);
      background-image:
        radial-gradient(ellipse 70% 50% at 15% -10%, rgba(232, 184, 109, 0.11), transparent 60%),
        radial-gradient(ellipse 60% 50% at 90% 10%, rgba(104, 117, 245, 0.11), transparent 60%),
        radial-gradient(circle at 50% 100%, rgba(232, 184, 109, 0.05), transparent 50%);
      color: var(--text-primary);
      font-family: var(--font-sans);
      -webkit-font-smoothing: antialiased;
      line-height: 1.5;
    }

    .shell {
      max-width: 1440px;
      margin: 0 auto;
      padding: 10px 18px 12px;
      height: 100vh;
      overflow: hidden;
      display: flex;
      flex-direction: column;
    }

    /* Top Header */
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding-bottom: 8px;
      margin-bottom: 10px;
      border-bottom: 1px solid var(--border-subtle);
      flex-wrap: wrap;
      flex-shrink: 0;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 14px;
    }

    .brand-mark {
      width: 40px;
      height: 40px;
      border-radius: 12px;
      background: linear-gradient(135deg, var(--accent) 0%, #c88a36 100%);
      display: grid;
      place-items: center;
      color: #0b0c10;
      font-family: var(--font-display);
      font-weight: 800;
      font-size: 18px;
      box-shadow: 0 8px 24px var(--accent-glow);
    }

    .brand-text h1 {
      font-family: var(--font-display);
      font-size: 20px;
      font-weight: 700;
      letter-spacing: -0.02em;
      line-height: 1.15;
    }

    .brand-text span {
      font-size: 12px;
      color: var(--text-secondary);
      letter-spacing: 0.04em;
      text-transform: uppercase;
    }

    .status-strip {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }

    .chip {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 7px 13px;
      border-radius: 999px;
      background: var(--bg-panel);
      border: 1px solid var(--border-subtle);
      font-size: 12px;
      color: var(--text-secondary);
      font-family: var(--font-mono);
      backdrop-filter: blur(12px);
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
      box-shadow: 0 0 10px var(--success);
    }

    .chip.amber strong {
      color: var(--accent);
      font-weight: 600;
    }

    /* Main Grid */
    .studio-grid {
      display: grid;
      grid-template-columns: 400px 1fr;
      gap: 14px;
      align-items: stretch;
      flex: 1;
      min-height: 0;
    }

    @media (max-width: 1040px) {
      .shell {
        height: auto;
        overflow-x: hidden;
        overflow-y: visible;
        padding: 12px;
      }
      .studio-grid {
        grid-template-columns: minmax(0, 1fr);
      }
      .cinema-screen {
        flex: none;
        aspect-ratio: 16 / 9;
        min-height: 210px;
      }
    }

    .panel {
      background: var(--bg-panel);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-lg);
      backdrop-filter: blur(18px);
      padding: 14px;
      box-shadow: 0 24px 60px rgba(0, 0, 0, 0.45);
      min-height: 0;
      min-width: 0;
      max-width: 100%;
    }

    .section-label {
      font-size: 10px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--text-secondary);
      margin-bottom: 5px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }

    .field-group {
      margin-bottom: 9px;
    }

    /* Segmented Mode Tabs */
    .segmented {
      display: grid;
      grid-template-columns: repeat(3, 1fr);
      gap: 6px;
      padding: 5px;
      background: rgba(8, 9, 14, 0.8);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
    }

    .seg-btn {
      appearance: none;
      border: 0;
      background: transparent;
      color: var(--text-secondary);
      font-family: var(--font-sans);
      font-size: 12px;
      font-weight: 600;
      padding: 6px 6px;
      border-radius: 10px;
      cursor: pointer;
      transition: all 0.18s ease;
    }

    .seg-btn:hover {
      color: var(--text-primary);
    }

    .seg-btn.active {
      background: linear-gradient(135deg, rgba(232, 184, 109, 0.18), rgba(232, 184, 109, 0.07));
      color: var(--accent);
      border: 1px solid rgba(232, 184, 109, 0.35);
      box-shadow: 0 4px 16px rgba(0, 0, 0, 0.25);
    }

    /* Upload Dropzones */
    .frames-grid {
      display: grid;
      grid-template-columns: 1fr;
      gap: 12px;
    }

    .frames-grid.dual {
      grid-template-columns: 1fr 1fr;
    }

    @media (max-width: 520px) {
      .frames-grid.dual {
        grid-template-columns: 1fr;
      }
    }

    .dropzone {
      position: relative;
      border: 1px dashed var(--border-strong);
      border-radius: var(--radius-md);
      background: rgba(10, 12, 18, 0.65);
      min-height: 66px;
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

    .dropzone:hover,
    .dropzone.dragover {
      border-color: var(--accent);
      background: rgba(232, 184, 109, 0.05);
    }

    .dropzone input[type="file"] {
      display: none;
    }

    .dropzone-icon {
      width: 34px;
      height: 34px;
      border-radius: 10px;
      background: rgba(255, 255, 255, 0.05);
      display: grid;
      place-items: center;
      color: var(--accent);
      margin-bottom: 8px;
      font-size: 16px;
    }

    .dropzone-title {
      font-size: 13px;
      font-weight: 600;
      color: var(--text-primary);
    }

    .dropzone-sub {
      font-size: 11px;
      color: var(--text-muted);
      margin-top: 2px;
    }

    .dropzone img.preview-img {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: cover;
      border-radius: var(--radius-md);
    }

    .preview-overlay {
      position: absolute;
      inset: auto 8px 8px 8px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 6px 10px;
      border-radius: 8px;
      background: rgba(7, 8, 12, 0.82);
      backdrop-filter: blur(8px);
      font-size: 11px;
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

    /* Textarea */
    textarea {
      width: 100%;
      min-height: 54px;
      height: 58px;
      resize: vertical;
      background: rgba(8, 9, 14, 0.85);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      color: var(--text-primary);
      font-family: var(--font-sans);
      font-size: 13px;
      padding: 8px 10px;
      outline: none;
      transition: border-color 0.2s ease, box-shadow 0.2s ease;
    }

    textarea:focus {
      border-color: rgba(232, 184, 109, 0.55);
      box-shadow: 0 0 0 3px rgba(232, 184, 109, 0.12);
    }

    /* Pills & Selectors */
    .pill-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }

    .pill {
      appearance: none;
      border: 1px solid var(--border-subtle);
      background: rgba(10, 12, 18, 0.8);
      color: var(--text-secondary);
      font-family: var(--font-mono);
      font-size: 11.5px;
      font-weight: 500;
      padding: 5px 10px;
      border-radius: var(--radius-sm);
      cursor: pointer;
      transition: all 0.15s ease;
    }

    .pill:hover {
      border-color: var(--border-strong);
      color: var(--text-primary);
    }

    .pill.active {
      background: rgba(232, 184, 109, 0.16);
      border-color: rgba(232, 184, 109, 0.5);
      color: var(--accent);
    }

    .split-row {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 14px;
    }

    .range-wrap {
      display: flex;
      align-items: center;
      gap: 10px;
      background: rgba(8, 9, 14, 0.8);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      padding: 7px 12px;
    }

    input[type="range"] {
      flex: 1;
      accent-color: var(--accent);
      cursor: pointer;
    }

    .range-val {
      font-family: var(--font-mono);
      font-size: 13px;
      font-weight: 600;
      color: var(--accent);
      min-width: 44px;
      text-align: right;
    }

    .cost-badge {
      font-family: var(--font-mono);
      font-size: 11px;
      color: var(--accent);
    }

    /* Switch */
    .toggle-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 8px 12px;
      background: rgba(8, 9, 14, 0.72);
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      margin-bottom: 12px;
    }

    .toggle-info strong {
      display: block;
      font-size: 13px;
      font-weight: 600;
    }

    .toggle-info span {
      font-size: 11px;
      color: var(--text-muted);
      font-family: var(--font-mono);
    }

    .switch {
      position: relative;
      width: 44px;
      height: 24px;
      flex-shrink: 0;
    }

    .switch input {
      opacity: 0;
      width: 0;
      height: 0;
    }

    .slider {
      position: absolute;
      inset: 0;
      background: rgba(255, 255, 255, 0.12);
      border-radius: 999px;
      cursor: pointer;
      transition: 0.2s;
    }

    .slider::before {
      content: "";
      position: absolute;
      height: 18px;
      width: 18px;
      left: 3px;
      bottom: 3px;
      background: #fff;
      border-radius: 50%;
      transition: 0.2s;
    }

    .switch input:checked + .slider {
      background: var(--accent);
    }

    .switch input:checked + .slider::before {
      transform: translateX(20px);
      background: #090a0f;
    }

    /* Primary Button */
    .generate-btn {
      width: 100%;
      border: 0;
      border-radius: var(--radius-md);
      padding: 12px 18px;
      background: linear-gradient(135deg, #f1c77e 0%, #d89b44 100%);
      color: #0b0c10;
      font-family: var(--font-display);
      font-size: 14.5px;
      font-weight: 700;
      letter-spacing: 0.01em;
      cursor: pointer;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 10px;
      box-shadow: 0 12px 30px rgba(232, 184, 109, 0.25);
      transition: transform 0.15s ease, box-shadow 0.2s ease, opacity 0.2s ease;
    }

    .generate-btn:hover:not(:disabled) {
      transform: translateY(-1px);
      box-shadow: 0 16px 36px rgba(232, 184, 109, 0.35);
    }

    .generate-btn:disabled {
      opacity: 0.55;
      cursor: not-allowed;
    }

    /* Right Cinema Stage */
    .stage-panel {
      display: flex;
      flex-direction: column;
      gap: 10px;
      min-height: 0;
    }

    .cinema-screen {
      position: relative;
      width: 100%;
      flex: 1;
      min-height: 180px;
      border-radius: var(--radius-md);
      background:
        radial-gradient(circle at 50% 45%, rgba(232, 184, 109, 0.07), transparent 65%),
        #050609;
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

    .empty-stage {
      text-align: center;
      padding: 28px;
      max-width: 420px;
    }

    .empty-badge {
      display: inline-block;
      padding: 5px 12px;
      border-radius: 999px;
      border: 1px solid rgba(232, 184, 109, 0.3);
      background: rgba(232, 184, 109, 0.08);
      color: var(--accent);
      font-family: var(--font-mono);
      font-size: 11px;
      margin-bottom: 12px;
    }

    .empty-stage h2 {
      font-family: var(--font-display);
      font-size: 22px;
      font-weight: 700;
      margin-bottom: 6px;
      letter-spacing: -0.02em;
    }

    .empty-stage p {
      font-size: 13.5px;
      color: var(--text-secondary);
    }

    .loader-ring {
      width: 46px;
      height: 46px;
      border-radius: 50%;
      border: 3px solid rgba(255, 255, 255, 0.1);
      border-top-color: var(--accent);
      animation: spin 0.9s linear infinite;
      margin: 0 auto 14px;
    }

    @keyframes spin {
      to { transform: rotate(360deg); }
    }

    /* Progress Stepper */
    .stepper {
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 8px;
    }

    @media (max-width: 640px) {
      .stepper {
        grid-template-columns: repeat(2, 1fr);
      }
    }

    .step-item {
      padding: 10px 12px;
      border-radius: var(--radius-sm);
      background: rgba(8, 9, 14, 0.72);
      border: 1px solid var(--border-subtle);
      font-size: 11.5px;
      color: var(--text-muted);
      transition: all 0.2s ease;
    }

    .step-item strong {
      display: block;
      font-family: var(--font-mono);
      font-size: 10px;
      margin-bottom: 2px;
      opacity: 0.75;
    }

    .step-item.active {
      border-color: rgba(232, 184, 109, 0.55);
      background: rgba(232, 184, 109, 0.08);
      color: var(--accent);
    }

    .step-item.done {
      border-color: rgba(52, 211, 153, 0.35);
      color: var(--success);
    }

    .step-item.error {
      border-color: rgba(248, 113, 113, 0.45);
      color: var(--danger);
    }

    /* Result Actions & Console */
    .action-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
      padding: 12px 14px;
      border-radius: var(--radius-md);
      background: rgba(8, 9, 14, 0.78);
      border: 1px solid var(--border-subtle);
    }

    .url-text {
      font-family: var(--font-mono);
      font-size: 11.5px;
      color: var(--text-secondary);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      min-width: 0;
      flex: 1 1 200px;
      max-width: 100%;
    }

    .btn-ghost {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 8px 14px;
      border-radius: var(--radius-sm);
      border: 1px solid rgba(232, 184, 109, 0.4);
      background: rgba(232, 184, 109, 0.12);
      color: var(--accent);
      font-size: 12.5px;
      font-weight: 600;
      text-decoration: none;
      cursor: pointer;
    }

    .btn-ghost:hover {
      background: rgba(232, 184, 109, 0.22);
    }

    .console-box {
      background: #05060a;
      border: 1px solid var(--border-subtle);
      border-radius: var(--radius-md);
      padding: 8px 10px;
      font-family: var(--font-mono);
      font-size: 11px;
      line-height: 1.45;
      color: #a9b2c6;
      height: 76px;
      overflow-y: auto;
      overflow-x: hidden;
      overflow-wrap: anywhere;
      word-break: break-word;
      flex-shrink: 0;
      max-width: 100%;
    }

    .console-line.err {
      color: var(--danger);
    }

    .hidden {
      display: none !important;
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

      <div class="status-strip">
        <div class="chip" id="accountChip">
          <span class="dot"></span>
          <span id="emailBadge">Yeni oturum hazir</span>
        </div>
        <div class="chip amber" id="creditChip">
          Kredi: <strong id="creditBadge">—</strong>
        </div>
        <div class="chip" id="timerChip">
          Sure: <strong id="timerBadge">0s</strong>
        </div>
      </div>
    </header>

    <main class="studio-grid">
      <!-- Left Control Deck -->
      <section class="panel">
        <form id="genForm">
          <div class="field-group">
            <div class="section-label">
              <span>Uretim Modu</span>
            </div>
            <div class="segmented" id="modeTabs">
              <button type="button" class="seg-btn" data-mode="txt2vid">Text to Video</button>
              <button type="button" class="seg-btn active" data-mode="start">Start Frame</button>
              <button type="button" class="seg-btn" data-mode="start_end">Start + End</button>
            </div>
          </div>

          <div class="field-group" id="framesGroup">
            <div class="section-label">
              <span>Referans Kareler</span>
              <span style="font-size:10px;color:var(--text-muted)">Bos birakilirsa otomatik PNG</span>
            </div>
            <div class="frames-grid" id="framesGrid">
              <label class="dropzone" id="startDrop">
                <input type="file" id="startInput" accept="image/*" />
                <div class="dropzone-icon">+</div>
                <div class="dropzone-title">Start Frame</div>
                <div class="dropzone-sub">Surukle veya sec</div>
              </label>

              <label class="dropzone hidden" id="endDrop">
                <input type="file" id="endInput" accept="image/*" />
                <div class="dropzone-icon">+</div>
                <div class="dropzone-title">End Frame</div>
                <div class="dropzone-sub">Surukle veya sec</div>
              </label>
            </div>
          </div>

          <div class="field-group">
            <div class="section-label">
              <span>Sahne Promptu</span>
            </div>
            <textarea id="promptInput" placeholder="Sahneyi, kamera hareketini ve atmosferi tarif et...">hello</textarea>
          </div>

          <div class="field-group">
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

          <div class="field-group">
            <div class="section-label">
              <span>Sure (Saniye)</span>
            </div>
            <div class="range-wrap">
              <input type="range" id="durationSlider" min="2" max="15" value="6" />
              <span class="range-val" id="durationVal">6 sn</span>
            </div>
          </div>

          <div class="field-group">
            <div class="section-label">
              <span>En / Boy Orani</span>
            </div>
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

      <!-- Right Cinema Stage -->
      <section class="panel stage-panel">
        <div class="cinema-screen" id="cinemaScreen">
          <div class="empty-stage" id="emptyStage">
            <div class="empty-badge">WAN 3.0 STANDARD</div>
            <h2>Sinematik Video Sahnesi</h2>
            <p>Sol panelden modunu ve parametrelerini sec; her uretimde yeni hesap ve proxy hattiyla videon burada oynatilir.</p>
          </div>
          <div class="empty-stage hidden" id="loadingStage">
            <div class="loader-ring"></div>
            <h2 id="loadingTitle">Hazirlaniyor...</h2>
            <p id="loadingSub">Otomatik mail ve OTP dogrulamasi baslatildi.</p>
          </div>
          <video id="resultVideo" class="hidden" controls autoplay muted loop playsinline></video>
        </div>

        <div class="stepper" id="stepper">
          <div class="step-item" data-step="auth"><strong>01</strong>Mail & OTP</div>
          <div class="step-item" data-step="upload"><strong>02</strong>Gorsel</div>
          <div class="step-item" data-step="submit"><strong>03</strong>Istek</div>
          <div class="step-item" data-step="polling"><strong>04</strong>Render</div>
          <div class="step-item" data-step="done"><strong>05</strong>Indirildi</div>
        </div>

        <div class="action-bar hidden" id="actionBar">
          <div class="url-text" id="resultUrlText"></div>
          <a class="btn-ghost" id="downloadBtn" href="#" download>MP4 Indir</a>
        </div>

        <div>
          <div class="section-label">
            <span>Canli Islem Gunlugu</span>
          </div>
          <div class="console-box" id="consoleBox">
            <div>[hazir] Studyo baslatildi. Parametreleri secip uretimi baslatabilirsiniz.</div>
          </div>
        </div>
      </section>
    </main>
  </div>

  <script>
    const state = {
      mode: "start",
      resolution: "480P",
      ratio: "adaptive",
      duration: 6,
      startFile: null,
      endFile: null,
      pollTimer: null,
    };

    const RATES = { "480P": 7, "720P": 13, "1080P": 25 };
    const STEP_ORDER = ["auth", "upload", "submit", "polling", "download", "done"];

    const el = (id) => document.getElementById(id);

    function updateCostEstimate() {
      const rate = RATES[state.resolution] || 7;
      el("costEstimate").textContent = `${state.duration * rate} kredi (${state.duration} sn x ${rate})`;
    }

    // Mode tabs
    el("modeTabs").addEventListener("click", (e) => {
      const btn = e.target.closest(".seg-btn");
      if (!btn) return;
      state.mode = btn.dataset.mode;
      document.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));

      if (state.mode === "txt2vid") {
        el("framesGroup").classList.add("hidden");
      } else {
        el("framesGroup").classList.remove("hidden");
        const isDual = state.mode === "start_end";
        el("endDrop").classList.toggle("hidden", !isDual);
        el("framesGrid").classList.toggle("dual", isDual);
      }
    });

    // Resolution pills
    el("resPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.resolution = btn.dataset.res;
      el("resPills").querySelectorAll(".pill").forEach((b) => b.classList.toggle("active", b === btn));
      updateCostEstimate();
    });

    // Ratio pills
    el("ratioPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.ratio = btn.dataset.ratio;
      el("ratioPills").querySelectorAll(".pill").forEach((b) => b.classList.toggle("active", b === btn));
    });

    // Duration slider
    el("durationSlider").addEventListener("input", (e) => {
      state.duration = Number(e.target.value);
      el("durationVal").textContent = `${state.duration} sn`;
      updateCostEstimate();
    });

    // Dropzones
    function bindDropzone(dropId, inputId, stateKey, titleLabel) {
      const drop = el(dropId);
      const input = el(inputId);

      const renderPreview = (file) => {
        state[stateKey] = file;
        drop.querySelectorAll("img.preview-img, .preview-overlay").forEach((n) => n.remove());
        if (!file) return;
        const url = URL.createObjectURL(file);
        const img = document.createElement("img");
        img.src = url;
        img.className = "preview-img";
        const overlay = document.createElement("div");
        overlay.className = "preview-overlay";
        overlay.innerHTML = `<span>${file.name.slice(0, 18)}</span><button type="button" class="clear-img">✕</button>`;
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

      drop.addEventListener("dragover", (e) => {
        e.preventDefault();
        drop.classList.add("dragover");
      });
      drop.addEventListener("dragleave", () => drop.classList.remove("dragover"));
      drop.addEventListener("drop", (e) => {
        e.preventDefault();
        drop.classList.remove("dragover");
        if (e.dataTransfer.files && e.dataTransfer.files[0]) {
          renderPreview(e.dataTransfer.files[0]);
        }
      });
    }

    bindDropzone("startDrop", "startInput", "startFile", "Start Frame");
    bindDropzone("endDrop", "endInput", "endFile", "End Frame");

    function updateStepper(currentStep, status) {
      const idx = STEP_ORDER.indexOf(currentStep);
      document.querySelectorAll(".step-item").forEach((item) => {
        const s = item.dataset.step;
        const sIdx = STEP_ORDER.indexOf(s);
        item.classList.remove("active", "done", "error");
        if (status === "failed" && sIdx === idx) {
          item.classList.add("error");
        } else if (status === "completed" || (idx > -1 && sIdx < idx)) {
          item.classList.add("done");
        } else if (sIdx === idx) {
          item.classList.add("active");
        }
      });
    }

    function renderLogs(logs) {
      const box = el("consoleBox");
      box.innerHTML = logs
        .map((line) => {
          const isErr = line.includes("HATA:");
          return `<div class="console-line ${isErr ? "err" : ""}">${line.replace(/</g, "&lt;")}</div>`;
        })
        .join("");
      box.scrollTop = box.scrollHeight;
    }

    async function pollJob(jobId) {
      try {
        const res = await fetch(`/api/jobs/${jobId}`);
        const job = await res.json();

        if (job.email) el("emailBadge").textContent = job.email;
        if (job.credits !== null && job.credits !== undefined) el("creditBadge").textContent = job.credits;
        el("timerBadge").textContent = `${job.elapsed || 0}s`;
        if (job.logs && job.logs.length) renderLogs(job.logs);

        updateStepper(job.step, job.status);
        el("loadingTitle").textContent = job.step_label || "Isleniyor...";
        el("loadingSub").textContent =
          job.step === "polling"
            ? `Sunucu render ediyor... (${job.poll_elapsed || 0} sn)`
            : "Islem adimlari canli olarak takip ediliyor.";

        if (job.status === "completed") {
          clearInterval(state.pollTimer);
          el("submitBtn").disabled = false;
          el("loadingStage").classList.add("hidden");
          el("emptyStage").classList.add("hidden");

          const localSrc = (job.local_videos && job.local_videos[0]) || "";
          const remoteUrl = (job.result_urls && job.result_urls[0]) || "";

          if (localSrc) {
            const vid = el("resultVideo");
            vid.muted = true;
            vid.controls = true;
            vid.src = localSrc;
            vid.classList.remove("hidden");
            vid.load();
            vid.play().catch(() => {});
            el("downloadBtn").href = localSrc;
          }
          el("resultUrlText").textContent = remoteUrl;
          el("actionBar").classList.remove("hidden");
        } else if (job.status === "failed") {
          clearInterval(state.pollTimer);
          el("submitBtn").disabled = false;
          el("loadingTitle").textContent = "Islem Basarisiz";
          el("loadingSub").textContent = job.error || "Bilinmeyen hata";
        }
      } catch (err) {
        console.error(err);
      }
    }

    el("genForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (state.pollTimer) clearInterval(state.pollTimer);

      const fd = new FormData();
      fd.append("mode", state.mode);
      fd.append("prompt", el("promptInput").value.trim() || "hello");
      fd.append("resolution", state.resolution);
      fd.append("duration", String(state.duration));
      fd.append("ratio", state.ratio);
      fd.append("proxy_mode", el("proxyToggle").checked ? "1" : "0");
      if (state.startFile) fd.append("start_image", state.startFile);
      if (state.endFile) fd.append("end_image", state.endFile);

      el("submitBtn").disabled = true;
      el("emptyStage").classList.add("hidden");
      el("resultVideo").classList.add("hidden");
      el("actionBar").classList.add("hidden");
      el("loadingStage").classList.remove("hidden");
      el("loadingTitle").textContent = "Baslatiliyor...";
      el("loadingSub").textContent = "Yeni oturum ve proxy hazirlaniyor.";
      el("creditBadge").textContent = "—";
      el("timerBadge").textContent = "0s";

      const res = await fetch("/api/generate", { method: "POST", body: fd });
      const data = await res.json();
      if (!res.ok) {
        el("submitBtn").disabled = false;
        el("loadingTitle").textContent = "Hata";
        el("loadingSub").textContent = data.error || "Istek reddedildi.";
        return;
      }

      pollJob(data.job_id);
      state.pollTimer = setInterval(() => pollJob(data.job_id), 1500);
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
    mode = request.form.get("mode", "start")
    if mode not in ("txt2vid", "start", "start_end"):
        return jsonify({"error": "Gecersiz mod"}), 400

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

    job_id = str(uuid.uuid4())
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "step": "auth",
            "step_label": "Baslatiliyor...",
            "started_at": time.time(),
            "poll_started_at": None,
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
            mode,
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


@app.route("/api/jobs/<job_id>")
def api_job_status(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Job bulunamadi"}), 404
        payload = dict(job)
        payload["logs"] = list(job["logs"])
        payload["elapsed"] = int(time.time() - job["started_at"])
        if job.get("poll_started_at"):
            payload["poll_elapsed"] = int(time.time() - job["poll_started_at"])
        else:
            payload["poll_elapsed"] = 0
        return jsonify(payload)


@app.route("/videos/<path:filename>")
def serve_video(filename):
    return send_from_directory(BASE_DIR, filename)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
