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


# ---------------------------------------------------------------------------
# UI  ·  Kling3 Studio — Neon Editorial Cinema (fully re-designed shell)
# ---------------------------------------------------------------------------
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="color-scheme" content="dark light" />
  <title>Kling3 Studio — Wan 3.0</title>
  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&family=Inter+Tight:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet" />
  <style>
    /* ============================================================
       1. DESIGN TOKENS  (dark + light)
       ============================================================ */
    :root {
      --noise-op: 0.035;
      --r-xl: 26px;
      --r-lg: 20px;
      --r-md: 14px;
      --r-sm: 10px;
      --r-pill: 999px;

      --font-serif: 'Instrument Serif', Georgia, serif;
      --font-sans: 'Inter Tight', -apple-system, BlinkMacSystemFont, sans-serif;
      --font-mono: 'JetBrains Mono', ui-monospace, monospace;

      --ease: cubic-bezier(.22, .61, .36, 1);
      --dur: .42s;

      --sheet: 1320px;
    }

    html[data-theme="dark"] {
      --bg: #07070a;
      --bg-2: #0c0d12;
      --surface: rgba(255, 255, 255, .035);
      --surface-2: rgba(255, 255, 255, .062);
      --surface-solid: #101116;
      --line: rgba(255, 255, 255, .09);
      --line-2: rgba(255, 255, 255, .18);
      --ink: #f4f4f7;
      --ink-2: #a2a4b0;
      --ink-3: #6a6c7a;
      --brand: #d8ff5e;
      --brand-ink: #0a0c04;
      --brand-soft: rgba(216, 255, 94, .13);
      --brand-line: rgba(216, 255, 94, .34);
      --accent-2: #8b7cff;
      --ok: #58d9a0;
      --warn: #ffcf5c;
      --bad: #ff7a7a;
      --glow: 0 0 0 1px rgba(216, 255, 94, .10), 0 26px 70px -22px rgba(216, 255, 94, .28);
      --shadow: 0 30px 80px -32px rgba(0, 0, 0, .95);
      --vignette: radial-gradient(120% 80% at 50% 0%, rgba(216,255,94,.06), transparent 62%),
                  radial-gradient(90% 60% at 100% 100%, rgba(139,124,255,.09), transparent 60%);
    }

    html[data-theme="light"] {
      --bg: #f6f6f3;
      --bg-2: #ffffff;
      --surface: rgba(15, 17, 22, .035);
      --surface-2: rgba(15, 17, 22, .06);
      --surface-solid: #ffffff;
      --line: rgba(15, 17, 22, .10);
      --line-2: rgba(15, 17, 22, .20);
      --ink: #14161c;
      --ink-2: #55596a;
      --ink-3: #8b8f9f;
      --brand: #2f5b00;
      --brand-ink: #eef7df;
      --brand-soft: rgba(47, 91, 0, .09);
      --brand-line: rgba(47, 91, 0, .26);
      --accent-2: #5a4bd8;
      --ok: #12855a;
      --warn: #9a6b00;
      --bad: #b92b2b;
      --glow: 0 0 0 1px rgba(47,91,0,.08), 0 24px 60px -26px rgba(47, 91, 0, .30);
      --shadow: 0 30px 70px -34px rgba(20, 22, 28, .38);
      --vignette: radial-gradient(120% 80% at 50% 0%, rgba(47,91,0,.06), transparent 62%),
                  radial-gradient(90% 60% at 100% 100%, rgba(90,75,216,.07), transparent 60%);
    }

    /* ============================================================
       2. RESET / BASE
       ============================================================ */
    *, *::before, *::after { box-sizing: border-box; }
    * { margin: 0; padding: 0; }

    html, body { height: 100%; }

    body {
      background: var(--bg);
      color: var(--ink);
      font-family: var(--font-sans);
      font-size: 14px;
      line-height: 1.5;
      -webkit-font-smoothing: antialiased;
      text-rendering: optimizeLegibility;
      overflow-x: hidden;
      transition: background-color var(--dur) var(--ease), color var(--dur) var(--ease);
    }

    /* film grain + vignette */
    body::before {
      content: "";
      position: fixed;
      inset: 0;
      background: var(--vignette);
      pointer-events: none;
      z-index: 0;
    }
    body::after {
      content: "";
      position: fixed;
      inset: 0;
      pointer-events: none;
      z-index: 0;
      opacity: var(--noise-op);
      background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='3'/%3E%3C/filter%3E%3Crect width='120' height='120' filter='url(%23n)'/%3E%3C/svg%3E");
      mix-blend-mode: overlay;
    }

    button, input, textarea, select { font: inherit; color: inherit; }
    button { background: none; border: 0; cursor: pointer; }
    a { color: inherit; text-decoration: none; }
    img, video { display: block; max-width: 100%; }

    ::selection { background: var(--brand); color: var(--brand-ink); }

    :focus-visible {
      outline: 2px solid var(--brand);
      outline-offset: 2px;
      border-radius: 6px;
    }

    /* scrollbars */
    .scroll::-webkit-scrollbar { width: 8px; height: 8px; }
    .scroll::-webkit-scrollbar-track { background: transparent; }
    .scroll::-webkit-scrollbar-thumb {
      background: var(--line-2);
      border-radius: 99px;
      border: 2px solid transparent;
      background-clip: content-box;
    }
    .scroll::-webkit-scrollbar-thumb:hover { background: var(--ink-3); background-clip: content-box; }

    /* ============================================================
       3. LAYOUT SHELL
       ============================================================ */
    .app {
      position: relative;
      z-index: 1;
      max-width: var(--sheet);
      margin: 0 auto;
      padding: clamp(14px, 2vw, 26px);
      display: flex;
      flex-direction: column;
      gap: clamp(14px, 1.6vw, 22px);
      min-height: 100dvh;
    }

    /* ============================================================
       4. HEADER
       ============================================================ */
    .hd {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      flex-wrap: wrap;
    }

    .hd__brand { display: flex; align-items: center; gap: 14px; min-width: 0; }

    .hd__mark {
      width: 44px; height: 44px;
      flex: 0 0 44px;
      border-radius: 13px;
      background: var(--brand);
      color: var(--brand-ink);
      display: grid;
      place-items: center;
      font-family: var(--font-sans);
      font-weight: 700;
      font-size: 15px;
      letter-spacing: -.03em;
      box-shadow: var(--glow);
      transition: transform var(--dur) var(--ease);
    }
    .hd__mark:hover { transform: rotate(-6deg) scale(1.04); }

    .hd__titles { min-width: 0; }
    .hd__title {
      font-family: var(--font-serif);
      font-weight: 400;
      font-size: clamp(20px, 2.4vw, 27px);
      letter-spacing: -.01em;
      line-height: 1.05;
      white-space: nowrap;
    }
    .hd__title em { font-style: italic; color: var(--brand); }
    .hd__sub {
      font-family: var(--font-mono);
      font-size: 10.5px;
      letter-spacing: .16em;
      text-transform: uppercase;
      color: var(--ink-3);
      margin-top: 3px;
    }

    .hd__tools { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

    /* stat pills */
    .stat {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      height: 38px;
      padding: 0 14px;
      border-radius: var(--r-pill);
      border: 1px solid var(--line);
      background: var(--surface);
      backdrop-filter: blur(14px);
      font-family: var(--font-mono);
      font-size: 11px;
      color: var(--ink-2);
      max-width: 100%;
      min-width: 0;
      transition: border-color .25s var(--ease), background .25s var(--ease);
    }
    .stat b { color: var(--ink); font-weight: 600; }
    .stat__dot {
      width: 6px; height: 6px; border-radius: 50%;
      background: var(--ok);
      box-shadow: 0 0 0 3px color-mix(in srgb, var(--ok) 22%, transparent);
      flex: 0 0 auto;
      animation: pulse 2.4s ease-in-out infinite;
    }
    @keyframes pulse {
      0%,100% { opacity: 1; transform: scale(1); }
      50% { opacity: .45; transform: scale(.82); }
    }
    .stat__txt { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }

    .theme-btn {
      width: 38px; height: 38px;
      border-radius: var(--r-pill);
      border: 1px solid var(--line);
      background: var(--surface);
      color: var(--ink-2);
      display: grid;
      place-items: center;
      flex: 0 0 auto;
      transition: all .25s var(--ease);
    }
    .theme-btn:hover { color: var(--brand); border-color: var(--brand-line); background: var(--brand-soft); transform: translateY(-1px); }
    .theme-btn svg { width: 17px; height: 17px; }
    html[data-theme="dark"] .theme-btn .i-sun { display: block; }
    html[data-theme="dark"] .theme-btn .i-moon { display: none; }
    html[data-theme="light"] .theme-btn .i-sun { display: none; }
    html[data-theme="light"] .theme-btn .i-moon { display: block; }

    /* ============================================================
       5. MAIN GRID
       ============================================================ */
    .stage {
      display: grid;
      grid-template-columns: minmax(320px, 372px) minmax(0, 1fr);
      gap: clamp(14px, 1.4vw, 20px);
      align-items: start;
      flex: 1;
      min-height: 0;
    }

    .card {
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: var(--r-xl);
      backdrop-filter: blur(22px);
      -webkit-backdrop-filter: blur(22px);
      box-shadow: var(--shadow);
      padding: clamp(16px, 1.6vw, 22px);
      min-width: 0;
      transition: background var(--dur) var(--ease), border-color var(--dur) var(--ease);
    }

    /* ============================================================
       6. LEFT — COMPOSER
       ============================================================ */
    .composer { display: flex; flex-direction: column; gap: 18px; }

    .composer__head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }
    .composer__kicker {
      font-family: var(--font-mono);
      font-size: 10px;
      letter-spacing: .18em;
      text-transform: uppercase;
      color: var(--ink-3);
    }
    .badge {
      font-family: var(--font-mono);
      font-size: 10px;
      letter-spacing: .04em;
      padding: 4px 10px;
      border-radius: var(--r-pill);
      border: 1px solid var(--brand-line);
      background: var(--brand-soft);
      color: var(--brand);
      white-space: nowrap;
      transition: all .3s var(--ease);
    }

    /* --- field groups --- */
    .field { display: flex; flex-direction: column; gap: 9px; }
    .field__top { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
    .field__label {
      font-size: 11.5px;
      font-weight: 600;
      letter-spacing: .04em;
      text-transform: uppercase;
      color: var(--ink-2);
    }
    .field__hint {
      font-family: var(--font-mono);
      font-size: 10.5px;
      color: var(--brand);
      white-space: nowrap;
    }

    /* --- frame dropzones --- */
    .frames { display: grid; grid-template-columns: 1fr 1fr; gap: 11px; }

    .frame {
      position: relative;
      border: 1px solid var(--line);
      border-radius: var(--r-lg);
      background: var(--surface-2);
      aspect-ratio: 4 / 3;
      min-height: 108px;
      display: grid;
      place-items: center;
      text-align: center;
      overflow: hidden;
      cursor: pointer;
      transition: border-color .28s var(--ease), background .28s var(--ease), transform .28s var(--ease);
    }
    .frame:hover { border-color: var(--brand-line); transform: translateY(-2px); }
    .frame.is-over {
      border-color: var(--brand);
      background: var(--brand-soft);
      transform: scale(.985);
    }
    .frame input[type="file"] { display: none; }

    .frame__empty {
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 7px;
      padding: 12px;
      pointer-events: none;
    }
    .frame__plus {
      width: 30px; height: 30px;
      border-radius: 9px;
      border: 1px solid var(--line-2);
      display: grid; place-items: center;
      color: var(--ink-2);
      font-size: 16px;
      line-height: 1;
      transition: all .25s var(--ease);
    }
    .frame:hover .frame__plus { border-color: var(--brand); color: var(--brand); background: var(--brand-soft); }
    .frame__name { font-size: 12.5px; font-weight: 600; }
    .frame__opt { font-family: var(--font-mono); font-size: 10px; color: var(--ink-3); }

    .frame__img {
      position: absolute; inset: 0;
      width: 100%; height: 100%;
      object-fit: cover;
    }
    .frame__bar {
      position: absolute;
      inset: auto 7px 7px 7px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 5px 9px;
      border-radius: 9px;
      background: rgba(0, 0, 0, .68);
      backdrop-filter: blur(10px);
      color: #fff;
      font-family: var(--font-mono);
      font-size: 9.5px;
      z-index: 2;
    }
    .frame__bar span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .frame__x {
      width: 18px; height: 18px;
      border-radius: 50%;
      background: rgba(255, 255, 255, .14);
      color: #fff;
      display: grid; place-items: center;
      font-size: 10px;
      flex: 0 0 auto;
      transition: background .2s var(--ease);
    }
    .frame__x:hover { background: var(--bad); }

    /* --- prompt --- */
    .prompt-wrap { position: relative; }
    textarea.prompt {
      width: 100%;
      min-height: 104px;
      resize: vertical;
      padding: 13px 14px;
      border-radius: var(--r-md);
      border: 1px solid var(--line);
      background: var(--surface-2);
      color: var(--ink);
      font-size: 13.5px;
      line-height: 1.55;
      outline: none;
      transition: border-color .25s var(--ease), box-shadow .25s var(--ease), background .25s var(--ease);
    }
    textarea.prompt::placeholder { color: var(--ink-3); }
    textarea.prompt:focus {
      border-color: var(--brand-line);
      background: var(--surface-solid);
      box-shadow: 0 0 0 4px var(--brand-soft);
    }

    /* --- segmented / pills --- */
    .pills { display: flex; flex-wrap: wrap; gap: 7px; }
    .pill {
      height: 34px;
      padding: 0 14px;
      border-radius: var(--r-pill);
      border: 1px solid var(--line);
      background: var(--surface-2);
      color: var(--ink-2);
      font-family: var(--font-mono);
      font-size: 11.5px;
      font-weight: 500;
      display: inline-flex;
      align-items: center;
      gap: 6px;
      transition: all .22s var(--ease);
    }
    .pill:hover { color: var(--ink); border-color: var(--line-2); }
    .pill.is-on {
      background: var(--brand);
      border-color: var(--brand);
      color: var(--brand-ink);
      font-weight: 600;
      box-shadow: var(--glow);
    }

    /* --- slider --- */
    .slider-row {
      display: flex;
      align-items: center;
      gap: 14px;
      padding: 10px 14px;
      border-radius: var(--r-md);
      border: 1px solid var(--line);
      background: var(--surface-2);
    }
    input[type="range"].sl {
      -webkit-appearance: none;
      appearance: none;
      flex: 1;
      height: 4px;
      border-radius: 99px;
      background: var(--line-2);
      cursor: pointer;
      outline: none;
    }
    input[type="range"].sl::-webkit-slider-thumb {
      -webkit-appearance: none;
      width: 16px; height: 16px;
      border-radius: 50%;
      background: var(--brand);
      border: 2px solid var(--bg);
      box-shadow: 0 0 0 3px var(--brand-soft);
      transition: transform .2s var(--ease);
    }
    input[type="range"].sl::-webkit-slider-thumb:hover { transform: scale(1.18); }
    input[type="range"].sl::-moz-range-thumb {
      width: 14px; height: 14px;
      border-radius: 50%;
      background: var(--brand);
      border: 2px solid var(--bg);
      cursor: pointer;
    }
    .slider-val {
      font-family: var(--font-mono);
      font-size: 12.5px;
      font-weight: 600;
      color: var(--brand);
      min-width: 46px;
      text-align: right;
    }

    /* --- proxy toggle --- */
    .switch-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 11px 14px;
      border-radius: var(--r-md);
      border: 1px solid var(--line);
      background: var(--surface-2);
    }
    .switch-row__txt { min-width: 0; }
    .switch-row__txt b { display: block; font-size: 12.5px; font-weight: 600; }
    .switch-row__txt span {
      display: block;
      font-family: var(--font-mono);
      font-size: 10px;
      color: var(--ink-3);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .switch { position: relative; width: 42px; height: 24px; flex: 0 0 auto; }
    .switch input { position: absolute; opacity: 0; width: 100%; height: 100%; margin: 0; cursor: pointer; }
    .switch__track {
      position: absolute; inset: 0;
      border-radius: 99px;
      background: var(--line-2);
      pointer-events: none;
      transition: background .25s var(--ease);
    }
    .switch__track::after {
      content: "";
      position: absolute;
      top: 3px; left: 3px;
      width: 18px; height: 18px;
      border-radius: 50%;
      background: var(--bg-2);
      transition: transform .28s var(--ease), background .25s var(--ease);
    }
    .switch input:checked + .switch__track { background: var(--brand); }
    .switch input:checked + .switch__track::after { transform: translateX(18px); background: var(--brand-ink); }
    .switch input:focus-visible + .switch__track { box-shadow: 0 0 0 3px var(--brand-soft); }

    /* --- CTA --- */
    .cta {
      position: relative;
      width: 100%;
      height: 52px;
      border-radius: var(--r-md);
      background: var(--brand);
      color: var(--brand-ink);
      font-size: 14.5px;
      font-weight: 700;
      letter-spacing: -.01em;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 9px;
      overflow: hidden;
      transition: transform .22s var(--ease), box-shadow .28s var(--ease), opacity .2s var(--ease);
      box-shadow: var(--glow);
    }
    .cta::after {
      content: "";
      position: absolute;
      inset: 0;
      background: linear-gradient(100deg, transparent 20%, rgba(255,255,255,.42) 45%, transparent 70%);
      transform: translateX(-120%);
      transition: transform .8s var(--ease);
    }
    .cta:hover:not(:disabled) { transform: translateY(-2px); }
    .cta:hover:not(:disabled)::after { transform: translateX(120%); }
    .cta:active:not(:disabled) { transform: translateY(0) scale(.99); }
    .cta:disabled { opacity: .5; cursor: not-allowed; box-shadow: none; }
    .cta__spin {
      width: 15px; height: 15px;
      border-radius: 50%;
      border: 2px solid rgba(0,0,0,.25);
      border-top-color: currentColor;
      animation: spin .8s linear infinite;
      display: none;
    }
    .cta.is-busy .cta__spin { display: block; }
    @keyframes spin { to { transform: rotate(360deg); } }

    /* ============================================================
       7. RIGHT — VIEWER
       ============================================================ */
    .viewer { display: flex; flex-direction: column; gap: clamp(14px, 1.4vw, 18px); min-width: 0; }

    .viewer__top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }

    .tabs {
      display: inline-flex;
      gap: 4px;
      padding: 4px;
      border-radius: var(--r-pill);
      border: 1px solid var(--line);
      background: var(--surface-2);
    }
    .tab {
      height: 34px;
      padding: 0 16px;
      border-radius: var(--r-pill);
      font-size: 12.5px;
      font-weight: 600;
      color: var(--ink-3);
      display: inline-flex;
      align-items: center;
      gap: 8px;
      transition: all .25s var(--ease);
      white-space: nowrap;
    }
    .tab:hover { color: var(--ink-2); }
    .tab.is-on {
      background: var(--surface-solid);
      color: var(--ink);
      box-shadow: 0 2px 12px -4px rgba(0,0,0,.4);
    }
    .tab__n {
      font-family: var(--font-mono);
      font-size: 10px;
      padding: 1px 7px;
      border-radius: var(--r-pill);
      background: var(--surface-2);
      color: var(--ink-2);
    }
    .tab.is-on .tab__n { background: var(--brand-soft); color: var(--brand); }

    .btn-ghost {
      height: 36px;
      padding: 0 15px;
      border-radius: var(--r-pill);
      border: 1px solid var(--brand-line);
      background: var(--brand-soft);
      color: var(--brand);
      font-size: 12px;
      font-weight: 600;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      transition: all .25s var(--ease);
      white-space: nowrap;
    }
    .btn-ghost:hover { background: var(--brand); color: var(--brand-ink); border-color: var(--brand); transform: translateY(-1px); }

    /* --- cinema screen --- */
    .screen {
      position: relative;
      width: 100%;
      aspect-ratio: 16 / 9;
      border-radius: var(--r-lg);
      border: 1px solid var(--line);
      background:
        radial-gradient(120% 90% at 50% 40%, color-mix(in srgb, var(--brand) 8%, transparent), transparent 70%),
        #04040a;
      overflow: hidden;
      display: grid;
      place-items: center;
      isolation: isolate;
    }
    html[data-theme="light"] .screen { background: radial-gradient(120% 90% at 50% 40%, color-mix(in srgb, var(--brand) 10%, transparent), transparent 70%), #10121a; }

    .screen__bar {
      position: absolute;
      top: 12px; left: 12px;
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 6px 11px;
      border-radius: var(--r-pill);
      background: rgba(4, 4, 10, .72);
      border: 1px solid rgba(255, 255, 255, .10);
      backdrop-filter: blur(10px);
      font-family: var(--font-mono);
      font-size: 10px;
      letter-spacing: .12em;
      text-transform: uppercase;
      color: rgba(255, 255, 255, .68);
      z-index: 3;
    }
    .screen__rec {
      width: 6px; height: 6px;
      border-radius: 50%;
      background: var(--brand);
      box-shadow: 0 0 8px var(--brand);
    }
    .screen__rec.is-live { animation: pulse 1.4s ease-in-out infinite; }

    .screen video {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: contain;
      background: #000;
      z-index: 1;
    }

    .zero {
      position: relative;
      z-index: 2;
      max-width: 400px;
      padding: 24px;
      text-align: center;
    }
    .zero__glyph {
      width: 56px; height: 56px;
      margin: 0 auto 16px;
      border-radius: 16px;
      border: 1px solid rgba(255, 255, 255, .12);
      display: grid;
      place-items: center;
      color: var(--brand);
      background: rgba(255, 255, 255, .04);
    }
    .zero__glyph svg { width: 24px; height: 24px; }
    .zero h3 {
      font-family: var(--font-serif);
      font-weight: 400;
      font-size: clamp(20px, 2.2vw, 26px);
      letter-spacing: -.01em;
      color: #fff;
      margin-bottom: 8px;
    }
    .zero p { font-size: 13px; line-height: 1.6; color: rgba(255, 255, 255, .52); }

    .zero__ring {
      width: 46px; height: 46px;
      margin: 0 auto 16px;
      border-radius: 50%;
      border: 2.5px solid rgba(255, 255, 255, .12);
      border-top-color: var(--brand);
      animation: spin .9s linear infinite;
    }
    .zero.is-err .zero__ring {
      border-top-color: var(--bad);
      border-color: rgba(255, 122, 122, .25);
      border-top-color: var(--bad);
      animation: none;
      display: grid; place-items: center;
    }
    .zero.is-err .zero__ring::after { content: "!"; font-family: var(--font-mono); font-size: 18px; color: var(--bad); }

    /* --- stepper --- */
    .steps {
      display: grid;
      grid-template-columns: repeat(5, minmax(0, 1fr));
      gap: 8px;
    }
    .step {
      position: relative;
      padding: 10px 12px;
      border-radius: var(--r-sm);
      border: 1px solid var(--line);
      background: var(--surface-2);
      overflow: hidden;
      transition: all .34s var(--ease);
    }
    .step__n {
      display: block;
      font-family: var(--font-mono);
      font-size: 9.5px;
      letter-spacing: .12em;
      color: var(--ink-3);
      margin-bottom: 3px;
      transition: color .3s var(--ease);
    }
    .step__t {
      display: block;
      font-size: 11.5px;
      font-weight: 600;
      color: var(--ink-3);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      transition: color .3s var(--ease);
    }
    .step::before {
      content: "";
      position: absolute;
      left: 0; top: 0;
      height: 100%;
      width: 3px;
      background: transparent;
      transition: background .34s var(--ease);
    }
    .step.is-active { border-color: var(--brand-line); background: var(--brand-soft); }
    .step.is-active::before { background: var(--brand); }
    .step.is-active .step__n, .step.is-active .step__t { color: var(--brand); }
    .step.is-done { border-color: color-mix(in srgb, var(--ok) 34%, transparent); }
    .step.is-done::before { background: var(--ok); }
    .step.is-done .step__n { color: var(--ok); }
    .step.is-done .step__t { color: var(--ink-2); }
    .step.is-err { border-color: color-mix(in srgb, var(--bad) 42%, transparent); }
    .step.is-err::before { background: var(--bad); }
    .step.is-err .step__n, .step.is-err .step__t { color: var(--bad); }

    /* --- dock: tasks + log --- */
    .dock {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: clamp(12px, 1.2vw, 16px);
      min-width: 0;
    }
    .dock__col {
      display: flex;
      flex-direction: column;
      gap: 9px;
      min-width: 0;
    }
    .dock__label {
      font-family: var(--font-mono);
      font-size: 10px;
      letter-spacing: .16em;
      text-transform: uppercase;
      color: var(--ink-3);
    }
    .dock__panel {
      height: 176px;
      border-radius: var(--r-md);
      border: 1px solid var(--line);
      background: var(--surface-2);
      padding: 10px;
      overflow-y: auto;
      overflow-x: hidden;
      display: flex;
      flex-direction: column;
      gap: 8px;
      min-width: 0;
    }

    /* task cards */
    .task {
      border-radius: var(--r-sm);
      border: 1px solid var(--line);
      background: var(--surface-solid);
      padding: 10px 12px;
      display: flex;
      flex-direction: column;
      gap: 7px;
      cursor: pointer;
      flex: 0 0 auto;
      transition: all .24s var(--ease);
    }
    .task:hover { border-color: var(--line-2); transform: translateX(2px); }
    .task.is-sel { border-color: var(--brand-line); background: var(--brand-soft); }

    .task__row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .task__tags { display: flex; flex-wrap: wrap; gap: 5px; min-width: 0; }

    .tag {
      font-family: var(--font-mono);
      font-size: 9.5px;
      padding: 2px 7px;
      border-radius: 6px;
      background: var(--surface-2);
      color: var(--ink-2);
      white-space: nowrap;
    }
    .tag.is-run { color: var(--warn); background: color-mix(in srgb, var(--warn) 14%, transparent); }
    .tag.is-ok { color: var(--ok); background: color-mix(in srgb, var(--ok) 14%, transparent); }
    .tag.is-err { color: var(--bad); background: color-mix(in srgb, var(--bad) 14%, transparent); }

    .task__prompt {
      font-size: 12.5px;
      color: var(--ink);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    .mini {
      font-family: var(--font-mono);
      font-size: 9.5px;
      padding: 4px 9px;
      border-radius: 7px;
      border: 1px solid var(--line);
      color: var(--ink-2);
      background: var(--surface-2);
      flex: 0 0 auto;
      transition: all .2s var(--ease);
    }
    .mini:hover { border-color: var(--brand-line); color: var(--brand); }
    .mini.is-ok { border-color: var(--ok); color: var(--ok); }

    /* console */
    .log {
      font-family: var(--font-mono);
      font-size: 10.5px;
      line-height: 1.62;
      color: var(--ink-2);
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .log__line { padding: 1px 0; }
    .log__line.is-err { color: var(--bad); }

    /* --- gallery --- */
    .gal {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(248px, 1fr));
      gap: clamp(12px, 1.2vw, 16px);
      max-height: min(640px, 68vh);
      overflow-y: auto;
      padding-right: 4px;
      align-content: start;
    }
    .gal__card {
      border-radius: var(--r-lg);
      border: 1px solid var(--line);
      background: var(--surface-2);
      overflow: hidden;
      display: flex;
      flex-direction: column;
      transition: all .3s var(--ease);
    }
    .gal__card:hover { border-color: var(--brand-line); transform: translateY(-3px); box-shadow: var(--shadow); }
    .gal__media { position: relative; aspect-ratio: 16 / 9; background: #000; }
    .gal__media video { width: 100%; height: 100%; object-fit: contain; }
    .gal__body { padding: 13px 14px 14px; display: flex; flex-direction: column; gap: 10px; }
    .gal__prompt {
      font-size: 12.5px;
      line-height: 1.5;
      color: var(--ink);
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
      overflow-wrap: anywhere;
    }
    .gal__foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }

    .empty-note {
      font-size: 12.5px;
      color: var(--ink-3);
      padding: 14px 4px;
    }

    /* ============================================================
       8. UTIL
       ============================================================ */
    .is-hidden { display: none !important; }

    /* ============================================================
       9. RESPONSIVE
       ============================================================ */
    @media (max-width: 1080px) {
      .stage { grid-template-columns: minmax(0, 1fr); }
      .dock { grid-template-columns: minmax(0, 1fr); }
      .dock__panel { height: 150px; }
      .steps { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    }

    @media (max-width: 720px) {
      .app { padding: 14px; gap: 14px; }
      .hd { gap: 12px; }
      .hd__tools { width: 100%; }
      .stat { height: 34px; font-size: 10.5px; padding: 0 11px; }
      .stat--email { flex: 1 1 100%; min-width: 0; }
      .card { border-radius: var(--r-lg); padding: 16px; }
      .screen { aspect-ratio: 4 / 3; }
      .steps { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .frames { gap: 9px; }
      .gal { grid-template-columns: minmax(0, 1fr); max-height: none; }
      .viewer__top { justify-content: flex-start; }
    }

    @media (max-width: 420px) {
      .hd__title { font-size: 19px; }
      .pill { padding: 0 11px; font-size: 11px; }
      .tab { padding: 0 12px; font-size: 12px; }
    }

    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after {
        animation-duration: .01ms !important;
        animation-iteration-count: 1 !important;
        transition-duration: .01ms !important;
      }
    }
  </style>
</head>
<body>
  <div class="app">

    <!-- ================= HEADER ================= -->
    <header class="hd">
      <div class="hd__brand">
        <div class="hd__mark">K3</div>
        <div class="hd__titles">
          <h1 class="hd__title">Kling3 <em>Studio</em></h1>
          <div class="hd__sub">Wan 3.0 · Cinematic Pipeline</div>
        </div>
      </div>

      <div class="hd__tools">
        <div class="stat stat--email">
          <span class="stat__dot"></span>
          <span class="stat__txt" id="emailBadge">Yeni oturum hazır</span>
        </div>
        <div class="stat">Kredi <b id="creditBadge">—</b></div>
        <div class="stat">Süre <b id="timerBadge">0s</b></div>
        <button type="button" class="theme-btn" id="themeToggle" aria-label="Tema değiştir" title="Tema değiştir">
          <svg class="i-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round">
            <circle cx="12" cy="12" r="4.2"/>
            <path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2M5.3 5.3l1.6 1.6M17.1 17.1l1.6 1.6M18.7 5.3l-1.6 1.6M6.9 17.1l-1.6 1.6"/>
          </svg>
          <svg class="i-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">
            <path d="M20.5 14.6A8.6 8.6 0 1 1 9.4 3.5a7 7 0 0 0 11.1 11.1Z"/>
          </svg>
        </button>
      </div>
    </header>

    <!-- ================= STAGE ================= -->
    <div class="stage">

      <!-- ---------- LEFT : COMPOSER ---------- -->
      <section class="card composer">
        <div class="composer__head">
          <span class="composer__kicker">Composer</span>
          <span class="badge" id="detectedModeBadge">Text to Video</span>
        </div>

        <form id="genForm" style="display:flex;flex-direction:column;gap:18px;">

          <!-- frames -->
          <div class="field">
            <div class="field__top">
              <span class="field__label">Referans Kareler</span>
              <span class="field__hint">opsiyonel</span>
            </div>
            <div class="frames">
              <label class="frame" id="startDrop">
                <input type="file" id="startInput" accept="image/*" />
                <span class="frame__empty">
                  <span class="frame__plus">+</span>
                  <span class="frame__name">Start</span>
                  <span class="frame__opt">kare</span>
                </span>
              </label>

              <label class="frame" id="endDrop">
                <input type="file" id="endInput" accept="image/*" />
                <span class="frame__empty">
                  <span class="frame__plus">+</span>
                  <span class="frame__name">End</span>
                  <span class="frame__opt">kare</span>
                </span>
              </label>
            </div>
          </div>

          <!-- prompt -->
          <div class="field">
            <div class="field__top">
              <span class="field__label">Sahne Promptu</span>
              <button type="button" class="mini" id="copyInputPrompt">Kopyala</button>
            </div>
            <div class="prompt-wrap">
              <textarea id="promptInput" class="prompt" placeholder="Sahneyi, hareketi ve kamerayı tarif et…">hello</textarea>
            </div>
          </div>

          <!-- resolution -->
          <div class="field">
            <div class="field__top">
              <span class="field__label">Çözünürlük</span>
              <span class="field__hint" id="costEstimate">42 kredi (6 sn × 7)</span>
            </div>
            <div class="pills" id="resPills">
              <button type="button" class="pill is-on" data-res="480P">480P</button>
              <button type="button" class="pill" data-res="720P">720P</button>
              <button type="button" class="pill" data-res="1080P">1080P</button>
            </div>
          </div>

          <!-- duration -->
          <div class="field">
            <div class="field__top">
              <span class="field__label">Süre</span>
              <span class="field__hint">2 – 15 sn</span>
            </div>
            <div class="slider-row">
              <input type="range" class="sl" id="durationSlider" min="2" max="15" value="6" />
              <span class="slider-val" id="durationVal">6 sn</span>
            </div>
          </div>

          <!-- ratio -->
          <div class="field">
            <div class="field__top">
              <span class="field__label">En / Boy Oranı</span>
            </div>
            <div class="pills" id="ratioPills">
              <button type="button" class="pill is-on" data-ratio="adaptive">adaptive</button>
              <button type="button" class="pill" data-ratio="16:9">16:9</button>
              <button type="button" class="pill" data-ratio="9:16">9:16</button>
              <button type="button" class="pill" data-ratio="1:1">1:1</button>
              <button type="button" class="pill" data-ratio="4:3">4:3</button>
              <button type="button" class="pill" data-ratio="3:4">3:34</button>
            </div>
          </div>

          <!-- proxy -->
          <div class="switch-row">
            <div class="switch-row__txt">
              <b>Webshare Proxy · rotate</b>
              <span>socks5h://p.webshare.io:80</span>
            </div>
            <label class="switch">
              <input type="checkbox" id="proxyToggle" {{ 'checked' if proxy_default else '' }} />
              <span class="switch__track"></span>
            </label>
          </div>

          <!-- submit -->
          <button type="submit" class="cta" id="submitBtn">
            <span class="cta__spin"></span>
            <span id="submitLabel">Sahneyi Oluştur</span>
          </button>
        </form>
      </section>

      <!-- ---------- RIGHT : VIEWER ---------- -->
      <section class="card viewer">

        <div class="viewer__top">
          <div class="tabs" id="rightTabs">
            <button type="button" class="tab is-on" data-tab="stage">
              Sahne <span class="tab__n" id="activeCount">0</span>
            </button>
            <button type="button" class="tab" data-tab="gallery">
              Galeri <span class="tab__n" id="galleryCount">0</span>
            </button>
          </div>
          <a class="btn-ghost is-hidden" id="stageDownloadBtn" href="#" download>
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M12 3v12M7.5 10.5 12 15l4.5-4.5M4 20h16"/>
            </svg>
            MP4 İndir
          </a>
        </div>

        <!-- STAGE VIEW -->
        <div id="stageView" style="display:flex;flex-direction:column;gap:clamp(14px,1.4vw,18px);">

          <div class="screen">
            <div class="screen__bar"><span class="screen__rec" id="recDot"></span><span>Wan 3.0 · Standard</span></div>

            <!-- empty -->
            <div class="zero" id="emptyStage">
              <div class="zero__glyph">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">
                  <path d="M3 6.5A2 2 0 0 1 5 4.5h9a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>
                  <path d="M16 10.2l5-2.7v9l-5-2.7Z"/>
                </svg>
              </div>
              <h3>Sinematik Sahne</h3>
              <p>Prompt yaz → Text-to-Video. Start yükle → Start Frame. İkisini de yükle → Start + End Frame.</p>
            </div>

            <!-- loading -->
            <div class="zero is-hidden" id="loadingStage">
              <div class="zero__ring"></div>
              <h3 id="loadingTitle">Hazırlanıyor…</h3>
              <p id="loadingSub">İşlem adımları canlı takip ediliyor.</p>
            </div>

            <!-- result -->
            <video id="resultVideo" class="is-hidden" controls autoplay muted loop playsinline></video>
          </div>

          <!-- stepper -->
          <div class="steps">
            <div class="step" data-step="auth"><span class="step__n">01</span><span class="step__t">Mail &amp; OTP</span></div>
            <div class="step" data-step="upload"><span class="step__n">02</span><span class="step__t">Görsel</span></div>
            <div class="step" data-step="submit"><span class="step__n">03</span><span class="step__t">İstek</span></div>
            <div class="step" data-step="polling"><span class="step__n">04</span><span class="step__t">Render</span></div>
            <div class="step" data-step="done"><span class="step__n">05</span><span class="step__t">İndirildi</span></div>
          </div>

          <!-- dock -->
          <div class="dock">
            <div class="dock__col">
              <span class="dock__label">Görev Kutuları</span>
              <div class="dock__panel scroll" id="taskList"></div>
            </div>
            <div class="dock__col">
              <span class="dock__label">Canlı Günlük</span>
              <div class="dock__panel scroll log" id="consoleBox">
                <div class="log__line">[hazır] Stüdyo başlatıldı.</div>
              </div>
            </div>
          </div>
        </div>

        <!-- GALLERY VIEW -->
        <div id="galleryView" class="is-hidden">
          <div class="gal scroll" id="galleryGrid"></div>
        </div>
      </section>
    </div>
  </div>

  <script>
    /* ==========================================================
       STATE
       ========================================================== */
    const state = {
      resolution: "480P",
      ratio: "adaptive",
      duration: 6,
      startFile: null,
      endFile: null,
      selectedJobId: null,
      jobs: [],
      pollTimer: null,
      busy: false,
    };

    const RATES = { "480P": 7, "720P": 13, "1080P": 25 };
    const STEP_ORDER = ["auth", "upload", "submit", "polling", "download", "done"];
    const el = (id) => document.getElementById(id);

    /* ==========================================================
       HELPERS
       ========================================================== */
    function escapeHtml(str) {
      return String(str == null ? "" : str).replace(/[&<>"']/g, (c) => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[c]));
    }

    async function copyText(text, btn) {
      try {
        await navigator.clipboard.writeText(text);
        if (btn) {
          const orig = btn.dataset.label || btn.textContent;
          btn.dataset.label = orig;
          btn.textContent = "Kopyalandı ✓";
          btn.classList.add("is-ok");
          setTimeout(() => {
            btn.textContent = orig;
            btn.classList.remove("is-ok");
          }, 1400);
        }
      } catch (e) { /* clipboard yoksa sessiz geç */ }
    }

    /* ==========================================================
       THEME
       ========================================================== */
    (function initTheme() {
      let saved = null;
      try { saved = localStorage.getItem("k3-theme"); } catch (e) {}

      const prefersLight = window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches;
      const theme = saved || (prefersLight ? "light" : "dark");
      document.documentElement.setAttribute("data-theme", theme);

      el("themeToggle").addEventListener("click", () => {
        const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
        document.documentElement.setAttribute("data-theme", next);
        try { localStorage.setItem("k3-theme", next); } catch (e) {}
      });
    })();

    /* ==========================================================
       COMPOSER CONTROLS
       ========================================================== */
    el("copyInputPrompt").addEventListener("click", (e) => {
      copyText(el("promptInput").value, e.currentTarget);
    });

    function updateDetectedMode() {
      const hasStart = !!state.startFile;
      const hasEnd = !!state.endFile;
      let label = "Text to Video";
      if (hasStart && hasEnd) label = "Start + End";
      else if (hasStart) label = "Start Frame";
      else if (hasEnd) label = "End Frame";
      el("detectedModeBadge").textContent = label;
    }

    function updateCostEstimate() {
      const rate = RATES[state.resolution] || 7;
      el("costEstimate").textContent = `${state.duration * rate} kredi (${state.duration} sn × ${rate})`;
    }
    updateCostEstimate();

    el("resPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.resolution = btn.dataset.res;
      el("resPills").querySelectorAll(".pill").forEach((b) => b.classList.toggle("is-on", b === btn));
      updateCostEstimate();
    });

    el("ratioPills").addEventListener("click", (e) => {
      const btn = e.target.closest(".pill");
      if (!btn) return;
      state.ratio = btn.dataset.ratio;
      el("ratioPills").querySelectorAll(".pill").forEach((b) => b.classList.toggle("is-on", b === btn));
    });

    el("durationSlider").addEventListener("input", (e) => {
      state.duration = Number(e.target.value);
      el("durationVal").textContent = `${state.duration} sn`;
      updateCostEstimate();
    });

    /* ==========================================================
       TABS
       ========================================================== */
    el("rightTabs").addEventListener("click", (e) => {
      const btn = e.target.closest(".tab");
      if (!btn) return;
      const tab = btn.dataset.tab;
      el("rightTabs").querySelectorAll(".tab").forEach((b) => b.classList.toggle("is-on", b === btn));
      el("stageView").classList.toggle("is-hidden", tab !== "stage");
      el("galleryView").classList.toggle("is-hidden", tab !== "gallery");
    });

    /* ==========================================================
       DROPZONES
       ========================================================== */
    function bindDropzone(dropId, inputId, stateKey) {
      const drop = el(dropId);
      const input = el(inputId);
      const empty = drop.querySelector(".frame__empty");

      const renderPreview = (file) => {
        state[stateKey] = file || null;
        updateDetectedMode();

        drop.querySelectorAll(".frame__img, .frame__bar").forEach((n) => n.remove());
        if (empty) empty.classList.toggle("is-hidden", !!file);
        if (!file) return;

        const img = document.createElement("img");
        img.className = "frame__img";
        img.src = URL.createObjectURL(file);
        img.alt = file.name || "preview";

        const bar = document.createElement("div");
        bar.className = "frame__bar";
        bar.innerHTML = `<span>${escapeHtml((file.name || "görsel").slice(0, 16))}</span>` +
                        `<button type="button" class="frame__x" aria-label="Kaldır">✕</button>`;

        bar.querySelector(".frame__x").addEventListener("click", (ev) => {
          ev.preventDefault();
          ev.stopPropagation();
          try { URL.revokeObjectURL(img.src); } catch (e) {}
          input.value = "";
          renderPreview(null);
        });

        drop.appendChild(img);
        drop.appendChild(bar);
      };

      input.addEventListener("change", () => {
        if (input.files && input.files[0]) renderPreview(input.files[0]);
      });

      ["dragenter", "dragover"].forEach((ev) => {
        drop.addEventListener(ev, (e) => { e.preventDefault(); drop.classList.add("is-over"); });
      });
      ["dragleave", "dragend"].forEach((ev) => {
        drop.addEventListener(ev, () => drop.classList.remove("is-over"));
      });
      drop.addEventListener("drop", (e) => {
        e.preventDefault();
        drop.classList.remove("is-over");
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) {
          renderPreview(e.dataTransfer.files[0]);
        }
      });
    }

    bindDropzone("startDrop", "startInput", "startFile");
    bindDropzone("endDrop", "endInput", "endFile");

    /* ==========================================================
       RENDER: STEPPER
       ========================================================== */
    function updateStepper(currentStep, status) {
      const idx = STEP_ORDER.indexOf(currentStep);
      document.querySelectorAll(".step").forEach((item) => {
        const sIdx = STEP_ORDER.indexOf(item.dataset.step);
        item.classList.remove("is-active", "is-done", "is-err");

        if (status === "failed" && sIdx === idx) item.classList.add("is-err");
        else if (status === "completed" || (idx > -1 && sIdx < idx)) item.classList.add("is-done");
        else if (sIdx === idx) item.classList.add("is-active");
      });
    }

    /* ==========================================================
       RENDER: SELECTED JOB → SCREEN
       ========================================================== */
    function renderSelectedJob(job) {
      if (!job) return;

      if (job.email) el("emailBadge").textContent = job.email;
      if (job.credits !== null && job.credits !== undefined) el("creditBadge").textContent = job.credits;
      el("timerBadge").textContent = `${job.elapsed || 0}s`;
      updateStepper(job.step, job.status);

      /* console */
      const box = el("consoleBox");
      const logs = (job.logs || []).map((line) => {
        const isErr = String(line).includes("HATA:");
        return `<div class="log__line ${isErr ? "is-err" : ""}">${escapeHtml(line)}</div>`;
      }).join("");
      box.innerHTML = logs || `<div class="log__line">[hazır] Bekleniyor…</div>`;
      box.scrollTop = box.scrollHeight;

      const vid = el("resultVideo");
      const empty = el("emptyStage");
      const loading = el("loadingStage");
      const dl = el("stageDownloadBtn");
      const recDot = el("recDot");

      if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
        empty.classList.add("is-hidden");
        loading.classList.add("is-hidden");
        loading.classList.remove("is-err");
        recDot.classList.remove("is-live");

        const targetSrc = job.local_videos[0];
        if (vid.getAttribute("data-src") !== targetSrc) {
          vid.setAttribute("data-src", targetSrc);
          vid.muted = true;
          vid.controls = true;
          vid.src = targetSrc;
          vid.load();
          const p = vid.play();
          if (p && p.catch) p.catch(() => {});
        }
        vid.classList.remove("is-hidden");
        dl.href = targetSrc;
        dl.classList.remove("is-hidden");

      } else if (job.status === "failed") {
        vid.classList.add("is-hidden");
        dl.classList.add("is-hidden");
        empty.classList.add("is-hidden");
        loading.classList.remove("is-hidden");
        loading.classList.add("is-err");
        recDot.classList.remove("is-live");
        el("loadingTitle").textContent = "İşlem Başarısız";
        el("loadingSub").textContent = job.error || "Bilinmeyen hata";

      } else {
        vid.classList.add("is-hidden");
        dl.classList.add("is-hidden");
        empty.classList.add("is-hidden");
        loading.classList.remove("is-hidden");
        loading.classList.remove("is-err");
        recDot.classList.add("is-live");
        el("loadingTitle").textContent = job.step_label || "İşleniyor…";
        el("loadingSub").textContent = job.step === "polling"
          ? `Sunucu render ediyor… (${job.poll_elapsed || 0} sn)`
          : "İşlem adımları canlı takip ediliyor.";
      }
    }

    /* ==========================================================
       RENDER: TASK CARDS
       ========================================================== */
    function statusClass(s) {
      if (s === "completed") return "is-ok";
      if (s === "failed") return "is-err";
      return "is-run";
    }

    function renderTaskCards(jobs) {
      const list = el("taskList");

      if (!jobs.length) {
        list.innerHTML = `<div class="empty-note">Henüz görev yok.</div>`;
        return;
      }

      list.innerHTML = jobs.map((j) => `
        <div class="task ${j.id === state.selectedJobId ? "is-sel" : ""}" data-job-id="${j.id}">
          <div class="task__row">
            <div class="task__tags">
              <span class="tag ${statusClass(j.status)}">${escapeHtml(j.status)}</span>
              <span class="tag">${escapeHtml(j.mode_label)}</span>
              <span class="tag">${escapeHtml(j.resolution)}</span>
              <span class="tag">${Number(j.duration) || 0}sn</span>
              <span class="tag">${Number(j.elapsed) || 0}s</span>
            </div>
            <button type="button" class="mini" data-copy-id="${j.id}">Kopyala</button>
          </div>
          <div class="task__prompt" title="${escapeHtml(j.prompt)}">${escapeHtml(j.prompt)}</div>
        </div>
      `).join("");

      list.querySelectorAll(".task").forEach((card) => {
        card.addEventListener("click", (e) => {
          if (e.target.closest(".mini")) return;
          state.selectedJobId = card.dataset.jobId;
          const job = state.jobs.find((x) => x.id === state.selectedJobId);
          renderSelectedJob(job);
          renderTaskCards(state.jobs);
        });
      });

      list.querySelectorAll("[data-copy-id]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
          e.stopPropagation();
          const job = state.jobs.find((x) => x.id === btn.dataset.copyId);
          if (job) copyText(job.prompt, btn);
        });
      });
    }

    /* ==========================================================
       RENDER: GALLERY
       ========================================================== */
    function renderGallery(jobs) {
      const done = jobs.filter(
        (j) => j.status === "completed" && j.local_videos && j.local_videos.length
      );
      el("galleryCount").textContent = String(done.length);

      const grid = el("galleryGrid");
      if (!done.length) {
        grid.innerHTML = `<div class="empty-note">Tamamlanan videolar burada listelenecek.</div>`;
        return;
      }

      grid.innerHTML = done.map((j) => `
        <article class="gal__card">
          <div class="gal__media">
            <video src="${j.local_videos[0]}" controls muted loop playsinline preload="metadata"></video>
          </div>
          <div class="gal__body">
            <div class="task__tags">
              <span class="tag is-ok">${escapeHtml(j.resolution)}</span>
              <span class="tag">${Number(j.duration) || 0} sn</span>
              <span class="tag">${escapeHtml(j.ratio)}</span>
              <span class="tag">${escapeHtml(j.mode_label)}</span>
            </div>
            <div class="gal__prompt" title="${escapeHtml(j.prompt)}">${escapeHtml(j.prompt)}</div>
            <div class="gal__foot">
              <button type="button" class="mini" data-gallery-copy="${j.id}">Prompt Kopyala</button>
              <a class="mini" href="${j.local_videos[0]}" download>MP4 İndir</a>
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

    /* ==========================================================
       DATA SYNC
       ========================================================== */
    async function syncJobs() {
      try {
        const res = await fetch("/api/jobs");
        if (!res.ok) return;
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
          setBusy(false);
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

    /* ==========================================================
       SUBMIT
       ========================================================== */
    function setBusy(flag) {
      state.busy = flag;
      const btn = el("submitBtn");
      btn.disabled = flag;
      btn.classList.toggle("is-busy", flag);
      el("submitLabel").textContent = flag ? "Oluşturuluyor…" : "Sahneyi Oluştur";
    }

    el("genForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (state.busy) return;

      setBusy(true);

      const fd = new FormData();
      fd.append("prompt", (el("promptInput").value || "").trim() || "hello");
      fd.append("resolution", state.resolution);
      fd.append("duration", String(state.duration));
      fd.append("ratio", state.ratio);
      fd.append("proxy_mode", el("proxyToggle").checked ? "1" : "0");
      if (state.startFile) fd.append("start_image", state.startFile);
      if (state.endFile) fd.append("end_image", state.endFile);

      try {
        const res = await fetch("/api/generate", { method: "POST", body: fd });
        const data = await res.json();

        if (!res.ok) {
          alert(data.error || "İstek başlatılamadı.");
          setBusy(false);
          return;
        }

        state.selectedJobId = data.job_id;
        await syncJobs();
        ensurePolling();

      } catch (err) {
        alert("İstek başlatılamadı.");
        setBusy(false);
      }
    });

    /* ==========================================================
       HYDRATE
       ========================================================== */
    window.addEventListener("DOMContentLoaded", async () => {
      updateDetectedMode();
      updateCostEstimate();
      await syncJobs();
      if (state.jobs.some((j) => j.status === "running" || j.status === "queued")) {
        setBusy(true);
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
