import json
import os
import threading
import time
import uuid
from pathlib import Path
from flask import Flask, jsonify, render_template_string, request, send_from_directory

import kling3IO

app = Flask(__name__)
BASE_DIR = Path(__file__).resolve().parent

# Runtime-only in-memory store (no local JSON file on disk)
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

        # 6. Kredi bilgisi (arayuzde gosterilmez)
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


def delete_job_assets(job):
    """Job'a ait indirilmis mp4 dosyalarini diskten sil."""
    for rel in job.get("local_videos") or []:
        name = rel.split("/")[-1]
        if not name or ".." in name or "/" in name:
            continue
        target = BASE_DIR / name
        try:
            if target.is_file():
                os.remove(target)
        except OSError:
            pass


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="dark">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="color-scheme" content="dark light" />
  <title>Kling3 Studio · Wan 3.0</title>

  <!-- Inline SVG favicon (same artwork as the app icon) -->
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Cdefs%3E%3ClinearGradient id='g' x1='0' y1='0' x2='1' y2='1'%3E%3Cstop offset='0' stop-color='%23f7d9a0'/%3E%3Cstop offset='1' stop-color='%23b8772a'/%3E%3C/linearGradient%3E%3C/defs%3E%3Crect x='2' y='2' width='60' height='60' rx='16' fill='url(%23g)'/%3E%3Cpath d='M25 18v28M25 32l17-14M25 32l17 14' stroke='%230a0b10' stroke-width='5.5' stroke-linecap='round' stroke-linejoin='round' fill='none'/%3E%3Ccircle cx='47' cy='20' r='3.2' fill='%230a0b10'/%3E%3C/svg%3E" />

  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600&family=Playfair+Display:wght@600;700;800&display=swap" rel="stylesheet" />

  <style>
    /* ===================== THEME TOKENS ===================== */
    :root {
      --font-display: 'Playfair Display', Georgia, serif;
      --font-sans: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
      --font-mono: 'JetBrains Mono', ui-monospace, monospace;

      --r-xl: 20px;
      --r-lg: 14px;
      --r-md: 10px;
      --r-sm: 8px;

      --ease: cubic-bezier(0.22, 1, 0.36, 1);
      --dur: 0.22s;
    }

    html[data-theme="dark"] {
      --void: #07080c;
      --void-2: #0b0d14;
      --surface: rgba(15, 18, 26, 0.82);
      --surface-2: rgba(20, 24, 34, 0.70);
      --surface-3: rgba(9, 11, 17, 0.86);
      --hairline: rgba(255, 255, 255, 0.075);
      --hairline-2: rgba(255, 255, 255, 0.16);
      --ink: #f2f4f9;
      --ink-2: #9aa3b7;
      --ink-3: #5c6579;
      --gold: #e8b96a;
      --gold-2: #f7d9a0;
      --gold-soft: rgba(232, 185, 106, 0.13);
      --gold-line: rgba(232, 185, 106, 0.34);
      --violet: #7d8bff;
      --violet-soft: rgba(125, 139, 255, 0.14);
      --ok: #3ddc97;
      --ok-soft: rgba(61, 220, 151, 0.13);
      --bad: #fb7185;
      --bad-soft: rgba(251, 113, 133, 0.13);
      --shadow: 0 28px 70px rgba(0, 0, 0, 0.62);
      --shadow-sm: 0 8px 22px rgba(0, 0, 0, 0.42);
      --tint-1: rgba(232, 185, 106, 0.10);
      --tint-2: rgba(125, 139, 255, 0.10);
      --grain: 0.035;
      --scroll-thumb: rgba(255, 255, 255, 0.14);
    }

    html[data-theme="light"] {
      --void: #f4f2ed;
      --void-2: #eae7e0;
      --surface: rgba(255, 255, 255, 0.86);
      --surface-2: rgba(255, 255, 255, 0.72);
      --surface-3: rgba(246, 244, 239, 0.90);
      --hairline: rgba(20, 22, 30, 0.085);
      --hairline-2: rgba(20, 22, 30, 0.18);
      --ink: #14161d;
      --ink-2: #4d5461;
      --ink-3: #858c9b;
      --gold: #a9741d;
      --gold-2: #c98f2f;
      --gold-soft: rgba(169, 116, 29, 0.10);
      --gold-line: rgba(169, 116, 29, 0.32);
      --violet: #4f5bd5;
      --violet-soft: rgba(79, 91, 213, 0.10);
      --ok: #0f9d68;
      --ok-soft: rgba(15, 157, 104, 0.11);
      --bad: #d33b52;
      --bad-soft: rgba(211, 59, 82, 0.11);
      --shadow: 0 24px 60px rgba(31, 28, 20, 0.12);
      --shadow-sm: 0 6px 18px rgba(31, 28, 20, 0.08);
      --tint-1: rgba(201, 143, 47, 0.13);
      --tint-2: rgba(79, 91, 213, 0.10);
      --grain: 0.02;
      --scroll-thumb: rgba(20, 22, 30, 0.16);
    }

    * { margin: 0; padding: 0; box-sizing: border-box; }

    html, body {
      max-width: 100%;
      overflow-x: hidden;
      background: var(--void);
      color: var(--ink);
      font-family: var(--font-sans);
      -webkit-font-smoothing: antialiased;
      -moz-osx-font-smoothing: grayscale;
      line-height: 1.5;
    }

    body {
      min-height: 100vh;
      background-image:
        radial-gradient(ellipse 60% 48% at 8% -6%, var(--tint-1), transparent 62%),
        radial-gradient(ellipse 55% 46% at 96% -4%, var(--tint-2), transparent 62%);
      transition: background-color 0.35s var(--ease), color 0.35s var(--ease);
    }

    body::after {
      content: "";
      position: fixed;
      inset: 0;
      pointer-events: none;
      z-index: 999;
      opacity: var(--grain);
      background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='160' height='160'%3E%3Cfilter id='n'%3E%3CfeTurbulence type='fractalNoise' baseFrequency='0.85' numOctaves='3'/%3E%3C/filter%3E%3Crect width='160' height='160' filter='url(%23n)'/%3E%3C/svg%3E");
    }

    ::-webkit-scrollbar { width: 6px; height: 6px; }
    ::-webkit-scrollbar-track { background: transparent; }
    ::-webkit-scrollbar-thumb { background: var(--scroll-thumb); border-radius: 99px; }
    ::-webkit-scrollbar-thumb:hover { background: var(--gold-line); }

    /* ===================== SHELL ===================== */
    .shell {
      width: 100%;
      max-width: 1560px;
      margin: 0 auto;
      padding: 12px 18px 14px;
      height: 100vh;
      height: 100dvh;
      display: flex;
      flex-direction: column;
      gap: 11px;
      overflow: hidden;
    }

    /* ===================== TOPBAR ===================== */
    .topbar {
      flex: 0 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 14px;
      padding-bottom: 11px;
      border-bottom: 1px solid var(--hairline);
      position: relative;
    }

    .brand { display: flex; align-items: center; gap: 11px; min-width: 0; }

    .brand-mark {
      width: 38px; height: 38px;
      flex: 0 0 38px;
      border-radius: 11px;
      display: grid; place-items: center;
      box-shadow: 0 8px 24px var(--gold-soft);
      overflow: hidden;
    }
    .brand-mark svg { width: 100%; height: 100%; display: block; }

    .brand-text { min-width: 0; }
    .brand-text h1 {
      font-family: var(--font-display);
      font-size: 19px;
      font-weight: 700;
      letter-spacing: -0.015em;
      line-height: 1.15;
      white-space: nowrap;
    }
    .brand-text .eyebrow {
      font-size: 10px;
      letter-spacing: 0.16em;
      text-transform: uppercase;
      color: var(--ink-3);
      font-family: var(--font-mono);
    }

    .top-right {
      display: flex;
      align-items: center;
      gap: 8px;
      min-width: 0;
      margin-left: auto;
      padding-right: 48px; /* tema düğmesi için yer aç */
    }

    .chip {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 6px 11px;
      border-radius: 999px;
      background: var(--surface);
      border: 1px solid var(--hairline);
      font-family: var(--font-mono);
      font-size: 11px;
      color: var(--ink-2);
      min-width: 0;
      backdrop-filter: blur(14px);
      transition: border-color var(--dur) var(--ease);
    }
    .chip svg { width: 13px; height: 13px; flex: 0 0 13px; opacity: 0.8; }
    .chip b {
      color: var(--ink);
      font-weight: 600;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      max-width: 150px;
    }
    .chip .pulse {
      width: 7px; height: 7px; border-radius: 50%;
      background: var(--ok);
      box-shadow: 0 0 0 0 var(--ok);
      animation: pulse 2.1s infinite;
      flex: 0 0 7px;
    }
    @keyframes pulse {
      0% { box-shadow: 0 0 0 0 rgba(61, 220, 151, 0.55); }
      70% { box-shadow: 0 0 0 7px rgba(61, 220, 151, 0); }
      100% { box-shadow: 0 0 0 0 rgba(61, 220, 151, 0); }
    }

    .icon-btn {
      width: 36px; height: 36px;
      flex: 0 0 36px;
      display: grid; place-items: center;
      border-radius: 10px;
      border: 1px solid var(--hairline);
      background: var(--surface);
      color: var(--ink-2);
      cursor: pointer;
      transition: all var(--dur) var(--ease);
    }
    .icon-btn:hover {
      color: var(--gold);
      border-color: var(--gold-line);
      background: var(--gold-soft);
      transform: translateY(-1px);
    }
    .icon-btn svg { width: 16px; height: 16px; }
    .icon-btn .sun { display: none; }
    html[data-theme="light"] .icon-btn .sun { display: block; }
    html[data-theme="light"] .icon-btn .moon { display: none; }

    /* Tema düğmesi: sağ üst köşe, marka ikonuyla aynı hizada */
    .icon-btn.theme-fixed {
      position: absolute;
      top: 0;
      right: 0;
      width: 38px;
      height: 38px;
      flex: 0 0 38px;
      border-radius: 11px;
    }

    /* ===================== GRID ===================== */
    .studio {
      flex: 1 1 auto;
      min-height: 0;
      display: grid;
      grid-template-columns: 368px minmax(0, 1fr);
      gap: 12px;
    }

    .panel {
      min-width: 0;
      min-height: 0;
      display: flex;
      flex-direction: column;
      background: var(--surface);
      border: 1px solid var(--hairline);
      border-radius: var(--r-xl);
      box-shadow: var(--shadow);
      backdrop-filter: blur(22px);
      padding: 15px;
      overflow: hidden;
    }

    /* Sol panel: masaustunde asla kaydirma yok */
    .panel.deck {
      overflow: hidden;
    }

    .panel-title {
      flex: 0 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-bottom: 10px;
    }
    .panel-title h2 {
      font-family: var(--font-display);
      font-size: 15px;
      font-weight: 700;
      letter-spacing: -0.01em;
    }
    .kicker {
      font-family: var(--font-mono);
      font-size: 9.5px;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      color: var(--ink-3);
    }

    /* ===================== CONTROL DECK ===================== */
    /* Form panelin tum dikey alanini DOLDURUR (bosluk yutma burada) */
    .deck-body {
      flex: 1 1 auto;
      min-height: 0;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      justify-content: space-between;   /* alanlar yukaridan asagiya esit dagilir */
      gap: 0;
    }

    /* Alanlar esnemesin ama aralarindaki bosluk esit dagilsin */
    .deck-body > * { flex: 0 0 auto; }

    .field {
      display: flex;
      flex-direction: column;
      gap: 4px;
      min-width: 0;
      flex: 0 0 auto;
    }

    /* Etiket satiri: sabit yukseklik yok, badge kesilmesin */
    .label-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      min-width: 0;
      min-height: 20px;
      overflow: visible;
    }
    .label-row > span:first-child {
      font-size: 10px;
      font-weight: 600;
      letter-spacing: 0.09em;
      text-transform: uppercase;
      color: var(--ink-2);
      line-height: 1.2;
    }

    /* Oval dikdortgen rozet: kenarlari kirpilmaz */
    .badge {
      font-family: var(--font-mono);
      font-size: 9.5px;
      line-height: 1.35;
      padding: 3px 10px;
      border-radius: 99px;
      background: var(--gold-soft);
      border: 1px solid var(--gold-line);
      color: var(--gold);
      white-space: nowrap;
      flex: 0 0 auto;
      overflow: visible;
      transition: all var(--dur) var(--ease);
    }
    .badge.violet {
      background: var(--violet-soft);
      border-color: rgba(125, 139, 255, 0.32);
      color: var(--violet);
    }

    /* Frames */
    .frames { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; flex: 0 0 auto; }

    .dropzone {
      position: relative;
      min-height: 70px;
      border-radius: var(--r-md);
      border: 1px dashed var(--hairline-2);
      background: var(--surface-3);
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 2px;
      padding: 7px;
      cursor: pointer;
      overflow: hidden;
      transition: border-color var(--dur) var(--ease), background var(--dur) var(--ease), transform var(--dur) var(--ease);
    }
    .dropzone:hover, .dropzone.dragover {
      border-color: var(--gold);
      background: var(--gold-soft);
      transform: translateY(-1px);
    }
    .dropzone input { display: none; }
    .dropzone .dz-icon {
      width: 22px; height: 22px;
      border-radius: 7px;
      display: grid; place-items: center;
      background: var(--gold-soft);
      color: var(--gold);
      margin-bottom: 1px;
    }
    .dropzone .dz-icon svg { width: 12px; height: 12px; }
    .dropzone .dz-title { font-size: 11px; font-weight: 600; }
    .dropzone .dz-sub { font-size: 9px; color: var(--ink-3); font-family: var(--font-mono); }

    .dropzone .preview {
      position: absolute;
      inset: 0;
      width: 100%; height: 100%;
      object-fit: cover;
    }
    .dropzone .overlay {
      position: absolute;
      left: 5px; right: 5px; bottom: 5px;
      display: flex; align-items: center; justify-content: space-between; gap: 6px;
      padding: 3px 6px;
      border-radius: 6px;
      background: rgba(6, 7, 11, 0.82);
      backdrop-filter: blur(8px);
      font-family: var(--font-mono);
      font-size: 9px;
      color: #f2f4f9;
      z-index: 2;
    }
    .dropzone .overlay span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .dropzone .clear {
      appearance: none; border: 0; background: none;
      color: #fb7185; cursor: pointer; font-size: 12px; font-weight: 700;
      line-height: 1; padding: 0 1px;
    }

    /* Prompt */
    textarea {
      width: 100%;
      height: 62px;
      min-height: 62px;
      max-height: 62px;
      resize: none;
      background: var(--surface-3);
      border: 1px solid var(--hairline);
      border-radius: var(--r-md);
      color: var(--ink);
      font-family: var(--font-sans);
      font-size: 12.5px;
      line-height: 1.45;
      padding: 9px 11px;
      outline: none;
      transition: border-color var(--dur) var(--ease), box-shadow var(--dur) var(--ease);
    }
    textarea::placeholder { color: var(--ink-3); }
    textarea:focus {
      border-color: var(--gold-line);
      box-shadow: 0 0 0 3px var(--gold-soft);
    }

    .mini-btn {
      appearance: none;
      border: 1px solid var(--hairline);
      background: transparent;
      color: var(--ink-3);
      font-family: var(--font-mono);
      font-size: 9.5px;
      padding: 3px 8px;
      border-radius: 7px;
      cursor: pointer;
      transition: all var(--dur) var(--ease);
      white-space: nowrap;
      line-height: 1.2;
    }
    .mini-btn:hover { border-color: var(--gold-line); color: var(--gold); }
    .mini-btn.done { border-color: rgba(61, 220, 151, 0.5); color: var(--ok); }

    .mini-btn.danger:hover {
      border-color: rgba(251, 113, 133, 0.55);
      color: var(--bad);
      background: var(--bad-soft);
    }

    /* Pills */
    .pills { display: flex; flex-wrap: wrap; gap: 5px; flex: 0 0 auto; }
    .pill {
      appearance: none;
      border: 1px solid var(--hairline);
      background: var(--surface-3);
      color: var(--ink-2);
      font-family: var(--font-mono);
      font-size: 10.5px;
      font-weight: 500;
      padding: 5px 10px;
      border-radius: var(--r-sm);
      cursor: pointer;
      transition: all var(--dur) var(--ease);
    }
    .pill:hover { color: var(--ink); border-color: var(--hairline-2); }
    .pill.on {
      background: var(--gold-soft);
      border-color: var(--gold-line);
      color: var(--gold);
      box-shadow: inset 0 0 0 1px var(--gold-line);
    }

    /* Range — deger saga yasli */
    .range {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 6px 11px;
      border-radius: var(--r-md);
      background: var(--surface-3);
      border: 1px solid var(--hairline);
      width: 100%;
      flex: 0 0 auto;
    }
    input[type="range"] {
      -webkit-appearance: none;
      appearance: none;
      flex: 1 1 auto;
      min-width: 0;
      height: 4px;
      border-radius: 99px;
      background: linear-gradient(90deg, var(--gold) var(--fill, 33%), var(--hairline-2) var(--fill, 33%));
      outline: none;
      cursor: pointer;
    }
    input[type="range"]::-webkit-slider-thumb {
      -webkit-appearance: none;
      width: 14px; height: 14px;
      border-radius: 50%;
      background: var(--gold-2);
      border: 2px solid var(--void);
      box-shadow: 0 2px 10px var(--gold-soft);
      cursor: pointer;
      transition: transform 0.15s var(--ease);
    }
    input[type="range"]::-webkit-slider-thumb:hover { transform: scale(1.15); }
    input[type="range"]::-moz-range-thumb {
      width: 13px; height: 13px;
      border-radius: 50%;
      background: var(--gold-2);
      border: 2px solid var(--void);
      cursor: pointer;
    }
    .range-val {
      font-family: var(--font-mono);
      font-size: 11.5px;
      font-weight: 600;
      color: var(--gold);
      min-width: 44px;
      text-align: right;
      margin-left: auto;
      flex: 0 0 auto;
    }

    /* Toggle */
    .toggle-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 8px 11px;
      border-radius: var(--r-md);
      background: var(--surface-3);
      border: 1px solid var(--hairline);
      flex: 0 0 auto;
    }
    .toggle-info { min-width: 0; }
    .toggle-info strong { display: block; font-size: 11.5px; font-weight: 600; }
    .toggle-info span {
      display: block;
      font-family: var(--font-mono);
      font-size: 9px;
      color: var(--ink-3);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .switch { position: relative; width: 38px; height: 21px; flex: 0 0 38px; }
    .switch input { opacity: 0; width: 0; height: 0; position: absolute; }
    .switch .track {
      position: absolute; inset: 0;
      border-radius: 99px;
      background: var(--hairline-2);
      transition: background var(--dur) var(--ease);
      cursor: pointer;
    }
    .switch .track::before {
      content: "";
      position: absolute;
      width: 15px; height: 15px;
      left: 3px; top: 3px;
      border-radius: 50%;
      background: var(--ink);
      transition: transform var(--dur) var(--ease), background var(--dur) var(--ease);
    }
    .switch input:checked + .track { background: var(--gold-line); }
    .switch input:checked + .track::before { transform: translateX(17px); background: var(--gold-2); }

    /* Buton formun HEMEN altinda — footer bosluk yutmaz */
    .deck-footer {
      flex: 0 0 auto;
      margin-top: 0;
      padding-top: 10px;
    }

    .generate {
      width: 100%;
      border: 0;
      border-radius: var(--r-lg);
      padding: 12px 18px;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 9px;
      font-family: var(--font-sans);
      font-size: 13px;
      font-weight: 700;
      letter-spacing: 0.01em;
      color: #0a0b10;
      background: linear-gradient(135deg, var(--gold-2) 0%, var(--gold) 100%);
      cursor: pointer;
      box-shadow: 0 12px 30px var(--gold-soft);
      transition: transform var(--dur) var(--ease), box-shadow var(--dur) var(--ease), opacity var(--dur) var(--ease);
    }
    .generate svg { width: 15px; height: 15px; }
    .generate .label { white-space: nowrap; }
    .generate:hover:not(:disabled) {
      transform: translateY(-1.5px);
      box-shadow: 0 16px 38px var(--gold-soft);
    }
    .generate:active:not(:disabled) { transform: translateY(0); }
    .generate:disabled { cursor: progress; opacity: 0.94; }

    /* Loading durumu: buton icinde donen spinner */
    .generate .spinner {
      width: 15px; height: 15px;
      border-radius: 50%;
      border: 2px solid rgba(10, 11, 16, 0.28);
      border-top-color: #0a0b10;
      animation: spin 0.7s linear infinite;
      flex: 0 0 15px;
      display: none;
    }
    .generate.loading .spinner { display: block; }
    .generate.loading .icon-play { display: none; }
    .generate.loading { animation: btnPulse 1.6s var(--ease) infinite; }
    @keyframes btnPulse {
      0%, 100% { box-shadow: 0 12px 30px var(--gold-soft); }
      50% { box-shadow: 0 16px 44px var(--gold-line); }
    }

    /* ===================== STAGE ===================== */
    .stage-head {
      flex: 0 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 11px;
      min-width: 0;
    }

    .tabs {
      display: inline-flex;
      gap: 3px;
      padding: 4px;
      border-radius: var(--r-md);
      background: var(--surface-3);
      border: 1px solid var(--hairline);
    }
    .tab {
      appearance: none;
      border: 0;
      background: transparent;
      color: var(--ink-2);
      font-family: var(--font-sans);
      font-size: 12px;
      font-weight: 600;
      padding: 6px 14px;
      border-radius: var(--r-sm);
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 7px;
      white-space: nowrap;
      transition: all var(--dur) var(--ease);
    }
    .tab:hover { color: var(--ink); }
    .tab.on {
      background: var(--gold-soft);
      color: var(--gold);
      box-shadow: inset 0 0 0 1px var(--gold-line);
    }
    .count {
      font-family: var(--font-mono);
      font-size: 10px;
      padding: 1px 6px;
      border-radius: 99px;
      background: var(--hairline);
      color: var(--ink);
    }

    .head-actions { display: flex; align-items: center; gap: 8px; min-width: 0; }

    .ghost-link {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 7px 12px;
      border-radius: var(--r-sm);
      border: 1px solid var(--gold-line);
      background: var(--gold-soft);
      color: var(--gold);
      font-size: 11.5px;
      font-weight: 600;
      text-decoration: none;
      white-space: nowrap;
      cursor: pointer;
      transition: all var(--dur) var(--ease);
    }
    .ghost-link:hover { background: var(--gold-line); color: var(--void); }
    .ghost-link svg { width: 14px; height: 14px; }

    .ghost-danger {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 7px 12px;
      border-radius: var(--r-sm);
      border: 1px solid var(--hairline);
      background: transparent;
      color: var(--ink-3);
      font-size: 11.5px;
      font-weight: 600;
      font-family: var(--font-sans);
      white-space: nowrap;
      cursor: pointer;
      transition: all var(--dur) var(--ease);
    }
    .ghost-danger:hover {
      border-color: rgba(251, 113, 133, 0.5);
      color: var(--bad);
      background: var(--bad-soft);
    }
    .ghost-danger svg { width: 13px; height: 13px; }

    .view { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; gap: 10px; }

    /* Cinema */
    .cinema {
      position: relative;
      flex: 1 1 auto;
      min-height: 0;
      border-radius: var(--r-lg);
      overflow: hidden;
      background:
        radial-gradient(circle at 50% 42%, var(--tint-1), transparent 68%),
        var(--void-2);
      border: 1px solid var(--hairline);
      display: grid;
      place-items: center;
    }
    .cinema video {
      position: absolute;
      inset: 0;
      width: 100%;
      height: 100%;
      object-fit: contain;
      background: #000;
      display: block;
    }

    .empty {
      text-align: center;
      padding: 20px;
      max-width: 430px;
    }
    .empty .tagline {
      display: inline-block;
      font-family: var(--font-mono);
      font-size: 9.5px;
      letter-spacing: 0.18em;
      text-transform: uppercase;
      color: var(--gold);
      padding: 4px 11px;
      border-radius: 99px;
      border: 1px solid var(--gold-line);
      background: var(--gold-soft);
      margin-bottom: 12px;
    }
    .empty h3 {
      font-family: var(--font-display);
      font-size: 22px;
      font-weight: 700;
      letter-spacing: -0.02em;
      margin-bottom: 7px;
    }
    .empty p { font-size: 12.5px; color: var(--ink-2); }

    .loader {
      width: 42px; height: 42px;
      margin: 0 auto 12px;
      border-radius: 50%;
      border: 2.5px solid var(--hairline-2);
      border-top-color: var(--gold);
      animation: spin 0.85s linear infinite;
    }
    @keyframes spin { to { transform: rotate(360deg); } }

    /* Stepper */
    .stepper {
      flex: 0 0 auto;
      display: grid;
      grid-template-columns: repeat(5, 1fr);
      gap: 6px;
    }
    .step {
      padding: 7px 10px;
      border-radius: var(--r-sm);
      border: 1px solid var(--hairline);
      background: var(--surface-3);
      font-size: 10.5px;
      font-weight: 500;
      color: var(--ink-3);
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      transition: all var(--dur) var(--ease);
    }
    .step b {
      display: block;
      font-family: var(--font-mono);
      font-size: 9px;
      font-weight: 600;
      opacity: 0.7;
      margin-bottom: 1px;
    }
    .step.active {
      border-color: var(--gold-line);
      background: var(--gold-soft);
      color: var(--gold);
    }
    .step.done { border-color: rgba(61, 220, 151, 0.35); color: var(--ok); }
    .step.error { border-color: rgba(251, 113, 133, 0.45); color: var(--bad); }

    /* Bottom dock */
    .dock {
      flex: 0 0 auto;
      height: 136px;
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 10px;
      min-width: 0;
    }
    .dock-box {
      display: flex;
      flex-direction: column;
      min-width: 0;
      min-height: 0;
      border-radius: var(--r-md);
      border: 1px solid var(--hairline);
      background: var(--surface-3);
      padding: 9px 11px;
      overflow: hidden;
    }
    .dock-head {
      flex: 0 0 auto;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-family: var(--font-mono);
      font-size: 9px;
      letter-spacing: 0.14em;
      text-transform: uppercase;
      color: var(--ink-3);
      margin-bottom: 7px;
    }
    .dock-scroll {
      flex: 1 1 auto;
      min-height: 0;
      overflow-y: auto;
      overflow-x: hidden;
      display: flex;
      flex-direction: column;
      gap: 6px;
      padding-right: 2px;
    }

    /* Task cards */
    .task {
      padding: 7px 9px;
      border-radius: var(--r-sm);
      border: 1px solid var(--hairline);
      background: var(--surface-2);
      cursor: pointer;
      transition: all var(--dur) var(--ease);
      min-width: 0;
    }
    .task:hover { border-color: var(--hairline-2); }
    .task.on { border-color: var(--gold-line); background: var(--gold-soft); }

    .task-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      min-width: 0;
    }
    .task-tags { display: flex; align-items: center; gap: 5px; flex-wrap: wrap; min-width: 0; }
    .t {
      font-family: var(--font-mono);
      font-size: 9.5px;
      padding: 2px 6px;
      border-radius: 5px;
      background: var(--hairline);
      color: var(--ink-2);
      white-space: nowrap;
    }
    .t.run { background: var(--gold-soft); color: var(--gold); }
    .t.ok { background: var(--ok-soft); color: var(--ok); }
    .t.bad { background: var(--bad-soft); color: var(--bad); }
    .task-text {
      margin-top: 5px;
      font-size: 11.5px;
      color: var(--ink);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .task-actions { display: flex; align-items: center; gap: 5px; flex: 0 0 auto; }

    /* Console */
    .console {
      font-family: var(--font-mono);
      font-size: 10px;
      line-height: 1.55;
      color: var(--ink-2);
      overflow-wrap: anywhere;
      word-break: break-word;
    }
    .console .err { color: var(--bad); }
    .console .okline { color: var(--ok); }

    /* Gallery */
    .gallery {
      flex: 1 1 auto;
      min-height: 0;
      overflow-y: auto;
      overflow-x: hidden;
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(250px, 1fr));
      gap: 12px;
      align-content: start;
      padding-right: 3px;
    }
    .card {
      border-radius: var(--r-lg);
      border: 1px solid var(--hairline);
      background: var(--surface-2);
      overflow: hidden;
      display: flex;
      flex-direction: column;
      transition: transform var(--dur) var(--ease), border-color var(--dur) var(--ease);
    }
    .card:hover { transform: translateY(-2px); border-color: var(--gold-line); }
    .card-media {
      position: relative;
      aspect-ratio: 16 / 9;
      background: #000;
    }
    .card-media video { width: 100%; height: 100%; object-fit: contain; display: block; }
    .card-body { padding: 10px 12px; display: flex; flex-direction: column; gap: 9px; }
    .card-prompt {
      font-size: 12px;
      color: var(--ink);
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
      overflow-wrap: anywhere;
    }
    .card-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }

    .hidden { display: none !important; }

    /* ===================== RESPONSIVE ===================== */
    @media (max-width: 1180px) {
      .studio { grid-template-columns: 330px minmax(0, 1fr); }
      .chip.hide-md { display: none; }
    }

    @media (max-width: 1024px) {
      .shell { height: auto; min-height: 100vh; overflow: visible; padding: 14px; }
      .studio { grid-template-columns: minmax(0, 1fr); }
      .panel { overflow: visible; }
      .deck-body { overflow: visible; }
      .cinema { flex: none; aspect-ratio: 16 / 9; min-height: 240px; }
      .dock { height: auto; grid-template-columns: minmax(0, 1fr); }
      .dock-box { max-height: 168px; }
      .stepper { grid-template-columns: repeat(3, 1fr); }
      textarea { height: 74px; max-height: 74px; }
    }

    @media (max-width: 720px) {
      .shell { padding: 12px; gap: 10px; }
      .topbar { flex-wrap: wrap; row-gap: 10px; }
      .brand-text h1 { font-size: 17px; }
      .brand-mark { width: 34px; height: 34px; flex: 0 0 34px; border-radius: 10px; }
      .top-right { width: 100%; justify-content: flex-start; padding-right: 48px; margin-left: 0; }
      .icon-btn.theme-fixed { top: 0; right: 0; }
      .chip b { max-width: 96px; }
      .panel { padding: 13px; border-radius: 16px; }
      .frames { gap: 8px; }
      .dropzone { min-height: 78px; }
      .stepper { grid-template-columns: repeat(2, 1fr); }
      .stage-head { flex-wrap: wrap; }
      .tabs { width: 100%; }
      .tab { flex: 1; justify-content: center; }
      .empty h3 { font-size: 19px; }
      .gallery { grid-template-columns: repeat(auto-fill, minmax(210px, 1fr)); }
    }

    @media (max-width: 480px) {
      .top-right { flex-wrap: wrap; gap: 7px; }
      .chip { font-size: 10px; padding: 6px 10px; }
      .cinema { min-height: 190px; }
    }

    /* Masaustu kisa ekran (ornek 1366x768): dikey alani daha da sikistir */
    @media (min-width: 1025px) and (max-height: 800px) {
      .shell { padding: 10px 16px 12px; gap: 9px; }
      .topbar { padding-bottom: 9px; }
      .panel { padding: 12px 13px; }
      .panel-title { margin-bottom: 8px; }
      .panel-title h2 { font-size: 14px; }
      .field { gap: 3px; }
      .label-row { min-height: 19px; }
      .badge { padding: 2px 9px; }
      .dropzone { min-height: 62px; }
      .dropzone .dz-icon { width: 19px; height: 19px; }
      textarea { height: 54px; min-height: 54px; max-height: 54px; font-size: 12px; }
      .range { padding: 5px 10px; }
      .toggle-row { padding: 6px 10px; }
      .deck-footer { padding-top: 8px; }
      .generate { padding: 11px 16px; font-size: 12.5px; }
      .dock { height: 118px; }
      .cinema { min-height: 0; }
      .empty h3 { font-size: 19px; }
    }

    @media (min-width: 1025px) and (max-height: 680px) {
      .brand-text .eyebrow { display: none; }
      .frames .dz-sub { display: none; }
      .dropzone { min-height: 54px; }
      textarea { height: 46px; min-height: 46px; max-height: 46px; }
      .dock { height: 100px; }
      .step { padding: 5px 8px; font-size: 9.5px; }
    }

    @media (prefers-reduced-motion: reduce) {
      * { animation-duration: 0.001ms !important; transition-duration: 0.001ms !important; }
    }
  </style>
</head>
<body>
  <div class="shell">
    <!-- TOPBAR -->
    <header class="topbar">
      <div class="brand">
        <div class="brand-mark" aria-hidden="true">
          <svg viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg">
            <defs>
              <linearGradient id="markGrad" x1="0" y1="0" x2="1" y2="1">
                <stop offset="0" stop-color="#f7d9a0"/>
                <stop offset="1" stop-color="#b8772a"/>
              </linearGradient>
            </defs>
            <rect x="2" y="2" width="60" height="60" rx="16" fill="url(#markGrad)"/>
            <path d="M25 18v28M25 32l17-14M25 32l17 14" stroke="#0a0b10" stroke-width="5.5"
                  stroke-linecap="round" stroke-linejoin="round" fill="none"/>
            <circle cx="47" cy="20" r="3.2" fill="#0a0b10"/>
          </svg>
        </div>
        <div class="brand-text">
          <h1>Kling3 Studio</h1>
          <div class="eyebrow">Wan 3.0 · Cinema Pipeline</div>
        </div>
      </div>

      <div class="top-right">
        <div class="chip hide-md">
          <span class="pulse"></span>
          <b id="emailBadge">Yeni oturum hazır</b>
        </div>
        <div class="chip">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 2v4M12 18v4M4.9 4.9l2.8 2.8M16.3 16.3l2.8 2.8M2 12h4M18 12h4M4.9 19.1l2.8-2.8M16.3 7.7l2.8-2.8"/>
          </svg>
          <b id="timerBadge">0s</b>
        </div>
      </div>

      <button class="icon-btn theme-fixed" id="themeToggle" type="button" aria-label="Temayı değiştir" title="Tema değiştir">
        <svg class="moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>
        </svg>
        <svg class="sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="12" cy="12" r="4.2"/>
          <path d="M12 2v2.4M12 19.6V22M2 12h2.4M19.6 12H22M4.9 4.9l1.7 1.7M17.4 17.4l1.7 1.7M4.9 19.1l1.7-1.7M17.4 6.6l1.7-1.7"/>
        </svg>
      </button>
    </header>

    <main class="studio">
      <!-- CONTROL DECK -->
      <section class="panel deck">
        <div class="panel-title">
          <h2>Üretim Masası</h2>
          <span class="kicker">Setup</span>
        </div>

        <form id="genForm" class="deck-body" autocomplete="off">
          <!-- Frames -->
          <div class="field">
            <div class="label-row">
              <span>Referans Kareler</span>
              <span class="badge" id="modeBadge">Text to Video</span>
            </div>
            <div class="frames">
              <label class="dropzone" id="startDrop">
                <input type="file" id="startInput" accept="image/*" />
                <div class="dz-icon">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round">
                    <path d="M12 5v14M5 12h14"/>
                  </svg>
                </div>
                <div class="dz-title">Start Frame</div>
                <div class="dz-sub">opsiyonel</div>
              </label>

              <label class="dropzone" id="endDrop">
                <input type="file" id="endInput" accept="image/*" />
                <div class="dz-icon">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round">
                    <path d="M12 5v14M5 12h14"/>
                  </svg>
                </div>
                <div class="dz-title">End Frame</div>
                <div class="dz-sub">opsiyonel</div>
              </label>
            </div>
          </div>

          <!-- Prompt -->
          <div class="field">
            <div class="label-row">
              <span>Sahne Promptu</span>
              <button type="button" class="mini-btn" id="copyPrompt">Kopyala</button>
            </div>
            <textarea id="promptInput" placeholder="Sahneyi, hareketi ve kamerayı tarif et...">hello</textarea>
          </div>

          <!-- Resolution -->
          <div class="field">
            <div class="label-row">
              <span>Çözünürlük</span>
            </div>
            <div class="pills" id="resPills">
              <button type="button" class="pill on" data-res="480P">480P</button>
              <button type="button" class="pill" data-res="720P">720P</button>
              <button type="button" class="pill" data-res="1080P">1080P</button>
            </div>
          </div>

          <!-- Duration -->
          <div class="field">
            <div class="label-row"><span>Süre</span></div>
            <div class="range">
              <input type="range" id="durationSlider" min="2" max="15" step="1" value="6" />
              <span class="range-val" id="durationVal">6 sn</span>
            </div>
          </div>

          <!-- Ratio -->
          <div class="field">
            <div class="label-row"><span>En / Boy Oranı</span></div>
            <div class="pills" id="ratioPills">
              <button type="button" class="pill on" data-ratio="adaptive">adaptive</button>
              <button type="button" class="pill" data-ratio="16:9">16:9</button>
              <button type="button" class="pill" data-ratio="9:16">9:16</button>
              <button type="button" class="pill" data-ratio="1:1">1:1</button>
              <button type="button" class="pill" data-ratio="4:3">4:3</button>
              <button type="button" class="pill" data-ratio="3:4">3:4</button>
            </div>
          </div>

          <!-- Proxy -->
          <div class="toggle-row">
            <div class="toggle-info">
              <strong>Webshare Proxy</strong>
              <span>socks5h://p.webshare.io:80 · -rotate</span>
            </div>
            <label class="switch">
              <input type="checkbox" id="proxyToggle" {{ 'checked' if proxy_default else '' }} />
              <span class="track"></span>
            </label>
          </div>
        </form>

        <div class="deck-footer">
          <button type="submit" form="genForm" class="generate" id="submitBtn">
            <span class="spinner" aria-hidden="true"></span>
            <svg class="icon-play" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
              <path d="M5 3l14 9-14 9V3z"/>
            </svg>
            <span class="label">Sahneyi Üret</span>
          </button>
        </div>
      </section>

      <!-- STAGE -->
      <section class="panel">
        <div class="stage-head">
          <div class="tabs" id="rightTabs">
            <button type="button" class="tab on" data-tab="stage">
              Sahne <span class="count" id="activeCount">0</span>
            </button>
            <button type="button" class="tab" data-tab="gallery">
              Galeri <span class="count" id="galleryCount">0</span>
            </button>
          </div>

          <div class="head-actions">
            <button type="button" class="ghost-danger" id="clearAllBtn" title="Tüm görevleri ve videoları kaldır">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M3 6h18M8 6V4h8v2M6 6l1 14h10l1-14"/>
              </svg>
              Tümünü Kaldır
            </button>
            <a class="ghost-link hidden" id="downloadBtn" href="#" download>
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <path d="M12 3v12M7 11l5 5 5-5M4 21h16"/>
              </svg>
              MP4 İndir
            </a>
          </div>
        </div>

        <!-- STAGE VIEW -->
        <div class="view" id="stageView">
          <div class="cinema">
            <div class="empty" id="emptyStage">
              <div class="tagline">Wan 3.0 · Standard</div>
              <h3>Sinematik Sahne</h3>
              <p>Görsel yüklemeden yazarsan Text-to-Video, yalnızca Start yüklersen Start Frame,
                 ikisini birlikte yüklersen Start + End akışı çalışır.</p>
            </div>

            <div class="empty hidden" id="loadingStage">
              <div class="loader"></div>
              <h3 id="loadingTitle">Hazırlanıyor...</h3>
              <p id="loadingSub">İşlem adımları canlı takip ediliyor.</p>
            </div>

            <video id="resultVideo" class="hidden" controls autoplay muted loop playsinline></video>
          </div>

          <div class="stepper">
            <div class="step" data-step="auth"><b>01</b>Mail &amp; OTP</div>
            <div class="step" data-step="upload"><b>02</b>Görsel</div>
            <div class="step" data-step="submit"><b>03</b>İstek</div>
            <div class="step" data-step="polling"><b>04</b>Render</div>
            <div class="step" data-step="done"><b>05</b>Teslim</div>
          </div>

          <div class="dock">
            <div class="dock-box">
              <div class="dock-head"><span>Görevler</span><span id="taskCountSm">0</span></div>
              <div class="dock-scroll" id="taskList"></div>
            </div>
            <div class="dock-box">
              <div class="dock-head"><span>Canlı Günlük</span><span>log</span></div>
              <div class="dock-scroll console" id="consoleBox">
                <div>[hazır] Stüdyo başlatıldı.</div>
              </div>
            </div>
          </div>
        </div>

        <!-- GALLERY VIEW -->
        <div class="view hidden" id="galleryView">
          <div class="gallery" id="galleryGrid"></div>
        </div>
      </section>
    </main>
  </div>

  <script>
    (function () {
      "use strict";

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
        pollTimer: null,
        busy: false,
      };

      /* ---------- Theme ---------- */
      const THEME_KEY = "kling3-theme";
      function applyTheme(theme) {
        document.documentElement.setAttribute("data-theme", theme);
        try { localStorage.setItem(THEME_KEY, theme); } catch (e) {}
      }
      (function initTheme() {
        let saved = null;
        try { saved = localStorage.getItem(THEME_KEY); } catch (e) {}
        if (!saved) {
          saved = window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches
            ? "light" : "dark";
        }
        applyTheme(saved === "light" ? "light" : "dark");
      })();
      el("themeToggle").addEventListener("click", () => {
        const next = document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark";
        applyTheme(next);
      });

      /* ---------- Helpers ---------- */
      function escapeHtml(str) {
        return String(str == null ? "" : str).replace(/[&<>"']/g, (c) => ({
          "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
        }[c]));
      }

      async function copyText(text, btn) {
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
          } else {
            const ta = document.createElement("textarea");
            ta.value = text;
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            document.body.appendChild(ta);
            ta.select();
            document.execCommand("copy");
            document.body.removeChild(ta);
          }
          if (btn && btn.dataset.label !== "icon") {
            const orig = btn.textContent;
            btn.textContent = "Kopyalandı ✓";
            btn.classList.add("done");
            setTimeout(() => {
              btn.textContent = orig;
              btn.classList.remove("done");
            }, 1400);
          }
        } catch (e) {}
      }

      /* ---------- Prompt copy ---------- */
      el("copyPrompt").addEventListener("click", (e) => {
        copyText(el("promptInput").value, e.currentTarget);
      });

      /* ---------- Mode ---------- */
      function updateMode() {
        const hasStart = !!state.startFile;
        const hasEnd = !!state.endFile;
        let label = "Text to Video";
        if (hasStart && hasEnd) label = "Start + End";
        else if (hasStart) label = "Start Frame";
        else if (hasEnd) label = "End Frame";
        el("modeBadge").textContent = label;
      }

      /* ---------- Pills ---------- */
      el("resPills").addEventListener("click", (e) => {
        const btn = e.target.closest(".pill");
        if (!btn) return;
        state.resolution = btn.dataset.res;
        el("resPills").querySelectorAll(".pill").forEach((b) => b.classList.toggle("on", b === btn));
      });

      el("ratioPills").addEventListener("click", (e) => {
        const btn = e.target.closest(".pill");
        if (!btn) return;
        state.ratio = btn.dataset.ratio;
        el("ratioPills").querySelectorAll(".pill").forEach((b) => b.classList.toggle("on", b === btn));
      });

      /* ---------- Duration slider ---------- */
      const slider = el("durationSlider");
      function paintSlider() {
        const min = Number(slider.min) || 2;
        const max = Number(slider.max) || 15;
        const val = Number(slider.value) || min;
        const pct = ((val - min) / (max - min)) * 100;
        slider.style.setProperty("--fill", pct + "%");
        el("durationVal").textContent = val + " sn";
        state.duration = val;
      }
      slider.addEventListener("input", paintSlider);
      paintSlider();

      /* ---------- Tabs ---------- */
      el("rightTabs").addEventListener("click", (e) => {
        const btn = e.target.closest(".tab");
        if (!btn) return;
        const tab = btn.dataset.tab;
        el("rightTabs").querySelectorAll(".tab").forEach((b) => b.classList.toggle("on", b === btn));
        el("stageView").classList.toggle("hidden", tab !== "stage");
        el("galleryView").classList.toggle("hidden", tab !== "gallery");
      });

      /* ---------- Dropzones ---------- */
      function bindDrop(dropId, inputId, key) {
        const drop = el(dropId);
        const input = el(inputId);

        const paint = (file) => {
          state[key] = file;
          updateMode();
          drop.querySelectorAll("img.preview, .overlay").forEach((n) => n.remove());
          if (!file) return;

          const img = document.createElement("img");
          img.className = "preview";
          img.src = URL.createObjectURL(file);
          img.alt = "";

          const ov = document.createElement("div");
          ov.className = "overlay";
          ov.innerHTML = `<span>${escapeHtml(file.name.slice(0, 14))}</span><button type="button" class="clear" aria-label="Kaldır">✕</button>`;
          ov.querySelector(".clear").addEventListener("click", (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            input.value = "";
            paint(null);
          });

          drop.appendChild(img);
          drop.appendChild(ov);
        };

        input.addEventListener("change", () => {
          if (input.files && input.files[0]) paint(input.files[0]);
        });
        drop.addEventListener("dragover", (e) => {
          e.preventDefault();
          drop.classList.add("dragover");
        });
        drop.addEventListener("dragleave", () => drop.classList.remove("dragover"));
        drop.addEventListener("drop", (e) => {
          e.preventDefault();
          drop.classList.remove("dragover");
          if (e.dataTransfer.files && e.dataTransfer.files[0]) paint(e.dataTransfer.files[0]);
        });
      }
      bindDrop("startDrop", "startInput", "startFile");
      bindDrop("endDrop", "endInput", "endFile");

      /* ---------- Stepper ---------- */
      function updateStepper(step, status) {
        const idx = STEP_ORDER.indexOf(step);
        document.querySelectorAll(".step").forEach((item) => {
          const sIdx = STEP_ORDER.indexOf(item.dataset.step);
          item.classList.remove("active", "done", "error");
          if (status === "failed" && sIdx === idx) item.classList.add("error");
          else if (status === "completed") item.classList.add("done");
          else if (idx > -1 && sIdx < idx) item.classList.add("done");
          else if (sIdx === idx) item.classList.add("active");
        });
      }

      /* ---------- Submit button loading state ---------- */
      function setBusy(on, text) {
        state.busy = !!on;
        const btn = el("submitBtn");
        btn.classList.toggle("loading", state.busy);
        btn.disabled = state.busy;
        const label = btn.querySelector(".label");
        if (label) label.textContent = state.busy ? (text || "Üretiliyor...") : "Sahneyi Üret";
      }

      /* ---------- Selected job render ---------- */
      function renderSelected(job) {
        if (!job) return;

        if (job.email) el("emailBadge").textContent = job.email;
        el("timerBadge").textContent = (job.elapsed || 0) + "s";
        updateStepper(job.step, job.status);

        const box = el("consoleBox");
        const logs = job.logs || [];
        box.innerHTML = logs.length
          ? logs.map((line) => {
              const isErr = line.indexOf("HATA:") !== -1;
              const isOk = line.indexOf("Video hazir") !== -1 || line.indexOf("Tamamlandi") !== -1;
              return `<div class="${isErr ? "err" : isOk ? "okline" : ""}">${escapeHtml(line)}</div>`;
            }).join("")
          : "<div>[hazır] Bekleniyor...</div>";
        box.scrollTop = box.scrollHeight;

        const activeNow = job.status === "running" || job.status === "queued";
        if (activeNow) setBusy(true, job.step === "polling" ? "Render ediliyor..." : "Üretiliyor...");
        else setBusy(false);

        const vid = el("resultVideo");
        const dl = el("downloadBtn");

        if (job.status === "completed" && job.local_videos && job.local_videos[0]) {
          const src = job.local_videos[0];
          el("emptyStage").classList.add("hidden");
          el("loadingStage").classList.add("hidden");

          if (vid.getAttribute("data-src") !== src) {
            vid.setAttribute("data-src", src);
            vid.src = src;
            vid.load();
            const p = vid.play();
            if (p && p.catch) p.catch(() => {});
          }
          vid.classList.remove("hidden");

          dl.href = src;
          dl.classList.remove("hidden");
        } else if (job.status === "failed") {
          vid.classList.add("hidden");
          dl.classList.add("hidden");
          el("emptyStage").classList.add("hidden");
          el("loadingStage").classList.remove("hidden");
          el("loadingTitle").textContent = "İşlem Başarısız";
          el("loadingSub").textContent = job.error || "Bilinmeyen hata";
        } else {
          vid.classList.add("hidden");
          dl.classList.add("hidden");
          el("emptyStage").classList.add("hidden");
          el("loadingStage").classList.remove("hidden");
          el("loadingTitle").textContent = job.step_label || "İşleniyor...";
          el("loadingSub").textContent = job.step === "polling"
            ? `Sunucu render ediyor... (${job.poll_elapsed || 0} sn)`
            : "İşlem adımları canlı takip ediliyor.";
        }
      }

      /* ---------- Delete ---------- */
      async function deleteJob(jobId) {
        try {
          const res = await fetch(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
          if (!res.ok) return;
          if (state.selectedJobId === jobId) state.selectedJobId = null;
          await syncJobs();
        } catch (e) {}
      }

      async function deleteAllJobs() {
        const active = state.jobs.some((j) => j.status === "running" || j.status === "queued");
        const msg = active
          ? "Çalışan bir üretim var. Tüm görevleri ve videoları kaldırmak istediğine emin misin?"
          : "Tüm görevler ve indirilen videolar kalıcı olarak kaldırılsın mı?";
        if (!window.confirm(msg)) return;
        try {
          await fetch("/api/jobs", { method: "DELETE" });
        } catch (e) {}
        state.selectedJobId = null;
        await syncJobs();
        resetStageToIdle();
        setBusy(false);
      }

      function resetStageToIdle() {
        const vid = el("resultVideo");
        vid.classList.add("hidden");
        vid.removeAttribute("data-src");
        vid.removeAttribute("src");
        el("downloadBtn").classList.add("hidden");
        el("loadingStage").classList.add("hidden");
        el("emptyStage").classList.remove("hidden");
        el("consoleBox").innerHTML = "<div>[hazır] Stüdyo başlatıldı.</div>";
        el("timerBadge").textContent = "0s";
        updateStepper("auth", "idle");
        document.querySelectorAll(".step").forEach((s) => s.classList.remove("active", "done", "error"));
      }

      /* ---------- Task cards ---------- */
      function renderTasks(jobs) {
        const list = el("taskList");
        el("taskCountSm").textContent = String(jobs.length);

        if (!jobs.length) {
          list.innerHTML = `<div style="font-size:11px;color:var(--ink-3);padding:2px;">Henüz görev yok.</div>`;
          return;
        }

        list.innerHTML = jobs.map((j) => {
          const st = j.status === "running" || j.status === "queued" ? "run"
                   : j.status === "completed" ? "ok"
                   : j.status === "failed" ? "bad" : "";
          return `
            <div class="task ${j.id === state.selectedJobId ? "on" : ""}" data-job="${j.id}">
              <div class="task-row">
                <div class="task-tags">
                  <span class="t ${st}">${escapeHtml(j.status)}</span>
                  <span class="t">${escapeHtml(j.mode_label)}</span>
                  <span class="t">${escapeHtml(j.resolution)}</span>
                  <span class="t">${j.duration}sn</span>
                </div>
                <div class="task-actions">
                  <button type="button" class="mini-btn" data-copy="${j.id}">Kopyala</button>
                  <button type="button" class="mini-btn danger" data-del="${j.id}" aria-label="Görevi kaldır" title="Görevi kaldır">Kaldır</button>
                </div>
              </div>
              <div class="task-text" title="${escapeHtml(j.prompt)}">${escapeHtml(j.prompt)}</div>
            </div>`;
        }).join("");

        list.querySelectorAll(".task").forEach((card) => {
          card.addEventListener("click", (e) => {
            if (e.target.closest("[data-copy]") || e.target.closest("[data-del]")) return;
            state.selectedJobId = card.dataset.job;
            const job = state.jobs.find((x) => x.id === state.selectedJobId);
            renderSelected(job);
            renderTasks(state.jobs);
          });
        });

        list.querySelectorAll("[data-copy]").forEach((btn) => {
          btn.addEventListener("click", (e) => {
            e.stopPropagation();
            const job = state.jobs.find((x) => x.id === btn.dataset.copy);
            if (job) copyText(job.prompt, btn);
          });
        });

        list.querySelectorAll("[data-del]").forEach((btn) => {
          btn.addEventListener("click", async (e) => {
            e.stopPropagation();
            const id = btn.dataset.del;
            const job = state.jobs.find((x) => x.id === id);
            const running = job && (job.status === "running" || job.status === "queued");
            const msg = running
              ? "Bu üretim hâlâ çalışıyor. Görevi kaldırmak istediğine emin misin?"
              : "Bu görev ve üretilmiş videosu kaldırılsın mı?";
            if (!window.confirm(msg)) return;
            await deleteJob(id);
            if (state.selectedJobId === id) resetStageToIdle();
          });
        });
      }

      /* ---------- Gallery ---------- */
      function renderGallery(jobs) {
        const done = jobs.filter((j) => j.status === "completed" && j.local_videos && j.local_videos.length);
        el("galleryCount").textContent = String(done.length);

        const grid = el("galleryGrid");
        if (!done.length) {
          grid.innerHTML = `<div style="font-size:12.5px;color:var(--ink-3);padding:14px;">Tamamlanan videolar burada listelenecek.</div>`;
          return;
        }

        grid.innerHTML = done.map((j) => `
          <article class="card">
            <div class="card-media">
              <video src="${j.local_videos[0]}" controls muted loop playsinline preload="metadata"></video>
            </div>
            <div class="card-body">
              <div class="task-tags">
                <span class="t ok">${escapeHtml(j.resolution)}</span>
                <span class="t">${j.duration} sn</span>
                <span class="t">${escapeHtml(j.ratio)}</span>
                <span class="t">${escapeHtml(j.mode_label)}</span>
              </div>
              <div class="card-prompt" title="${escapeHtml(j.prompt)}">${escapeHtml(j.prompt)}</div>
              <div class="card-foot">
                <button type="button" class="mini-btn" data-gcopy="${j.id}">Prompt Kopyala</button>
                <div class="task-actions">
                  <a class="ghost-link" href="${j.local_videos[0]}" download>MP4 İndir</a>
                  <button type="button" class="mini-btn danger" data-gdel="${j.id}" title="Üretimi kaldır">Kaldır</button>
                </div>
              </div>
            </div>
          </article>`).join("");

        grid.querySelectorAll("[data-gcopy]").forEach((btn) => {
          btn.addEventListener("click", () => {
            const job = state.jobs.find((x) => x.id === btn.dataset.gcopy);
            if (job) copyText(job.prompt, btn);
          });
        });

        grid.querySelectorAll("[data-gdel]").forEach((btn) => {
          btn.addEventListener("click", async () => {
            const id = btn.dataset.gdel;
            if (!window.confirm("Bu üretim ve indirilen video dosyası kalıcı olarak kaldırılsın mı?")) return;
            await deleteJob(id);
            if (state.selectedJobId === id) resetStageToIdle();
          });
        });
      }

      /* ---------- Sync ---------- */
      async function syncJobs() {
        try {
          const res = await fetch("/api/jobs", { cache: "no-store" });
          const data = await res.json();
          const jobs = data.jobs || [];
          state.jobs = jobs;

          const active = jobs.filter((j) => j.status === "running" || j.status === "queued");
          el("activeCount").textContent = String(active.length);

          if (!state.busy && active.length) setBusy(true, "Üretiliyor...");

          if (!state.selectedJobId && jobs.length) {
            state.selectedJobId = (active[0] || jobs[0]).id;
          }
          const selected = jobs.find((j) => j.id === state.selectedJobId) || jobs[0];
          if (selected) {
            state.selectedJobId = selected.id;
            renderSelected(selected);
          } else {
            resetStageToIdle();
          }

          renderTasks(jobs);
          renderGallery(jobs);

          if (!active.length) {
            setBusy(false);
            if (state.pollTimer) {
              clearInterval(state.pollTimer);
              state.pollTimer = null;
            }
          }
        } catch (err) {
          console.error(err);
        }
      }

      function ensurePolling() {
        if (!state.pollTimer) state.pollTimer = setInterval(syncJobs, 1500);
      }

      /* ---------- Submit ---------- */
      el("genForm").addEventListener("submit", async (e) => {
        e.preventDefault();
        if (state.busy) return;
        setBusy(true, "Üretiliyor...");

        try {
          const fd = new FormData();
          fd.append("prompt", (el("promptInput").value || "").trim() || "hello");
          fd.append("resolution", state.resolution);
          fd.append("duration", String(state.duration));
          fd.append("ratio", state.ratio);
          fd.append("proxy_mode", el("proxyToggle").checked ? "1" : "0");
          if (state.startFile) fd.append("start_image", state.startFile);
          if (state.endFile) fd.append("end_image", state.endFile);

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
          alert("İstek gönderilemedi: " + err);
          setBusy(false);
        }
      });

      /* ---------- Clear all ---------- */
      el("clearAllBtn").addEventListener("click", deleteAllJobs);

      /* ---------- Boot ---------- */
      window.addEventListener("DOMContentLoaded", async () => {
        updateMode();
        await syncJobs();
        if (state.jobs.some((j) => j.status === "running" || j.status === "queued")) {
          ensurePolling();
        }
      });
    })();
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


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
def api_job_delete(job_id):
    with JOBS_LOCK:
        job = JOBS.pop(job_id, None)
    if not job:
        return jsonify({"error": "Job bulunamadi"}), 404
    delete_job_assets(job)
    return jsonify({"deleted": job_id})


@app.route("/api/jobs", methods=["DELETE"])
def api_jobs_clear():
    with JOBS_LOCK:
        jobs = list(JOBS.values())
        JOBS.clear()
    for job in jobs:
        delete_job_assets(job)
    return jsonify({"deleted": len(jobs)})


@app.route("/videos/<path:filename>")
def serve_video(filename):
    return send_from_directory(BASE_DIR, filename)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
