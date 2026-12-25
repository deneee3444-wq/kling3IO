
import json
import threading
import time
import uuid
from pathlib import Path
from flask import Flask, jsonify, render_template_string, request, send_from_directory, abort
from werkzeug.utils import secure_filename

import kling3IO

app = Flask(__name__)
BASE_DIR = Path(__file__).resolve().parent

JOBS = {}
JOBS_LOCK = threading.RLock()


def update_job(job_id, **kwargs):
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(kwargs)


def append_log(job_id, message):
    ts = time.strftime("%H:%M:%S")
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if job:
            job["logs"].append(f"[{ts}] {message}")


def serialize_job(job):
    payload = dict(job)
    payload["logs"] = list(job["logs"])

    if job["status"] in ("completed", "failed") and job.get("finished_at"):
        payload["elapsed"] = int(job["finished_at"] - job["started_at"])
    else:
        payload["elapsed"] = int(time.time() - job["started_at"])

    if job.get("poll_started_at"):
        end = job.get("poll_finished_at") or time.time()
        payload["poll_elapsed"] = int(end - job["poll_started_at"])
    else:
        payload["poll_elapsed"] = 0

    return payload


def run_generation_job(
    job_id, prompt, resolution, duration, ratio,
    use_proxy, start_file_data, end_file_data
):
    try:
        kling3IO.PROXY_MODE = bool(use_proxy)

        update_job(
            job_id,
            status="running",
            step="auth",
            step_label="Hesap ve OTP alınıyor"
        )

        append_log(job_id, f"Proxy: {'AÇIK' if use_proxy else 'KAPALI'}")

        ua, sec_ch_ua = kling3IO.random_chrome_profile()
        device_id = kling3IO.secrets.token_hex(32)
        fingerprint = kling3IO.secrets.token_hex(32)

        mail_session = kling3IO.create_session()
        kling_session = kling3IO.create_session()

        kling3IO.init_kling_cookies(kling_session)

        headers = kling3IO.build_kling_headers(ua, sec_ch_ua)

        tz_headers = kling3IO.build_kling_headers(
            ua,
            sec_ch_ua,
            extra={"x-browser-time-zone": "Europe/Istanbul"}
        )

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
                "browserRisk": {
                    "fingerprint": fingerprint,
                    "privateMode": "not_detected",
                },
            },
            timeout=30,
        )

        if not otp_req.ok:
            append_log(
                job_id,
                f"OTP yanıtı ({otp_req.status_code}): {otp_req.text}"
            )

        otp_req.raise_for_status()

        append_log(job_id, "OTP kodu bekleniyor...")

        otp_code = kling3IO.wait_for_otp_code(mail_session, ua)

        append_log(job_id, "OTP kodu alındı.")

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

        no_cache_headers = kling3IO.build_kling_headers(
            ua,
            sec_ch_ua,
            content_type=None,
            extra={
                "cache-control": "no-cache",
                "pragma": "no-cache"
            },
        )

        session_res = kling_session.get(
            f"{kling3IO.KLING_API_BASE}/api/auth/session",
            headers=no_cache_headers,
            timeout=30,
        )

        session_res.raise_for_status()

        user_id = (
            session_res.json()
            .get("data", {})
            .get("user", {})
            .get("id")
        )

        credits_res = kling_session.get(
            f"{kling3IO.KLING_API_BASE}/api/credits/me",
            params={
                "sessionUserId": user_id,
                "verify": 1,
                "refresh": 1,
                "_": int(time.time() * 1000)
            },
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
            update_job(
                job_id,
                step="upload",
                step_label="Referans görseller yükleniyor"
            )

            if start_file_data:
                fname, ftype, fbytes = start_file_data

                first_frame_url = kling3IO.upload_image(
                    kling_session,
                    headers,
                    fname,
                    ftype,
                    fbytes
                )

                append_log(job_id, f"Start frame yüklendi: {fname}")

            if end_file_data:
                fname, ftype, fbytes = end_file_data

                last_frame_url = kling3IO.upload_image(
                    kling_session,
                    headers,
                    fname,
                    ftype,
                    fbytes
                )

                append_log(job_id, f"End frame yüklendi: {fname}")

        update_job(
            job_id,
            step="submit",
            step_label="Render başlatılıyor"
        )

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

        create_res = kling3IO.submit_wan30_generation(
            kling_session,
            ua,
            sec_ch_ua,
            gen_payload
        )

        if create_res.get("error"):
            raise RuntimeError(f"Olusturma hatasi: {create_res}")

        task_id = create_res.get("taskId") or create_res.get("id")

        update_job(
            job_id,
            task_id=task_id,
            step="polling",
            step_label="Video oluşturuluyor",
            poll_started_at=time.time()
        )

        append_log(
            job_id,
            f"Task oluşturuldu: {task_id} ({resolution}, {duration}sn)"
        )

        final_task = kling3IO.poll_video_task(
            kling_session,
            tz_headers,
            task_id=task_id,
            poll_interval=5
        )

        result_urls = final_task.get("resultUrls") or []

        if not result_urls:
            raise RuntimeError(
                f"Video sonucu boş döndü: {json.dumps(final_task, ensure_ascii=False)}"
            )

        update_job(
            job_id,
            step="download",
            step_label="Video indiriliyor",
            poll_finished_at=time.time(),
            result_urls=result_urls
        )

        append_log(job_id, "Video hazır.")

        local_videos = []

        for idx, url in enumerate(result_urls, start=1):
            suffix = f"_{idx}" if len(result_urls) > 1 else ""
            out_name = f"{task_id}{suffix}.mp4"
            out_file = BASE_DIR / out_name

            kling3IO.download_video(
                kling_session,
                ua,
                url,
                out_file
            )

            local_videos.append(f"/videos/{out_name}")
            append_log(job_id, f"Dosya indirildi: {out_name}")

        try:
            cr = kling_session.get(
                f"{kling3IO.KLING_API_BASE}/api/credits/me",
                params={
                    "sessionUserId": user_id,
                    "verify": 1,
                    "refresh": 1,
                    "_": int(time.time() * 1000)
                },
                headers=tz_headers,
                timeout=20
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
            local_videos=local_videos
        )

        append_log(job_id, "Üretim tamamlandı.")

    except Exception as exc:
        append_log(job_id, f"HATA: {exc}")

        update_job(
            job_id,
            status="failed",
            step="error",
            step_label="Hata oluştu",
            finished_at=time.time(),
            error=str(exc)
        )


def delete_job_files(job):
    deleted = []

    for video in job.get("local_videos", []):
        filename = Path(video).name

        if not filename.lower().endswith(".mp4"):
            continue

        path = (BASE_DIR / filename).resolve()

        if path.parent != BASE_DIR.resolve():
            continue

        if path.exists() and path.is_file():
            try:
                path.unlink()
                deleted.append(filename)
            except OSError:
                pass

    return deleted


def remove_job(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)

        if not job:
            return False, "Görev bulunamadı."

        if job.get("status") in ("queued", "running"):
            return False, "Aktif görev silinemez."

        JOBS.pop(job_id, None)

    delete_job_files(job)
    return True, "Görev ve ilişkili dosyalar kaldırıldı."


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="theme-color" content="#090a0c">
<title>Kling3 — Cinema Studio</title>

<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=DM+Mono:wght@400;500&family=DM+Sans:wght@400;500;600;700;800&family=Manrope:wght@400;500;600;700;800&display=swap" rel="stylesheet">

<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='17' fill='%23d6b27b'/%3E%3Cpath d='M18 15h9v16l15-16h12L36 31l19 18H42L27 33v16h-9z' fill='%2309090b'/%3E%3C/svg%3E">

<style>
:root{
--bg:#090a0c;
--surface:#101114;
--surface2:#15161a;
--surface3:#1c1d21;
--line:rgba(255,255,255,.075);
--text:#f2f0eb;
--muted:#777a80;
--gold:#d6b27b;
--gold2:#f0d5a6;
--green:#83c6a1;
--red:#e77d7d;
--font:'Manrope',sans-serif;
--mono:'DM Mono',monospace;
--radius:15px;
}

*{box-sizing:border-box;margin:0;padding:0}
html,body{width:100%;height:100%;overflow:hidden}
body{
background:
radial-gradient(ellipse at 75% -20%,rgba(214,178,123,.11),transparent 45%),
var(--bg);
color:var(--text);
font-family:var(--font);
font-size:13px;
}
button,input,textarea{font:inherit}
button{cursor:pointer}
button:disabled{opacity:.45;cursor:not-allowed}
.hidden{display:none!important}
.app{height:100dvh;display:flex;flex-direction:column;padding:16px 22px;gap:14px;max-width:1800px;margin:auto}

/* HEADER */
.header{
height:58px;flex-shrink:0;
display:flex;align-items:center;justify-content:space-between;
border-bottom:1px solid var(--line);padding-bottom:12px;
}
.brand{display:flex;align-items:center;gap:12px}
.brand-icon{
width:39px;height:39px;border-radius:12px;
background:linear-gradient(145deg,#efd5a6,#b88e52);
display:grid;place-items:center;color:#111;font-size:21px;font-weight:800;
box-shadow:0 5px 25px rgba(214,178,123,.15)
}
.brand-name{font-size:17px;font-weight:800;letter-spacing:-.8px}
.brand-sub{font-family:var(--mono);font-size:9px;color:var(--muted);letter-spacing:1.4px;margin-top:2px}
.header-right{display:flex;align-items:center;gap:9px}
.status{
display:flex;align-items:center;gap:8px;padding:8px 12px;
background:var(--surface);border:1px solid var(--line);
border-radius:30px;color:#a5a5a5;font-size:11px
}
.dot{width:7px;height:7px;border-radius:50%;background:var(--green);box-shadow:0 0 10px var(--green)}
.metric{font-family:var(--mono);font-size:11px;color:var(--muted)}
.metric strong{color:var(--gold);font-weight:500}

/* NAV */
.nav{display:flex;gap:5px;align-items:center}
.nav-btn{
border:1px solid transparent;background:transparent;color:var(--muted);
padding:9px 15px;border-radius:9px;font-weight:700;font-size:12px;
transition:.2s
}
.nav-btn:hover{background:var(--surface2);color:var(--text)}
.nav-btn.active{background:rgba(214,178,123,.12);border-color:rgba(214,178,123,.2);color:var(--gold2)}
.nav-count{font-family:var(--mono);font-size:10px;margin-left:7px;opacity:.75}

/* MAIN */
.workspace{flex:1;min-height:0;display:grid;grid-template-columns:minmax(330px,390px) minmax(0,1fr);gap:15px}
.panel{
background:rgba(16,17,20,.94);border:1px solid var(--line);
border-radius:var(--radius);min-width:0;min-height:0;overflow:hidden
}
.controls{display:flex;flex-direction:column;padding:18px;gap:13px}
.panel-heading{display:flex;justify-content:space-between;align-items:center}
.eyebrow{font-size:10px;letter-spacing:1.7px;color:var(--muted);font-weight:800;text-transform:uppercase}
.mode{font-size:10px;color:var(--gold);font-family:var(--mono);background:rgba(214,178,123,.09);padding:5px 9px;border-radius:6px}

.field{display:flex;flex-direction:column;gap:7px}
.field-head{display:flex;justify-content:space-between;align-items:center}
.field-label{font-size:11px;color:#b9b8b4;font-weight:700}
.field-hint{font-family:var(--mono);font-size:10px;color:var(--muted)}

.frames{display:grid;grid-template-columns:1fr 1fr;gap:9px}
.drop{
position:relative;height:91px;border:1px dashed #414047;border-radius:10px;
background:linear-gradient(145deg,#151519,#101114);
display:flex;flex-direction:column;align-items:center;justify-content:center;
gap:5px;cursor:pointer;overflow:hidden;transition:.2s
}
.drop:hover,.drop.dragover{border-color:var(--gold);background:#1b1915}
.drop input{display:none}
.drop-icon{font-size:20px;color:var(--gold)}
.drop strong{font-size:11px}
.drop small{font-size:9px;color:var(--muted)}
.drop img.preview-img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.preview-overlay{
position:absolute;bottom:5px;left:5px;right:5px;
display:flex;justify-content:space-between;align-items:center;
padding:5px 7px;background:#090a0ce8;border-radius:6px;
font-size:9px;z-index:2
}
.clear-img{background:none;border:0;color:var(--red);font-size:14px}

textarea{
width:100%;height:116px;resize:none;background:#0b0c0f;
border:1px solid var(--line);border-radius:10px;padding:12px;
color:var(--text);outline:none;font-size:12px;line-height:1.65;
}
textarea:focus{border-color:rgba(214,178,123,.55)}
textarea::placeholder{color:#55565b}

.pills{display:flex;flex-wrap:wrap;gap:6px}
.pill{
border:1px solid var(--line);border-radius:7px;background:#121317;
color:#898a8d;padding:7px 11px;font-size:10px;font-family:var(--mono);
transition:.18s
}
.pill:hover{border-color:#666}
.pill.active{background:rgba(214,178,123,.13);border-color:rgba(214,178,123,.5);color:var(--gold2)}

.range-row{display:flex;align-items:center;gap:12px;background:#0c0d10;padding:9px 12px;border:1px solid var(--line);border-radius:9px}
input[type=range]{flex:1;accent-color:var(--gold);min-width:0}
.range-value{font-family:var(--mono);color:var(--gold);min-width:43px;text-align:right;font-size:11px}

.proxy{
display:flex;align-items:center;justify-content:space-between;
padding:10px 12px;background:#0d0e11;border:1px solid var(--line);border-radius:9px
}
.proxy strong{font-size:11px;display:block}
.proxy small{font-family:var(--mono);font-size:9px;color:var(--muted)}
.switch{width:36px;height:20px;position:relative}
.switch input{display:none}
.switch span{position:absolute;inset:0;background:#36373c;border-radius:20px;cursor:pointer}
.switch span:before{content:"";position:absolute;width:14px;height:14px;top:3px;left:3px;background:#fff;border-radius:50%;transition:.2s}
.switch input:checked+span{background:var(--gold)}
.switch input:checked+span:before{transform:translateX(16px);background:#151515}

.generate{
margin-top:auto;width:100%;height:46px;border:0;border-radius:10px;
background:linear-gradient(115deg,#ecd4a7,#c49b61);
color:#15110b;font-size:12px;font-weight:800;letter-spacing:.2px;
box-shadow:0 8px 25px rgba(214,178,123,.12);transition:.2s
}
.generate:hover:not(:disabled){filter:brightness(1.08);transform:translateY(-1px)}
.cost{font-family:var(--mono);font-size:10px;color:var(--gold)}

/* RIGHT PANEL */
.stage-panel{display:flex;flex-direction:column;padding:16px;gap:12px}
.stage-top{display:flex;align-items:center;justify-content:space-between;gap:10px}
.stage-title{font-size:13px;font-weight:800}
.stage-sub{font-size:10px;color:var(--muted);margin-top:3px}
.actions{display:flex;gap:6px;align-items:center}
.ghost{
border:1px solid var(--line);background:#15161a;color:#aaa;
border-radius:7px;padding:7px 10px;font-size:10px;font-weight:700
}
.ghost:hover{border-color:var(--gold);color:var(--gold)}
.danger-btn{color:var(--red)}
.danger-btn:hover{border-color:var(--red);color:var(--red)}

.screen{
position:relative;flex:1;min-height:150px;overflow:hidden;border-radius:11px;
background:
radial-gradient(ellipse at 50% 45%,rgba(214,178,123,.08),transparent 55%),
#08090b;border:1px solid var(--line);
display:flex;align-items:center;justify-content:center
}
.screen video{position:absolute;width:100%;height:100%;inset:0;object-fit:contain;background:#000}
.empty{text-align:center;max-width:450px;padding:25px}
.empty-symbol{
width:56px;height:56px;border:1px solid rgba(214,178,123,.28);
border-radius:17px;display:grid;place-items:center;color:var(--gold);
font-size:25px;margin:0 auto 16px;background:rgba(214,178,123,.06)
}
.empty h2{font-size:20px;letter-spacing:-.8px;margin-bottom:7px}
.empty p{font-size:11px;color:var(--muted);line-height:1.8}
.loader{width:35px;height:35px;border:2px solid #39352e;border-top-color:var(--gold);border-radius:50%;animation:spin .8s linear infinite;margin:0 auto 14px}
@keyframes spin{to{transform:rotate(360deg)}}

.steps{display:grid;grid-template-columns:repeat(5,1fr);gap:7px}
.step{
padding:9px;background:#111216;border:1px solid var(--line);border-radius:8px;
font-size:10px;color:#64666c
}
.step b{display:block;font-family:var(--mono);font-size:9px;margin-bottom:4px;opacity:.7}
.step.active{color:var(--gold);border-color:rgba(214,178,123,.45);background:rgba(214,178,123,.07)}
.step.done{color:var(--green);border-color:rgba(131,198,161,.2)}
.step.error{color:var(--red)}

.bottom{height:170px;flex-shrink:0;display:grid;grid-template-columns:1fr 1fr;gap:10px;min-height:0}
.dock{background:#0d0e11;border:1px solid var(--line);border-radius:10px;padding:11px;display:flex;flex-direction:column;min-height:0}
.dock-head{display:flex;align-items:center;justify-content:space-between;margin-bottom:8px}
.dock-title{font-size:10px;font-weight:800;letter-spacing:.8px;color:#aaa}
.scroll{flex:1;min-height:0;overflow:auto;display:flex;flex-direction:column;gap:6px;scrollbar-width:thin;scrollbar-color:#343434 transparent}

.task{
padding:8px 9px;border:1px solid var(--line);border-radius:7px;
background:#141519;cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:8px
}
.task:hover,.task.selected{border-color:rgba(214,178,123,.4)}
.task-info{min-width:0;flex:1}
.task-meta{font-family:var(--mono);font-size:9px;color:var(--muted);margin-bottom:4px}
.task-prompt{font-size:10px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.task-tools{display:flex;gap:5px}
.mini{
border:1px solid var(--line);background:#1a1b20;color:#999;
border-radius:5px;padding:5px 7px;font-size:9px;white-space:nowrap
}
.mini:hover{color:var(--gold);border-color:var(--gold)}
.mini.del:hover{color:var(--red);border-color:var(--red)}

.console{font-family:var(--mono);font-size:9px;color:#9b9da3;line-height:1.7;overflow-wrap:anywhere}
.console-line.err{color:var(--red)}

/* GALLERY */
.gallery-view{flex:1;min-height:0;display:flex;flex-direction:column;gap:12px}
.gallery-toolbar{display:flex;align-items:center;justify-content:space-between}
.gallery-grid{
flex:1;min-height:0;overflow:auto;display:grid;
grid-template-columns:repeat(auto-fill,minmax(230px,1fr));
align-content:start;gap:12px;padding:2px
}
.gallery-card{background:#141519;border:1px solid var(--line);border-radius:10px;overflow:hidden}
.gallery-media{aspect-ratio:16/9;background:#050506}
.gallery-media video{width:100%;height:100%;object-fit:contain;display:block}
.gallery-body{padding:10px;display:flex;flex-direction:column;gap:8px}
.gallery-prompt{font-size:10px;line-height:1.6;color:#bbb;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.gallery-meta{font-family:var(--mono);font-size:9px;color:var(--muted)}
.gallery-actions{display:flex;justify-content:space-between;align-items:center;gap:6px}
.download{color:var(--gold);text-decoration:none;font-size:10px;font-weight:700}
.empty-gallery{text-align:center;color:var(--muted);padding:55px 15px;grid-column:1/-1}

/* MODAL */
.modal-backdrop{
position:fixed;inset:0;background:rgba(0,0,0,.75);backdrop-filter:blur(7px);
display:none;align-items:center;justify-content:center;z-index:100;padding:20px
}
.modal-backdrop.show{display:flex}
.modal{width:100%;max-width:370px;background:#17181c;border:1px solid var(--line);border-radius:15px;padding:22px;box-shadow:0 20px 70px #000}
.modal h3{font-size:16px;margin-bottom:8px}
.modal p{font-size:11px;color:var(--muted);line-height:1.7;margin-bottom:18px}
.modal-actions{display:flex;justify-content:flex-end;gap:8px}
.modal-actions button{padding:9px 14px;border-radius:7px;border:1px solid var(--line);background:#222329;color:#ddd;font-size:11px}
.modal-actions .confirm{background:#a84e4e;border-color:#a84e4e;color:white}

/* RESPONSIVE */
@media(max-width:1050px){
html,body{height:auto;min-height:100%;overflow:auto}
.app{height:auto;min-height:100dvh;padding:12px;overflow:visible}
.workspace{grid-template-columns:1fr}
.controls{min-height:0}
.stage-panel{min-height:650px}
.screen{min-height:280px;flex:none}
.bottom{height:190px}
}
@media(max-width:600px){
.header{height:auto;align-items:flex-start;gap:10px;flex-wrap:wrap}
.header-right{width:100%;justify-content:space-between}
.brand-name{font-size:15px}
.nav-btn{padding:8px 10px;font-size:10px}
.workspace{gap:10px}
.controls{padding:14px}
.stage-panel{padding:12px;min-height:620px}
.stage-top{align-items:flex-start;flex-wrap:wrap}
.screen{min-height:230px}
.steps{grid-template-columns:repeat(3,1fr)}
.bottom{height:300px;grid-template-columns:1fr}
.dock{min-height:130px}
.gallery-grid{grid-template-columns:1fr 1fr;gap:8px}
.gallery-body{padding:8px}
.gallery-actions{flex-wrap:wrap}
}
@media(max-width:380px){
.gallery-grid{grid-template-columns:1fr}
.header-right .status{font-size:9px}
}
</style>
</head>

<body>
<div class="app">

<header class="header">
    <div class="brand">
        <div class="brand-icon">K</div>
        <div>
            <div class="brand-name">KLING3 STUDIO</div>
            <div class="brand-sub">WAN 3.0 · CINEMA ENGINE</div>
        </div>
    </div>

    <div class="header-right">
        <div class="status"><span class="dot"></span><span id="emailBadge">Stüdyo hazır</span></div>
        <div class="metric">KREDİ <strong id="creditBadge">—</strong></div>
        <div class="metric">SÜRE <strong id="timerBadge">0s</strong></div>
    </div>
</header>

<div class="nav">
    <button class="nav-btn active" data-view="studio">✳ Üretim Stüdyosu</button>
    <button class="nav-btn" data-view="gallery">▦ Galeri <span class="nav-count" id="galleryCount">0</span></button>
</div>

<main class="workspace">

<section class="panel controls" id="controlPanel">
    <div class="panel-heading">
        <span class="eyebrow">Creation workspace</span>
        <span class="mode" id="detectedModeBadge">TEXT TO VIDEO</span>
    </div>

    <form id="genForm" style="display:flex;flex-direction:column;gap:12px;flex:1;min-height:0">

        <div class="field">
            <div class="field-head">
                <span class="field-label">Referans kareler</span>
                <span class="field-hint">OPTIONAL</span>
            </div>

            <div class="frames">
                <label class="drop" id="startDrop">
                    <input type="file" id="startInput" accept="image/*">
                    <span class="drop-icon">＋</span>
                    <strong>Start Frame</strong>
                    <small>Başlangıç görseli</small>
                </label>

                <label class="drop" id="endDrop">
                    <input type="file" id="endInput" accept="image/*">
                    <span class="drop-icon">＋</span>
                    <strong>End Frame</strong>
                    <small>Bitiş görseli</small>
                </label>
            </div>
        </div>

        <div class="field">
            <div class="field-head">
                <span class="field-label">Sahne açıklaması</span>
                <button type="button" class="ghost" id="copyInputPrompt">Kopyala</button>
            </div>
            <textarea id="promptInput" placeholder="Sahneyi, karakterleri, kamera hareketini ve atmosferi anlat...">hello</textarea>
        </div>

        <div class="field">
            <div class="field-head">
                <span class="field-label">Çözünürlük</span>
                <span class="cost" id="costEstimate">42 kredi</span>
            </div>
            <div class="pills" id="resPills">
                <button type="button" class="pill active" data-res="480P">480P</button>
                <button type="button" class="pill" data-res="720P">720P</button>
                <button type="button" class="pill" data-res="1080P">1080P</button>
            </div>
        </div>

        <div class="field">
            <div class="field-head">
                <span class="field-label">Video süresi</span>
                <span class="field-hint">2–15 SANİYE</span>
            </div>
            <div class="range-row">
                <input type="range" id="durationSlider" min="2" max="15" value="6">
                <span class="range-value" id="durationVal">6 sn</span>
            </div>
        </div>

        <div class="field">
            <span class="field-label">En / boy oranı</span>
            <div class="pills" id="ratioPills">
                <button type="button" class="pill active" data-ratio="adaptive">AUTO</button>
                <button type="button" class="pill" data-ratio="16:9">16:9</button>
                <button type="button" class="pill" data-ratio="9:16">9:16</button>
                <button type="button" class="pill" data-ratio="1:1">1:1</button>
                <button type="button" class="pill" data-ratio="4:3">4:3</button>
                <button type="button" class="pill" data-ratio="3:4">3:4</button>
            </div>
        </div>

        <div class="proxy">
            <div>
                <strong>Webshare Proxy</strong>
                <small>p.webshare.io · rotate</small>
            </div>
            <label class="switch">
                <input type="checkbox" id="proxyToggle" {{ 'checked' if proxy_default else '' }}>
                <span></span>
            </label>
        </div>

        <button type="submit" class="generate" id="submitBtn">✦ &nbsp; SAHNEYİ OLUŞTUR</button>
    </form>
</section>

<section class="panel stage-panel" id="stagePanel">

    <div class="stage-top">
        <div>
            <div class="stage-title" id="stageTitle">Sinematik üretim alanı</div>
            <div class="stage-sub" id="stageSubtitle">Yeni sahneni oluştur ve sonucu burada izle.</div>
        </div>

        <div class="actions">
            <a class="ghost hidden" id="stageDownloadBtn" href="#" download>↓ MP4</a>
            <button class="ghost danger-btn hidden" id="deleteSelectedBtn">Sil</button>
        </div>
    </div>

    <div class="screen">
        <div class="empty" id="emptyStage">
            <div class="empty-symbol">✳</div>
            <h2>Bir sahne hayal et.</h2>
            <p>
                WAN 3.0 ile fikirlerini sinematik videolara dönüştür.
                Promptunu yaz, istersen başlangıç ve bitiş karelerini ekle.
            </p>
        </div>

        <div class="empty hidden" id="loadingStage">
            <div class="loader"></div>
            <h2 id="loadingTitle">Hazırlanıyor...</h2>
            <p id="loadingSub">Üretim adımları takip ediliyor.</p>
        </div>

        <video id="resultVideo" class="hidden" controls autoplay muted loop playsinline></video>
    </div>

    <div class="steps">
        <div class="step" data-step="auth"><b>01 / AUTH</b>Hesap</div>
        <div class="step" data-step="upload"><b>02 / MEDIA</b>Görseller</div>
        <div class="step" data-step="submit"><b>03 / SUBMIT</b>İstek</div>
        <div class="step" data-step="polling"><b>04 / RENDER</b>Render</div>
        <div class="step" data-step="done"><b>05 / EXPORT</b>İndir</div>
    </div>

    <div class="bottom">
        <div class="dock">
            <div class="dock-head">
                <span class="dock-title">ÜRETİM GEÇMİŞİ</span>
                <span class="field-hint" id="activeCount">0 AKTİF</span>
            </div>
            <div class="scroll" id="taskList">
                <div class="field-hint">Henüz görev yok.</div>
            </div>
        </div>

        <div class="dock">
            <div class="dock-head">
                <span class="dock-title">CANLI SİSTEM GÜNLÜĞÜ</span>
                <span class="field-hint">LIVE</span>
            </div>
            <div class="scroll console" id="consoleBox">
                <div>[READY] Cinema Studio başlatıldı.</div>
            </div>
        </div>
    </div>

    <div class="gallery-view hidden" id="galleryView">
        <div class="gallery-toolbar">
            <div>
                <div class="stage-title">Kütüphane</div>
                <div class="stage-sub">Üretilen videoların ve içeriklerin.</div>
            </div>
            <button class="ghost danger-btn" id="deleteAllGallery">Tümünü temizle</button>
        </div>
        <div class="gallery-grid" id="galleryGrid"></div>
    </div>

</section>
</main>
</div>

<div class="modal-backdrop" id="confirmModal">
    <div class="modal">
        <h3 id="modalTitle">İçerik silinsin mi?</h3>
        <p id="modalText">Bu işlem geri alınamaz. Devam etmek istiyor musun?</p>
        <div class="modal-actions">
            <button id="modalCancel">Vazgeç</button>
            <button class="confirm" id="modalConfirm">Sil</button>
        </div>
    </div>
</div>

<script>
const state={
    resolution:"480P",
    ratio:"adaptive",
    duration:6,
    startFile:null,
    endFile:null,
    selectedJobId:null,
    jobs:[],
    pollTimer:null,
    activeView:"studio",
    modalAction:null,
    lastRenderedLogs:"",
    lastVideo:null
};

const RATES={"480P":7,"720P":13,"1080P":25};
const STEP_ORDER=["auth","upload","submit","polling","download","done"];
const el=id=>document.getElementById(id);

function escapeHtml(str){
    return String(str||"").replace(/[&<>"']/g,c=>({
        "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
    }[c]));
}

async function copyText(text,btn){
    try{
        await navigator.clipboard.writeText(text);
        if(btn){
            const old=btn.textContent;
            btn.textContent="Kopyalandı ✓";
            setTimeout(()=>btn.textContent=old,1300);
        }
    }catch(e){}
}

el("copyInputPrompt").addEventListener("click",e=>{
    copyText(el("promptInput").value,e.currentTarget);
});

function updateMode(){
    const a=!!state.startFile;
    const b=!!state.endFile;
    el("detectedModeBadge").textContent=
        a&&b?"START + END":
        a?"START FRAME":
        b?"END FRAME":"TEXT TO VIDEO";
}

function updateCost(){
    const rate=RATES[state.resolution]||7;
    el("costEstimate").textContent=
        `${state.duration*rate} kredi`;
}

el("resPills").addEventListener("click",e=>{
    const btn=e.target.closest("[data-res]");
    if(!btn)return;
    state.resolution=btn.dataset.res;
    el("resPills").querySelectorAll(".pill").forEach(b=>
        b.classList.toggle("active",b===btn)
    );
    updateCost();
});

el("ratioPills").addEventListener("click",e=>{
    const btn=e.target.closest("[data-ratio]");
    if(!btn)return;
    state.ratio=btn.dataset.ratio;
    el("ratioPills").querySelectorAll(".pill").forEach(b=>
        b.classList.toggle("active",b===btn)
    );
});

el("durationSlider").addEventListener("input",e=>{
    state.duration=Number(e.target.value);
    el("durationVal").textContent=state.duration+" sn";
    updateCost();
});

function bindDropzone(dropId,inputId,key){
    const drop=el(dropId);
    const input=el(inputId);

    function preview(file){
        if(state[key] && state[key]._previewUrl){
            URL.revokeObjectURL(state[key]._previewUrl);
        }

        state[key]=file;
        drop.querySelectorAll(".preview-img,.preview-overlay").forEach(n=>n.remove());

        if(!file){
            input.value="";
            updateMode();
            return;
        }

        file._previewUrl=URL.createObjectURL(file);

        const img=document.createElement("img");
        img.src=file._previewUrl;
        img.className="preview-img";

        const overlay=document.createElement("div");
        overlay.className="preview-overlay";
        overlay.innerHTML=`
            <span>${escapeHtml(file.name.slice(0,18))}</span>
            <button type="button" class="clear-img">✕</button>
        `;

        overlay.querySelector("button").addEventListener("click",ev=>{
            ev.preventDefault();
            ev.stopPropagation();
            preview(null);
        });

        drop.append(img,overlay);
        updateMode();
    }

    input.addEventListener("change",()=>{
        if(input.files[0])preview(input.files[0]);
    });

    drop.addEventListener("dragover",e=>{
        e.preventDefault();
        drop.classList.add("dragover");
    });

    drop.addEventListener("dragleave",()=>{
        drop.classList.remove("dragover");
    });

    drop.addEventListener("drop",e=>{
        e.preventDefault();
        drop.classList.remove("dragover");
        if(e.dataTransfer.files[0]){
            const file=e.dataTransfer.files[0];
            if(!file.type.startsWith("image/"))return;
            const dt=new DataTransfer();
            dt.items.add(file);
            input.files=dt.files;
            preview(file);
        }
    });
}

bindDropzone("startDrop","startInput","startFile");
bindDropzone("endDrop","endInput","endFile");

function updateStepper(step,status){
    const idx=STEP_ORDER.indexOf(step);

    document.querySelectorAll(".step").forEach(item=>{
        const s=STEP_ORDER.indexOf(item.dataset.step);
        item.classList.remove("active","done","error");

        if(status==="failed"&&s===idx)item.classList.add("error");
        else if(status==="completed"||(idx>-1&&s<idx))item.classList.add("done");
        else if(s===idx)item.classList.add("active");
    });
}

function renderSelectedJob(job){
    if(!job)return;

    if(job.email)el("emailBadge").textContent=job.email;
    if(job.credits!==null&&job.credits!==undefined)
        el("creditBadge").textContent=job.credits;

    el("timerBadge").textContent=(job.elapsed||0)+"s";

    updateStepper(job.step,job.status);

    const logKey=job.id+":"+JSON.stringify(job.logs||[]);

    if(state.lastRenderedLogs!==logKey){
        state.lastRenderedLogs=logKey;

        el("consoleBox").innerHTML=(job.logs||[]).map(line=>`
            <div class="console-line ${line.includes("HATA:")?"err":""}">
                ${escapeHtml(line)}
            </div>
        `).join("")||"<div>Bekleniyor...</div>";

        el("consoleBox").scrollTop=el("consoleBox").scrollHeight;
    }

    const vid=el("resultVideo");

    if(job.status==="completed"&&job.local_videos?.length){
        el("emptyStage").classList.add("hidden");
        el("loadingStage").classList.add("hidden");

        const src=job.local_videos[0];

        if(vid.dataset.src!==src){
            vid.dataset.src=src;
            vid.src=src;
            vid.load();
            vid.play().catch(()=>{});
        }

        vid.classList.remove("hidden");
        el("stageDownloadBtn").href=src;
        el("stageDownloadBtn").classList.remove("hidden");

        el("stageTitle").textContent="Üretim tamamlandı";
        el("stageSubtitle").textContent=job.resolution+" · "+job.duration+" saniye · "+job.ratio;

    }else if(job.status==="failed"){
        vid.classList.add("hidden");
        el("stageDownloadBtn").classList.add("hidden");
        el("emptyStage").classList.add("hidden");
        el("loadingStage").classList.remove("hidden");
        el("loadingTitle").textContent="Üretim başarısız";
        el("loadingSub").textContent=job.error||"Bilinmeyen hata";

        el("stageTitle").textContent="İşlem başarısız";
        el("stageSubtitle").textContent="Hata ayrıntıları sistem günlüğünde.";

    }else{
        vid.classList.add("hidden");
        el("stageDownloadBtn").classList.add("hidden");
        el("emptyStage").classList.add("hidden");
        el("loadingStage").classList.remove("hidden");

        el("loadingTitle").textContent=job.step_label||"İşleniyor...";
        el("loadingSub").textContent=job.step==="polling"
            ?`Render devam ediyor · ${job.poll_elapsed||0} saniye`
            :"Üretim adımları takip ediliyor.";

        el("stageTitle").textContent="Sahne işleniyor";
        el("stageSubtitle").textContent="Görev tamamlanana kadar bekle.";
    }

    el("deleteSelectedBtn").classList.toggle(
        "hidden",
        job.status==="running"||job.status==="queued"
    );
}

function renderTaskCards(jobs){
    const list=el("taskList");

    if(!jobs.length){
        list.innerHTML='<div class="field-hint">Henüz görev yok.</div>';
        return;
    }

    list.innerHTML=jobs.map(j=>`
        <div class="task ${j.id===state.selectedJobId?"selected":""}" data-id="${escapeHtml(j.id)}">
            <div class="task-info">
                <div class="task-meta">
                    ${escapeHtml(j.status.toUpperCase())} ·
                    ${escapeHtml(j.resolution)} ·
                    ${j.duration}S
                </div>
                <div class="task-prompt">${escapeHtml(j.prompt)}</div>
            </div>
            <div class="task-tools">
                <button class="mini" data-copy="${escapeHtml(j.id)}">Kopya</button>
                ${!["running","queued"].includes(j.status)
                    ?`<button class="mini del" data-delete="${escapeHtml(j.id)}">Sil</button>`
                    :""}
            </div>
        </div>
    `).join("");

    list.querySelectorAll(".task").forEach(card=>{
        card.addEventListener("click",e=>{
            if(e.target.closest("button"))return;
            state.selectedJobId=card.dataset.id;
            state.lastRenderedLogs="";
            const job=state.jobs.find(j=>j.id===state.selectedJobId);
            renderSelectedJob(job);
            renderTaskCards(state.jobs);
        });
    });

    list.querySelectorAll("[data-copy]").forEach(btn=>{
        btn.addEventListener("click",e=>{
            e.stopPropagation();
            const job=state.jobs.find(j=>j.id===btn.dataset.copy);
            if(job)copyText(job.prompt,btn);
        });
    });

    list.querySelectorAll("[data-delete]").forEach(btn=>{
        btn.addEventListener("click",e=>{
            e.stopPropagation();
            confirmAction(
                "Görevi sil",
                "Bu görev ve indirilmiş video dosyaları kalıcı olarak silinecek.",
                ()=>deleteJob(btn.dataset.delete)
            );
        });
    });
}

function renderGallery(jobs){
    const done=jobs.filter(j=>
        j.status==="completed"&&j.local_videos?.length
    );

    el("galleryCount").textContent=done.length;

    const grid=el("galleryGrid");

    if(!done.length){
        grid.innerHTML=`
            <div class="empty-gallery">
                <div style="font-size:30px;margin-bottom:12px">▦</div>
                <div>Henüz galeride içerik bulunmuyor.</div>
            </div>
        `;
        return;
    }

    grid.innerHTML=done.map(j=>`
        <article class="gallery-card">
            <div class="gallery-media">
                <video src="${escapeHtml(j.local_videos[0])}" controls muted loop playsinline preload="metadata"></video>
            </div>
            <div class="gallery-body">
                <div class="gallery-meta">
                    ${escapeHtml(j.resolution)} · ${j.duration}S · ${escapeHtml(j.ratio)}
                </div>
                <div class="gallery-prompt" title="${escapeHtml(j.prompt)}">
                    ${escapeHtml(j.prompt)}
                </div>
                <div class="gallery-actions">
                    <button class="mini" data-gallery-copy="${escapeHtml(j.id)}">Prompt kopyala</button>
                    <a class="download" href="${escapeHtml(j.local_videos[0])}" download>↓ İndir</a>
                    <button class="mini del" data-gallery-delete="${escapeHtml(j.id)}">Sil</button>
                </div>
            </div>
        </article>
    `).join("");

    grid.querySelectorAll("[data-gallery-copy]").forEach(btn=>{
        btn.addEventListener("click",()=>{
            const job=state.jobs.find(j=>j.id===btn.dataset.galleryCopy);
            if(job)copyText(job.prompt,btn);
        });
    });

    grid.querySelectorAll("[data-gallery-delete]").forEach(btn=>{
        btn.addEventListener("click",()=>{
            confirmAction(
                "Galeriden kaldır",
                "Video dosyası ve ilgili görev kaydı kalıcı olarak silinecek.",
                ()=>deleteJob(btn.dataset.galleryDelete)
            );
        });
    });
}

async function syncJobs(){
    try{
        const res=await fetch("/api/jobs");
        const data=await res.json();

        if(!res.ok)throw new Error(data.error||"Görevler alınamadı.");

        state.jobs=data.jobs||[];

        const active=state.jobs.filter(j=>
            j.status==="running"||j.status==="queued"
        );

        el("activeCount").textContent=active.length+" AKTİF";

        if(state.selectedJobId&&!state.jobs.some(j=>j.id===state.selectedJobId)){
            state.selectedJobId=null;
        }

        if(!state.selectedJobId&&state.jobs.length){
            state.selectedJobId=(active[0]||state.jobs[0]).id;
        }

        const selected=state.jobs.find(j=>j.id===state.selectedJobId);

        if(selected){
            renderSelectedJob(selected);
        }else{
            el("emptyStage").classList.remove("hidden");
            el("loadingStage").classList.add("hidden");
            el("resultVideo").classList.add("hidden");
            el("deleteSelectedBtn").classList.add("hidden");
            el("stageDownloadBtn").classList.add("hidden");
            el("stageTitle").textContent="Sinematik üretim alanı";
            el("stageSubtitle").textContent="Yeni sahneni oluştur.";
        }

        renderTaskCards(state.jobs);
        renderGallery(state.jobs);

        if(active.length){
            ensurePolling();
        }else if(state.pollTimer){
            clearInterval(state.pollTimer);
            state.pollTimer=null;
        }

    }catch(err){
        console.error(err);
    }
}

function ensurePolling(){
    if(!state.pollTimer){
        state.pollTimer=setInterval(syncJobs,1500);
    }
}

async function deleteJob(id){
    try{
        const res=await fetch("/api/jobs/"+encodeURIComponent(id),{
            method:"DELETE"
        });

        const data=await res.json();

        if(!res.ok){
            alert(data.error||"Silme işlemi başarısız.");
            return;
        }

        if(state.selectedJobId===id){
            state.selectedJobId=null;
            state.lastRenderedLogs="";
            el("resultVideo").removeAttribute("src");
            el("resultVideo").removeAttribute("data-src");
        }

        await syncJobs();

    }catch(err){
        alert("Silme hatası: "+err.message);
    }
}

async function deleteAllGallery(){
    const ids=state.jobs
        .filter(j=>j.status==="completed"&&j.local_videos?.length)
        .map(j=>j.id);

    if(!ids.length)return;

    try{
        const res=await fetch("/api/jobs/bulk-delete",{
            method:"POST",
            headers:{"Content-Type":"application/json"},
            body:JSON.stringify({ids})
        });

        const data=await res.json();

        if(!res.ok){
            alert(data.error||"Toplu silme başarısız.");
            return;
        }

        if(ids.includes(state.selectedJobId)){
            state.selectedJobId=null;
            state.lastRenderedLogs="";
        }

        await syncJobs();

    }catch(err){
        alert("Silme hatası: "+err.message);
    }
}

function confirmAction(title,message,callback){
    el("modalTitle").textContent=title;
    el("modalText").textContent=message;
    state.modalAction=callback;
    el("confirmModal").classList.add("show");
}

el("modalCancel").addEventListener("click",()=>{
    el("confirmModal").classList.remove("show");
    state.modalAction=null;
});

el("modalConfirm").addEventListener("click",async()=>{
    const action=state.modalAction;
    el("confirmModal").classList.remove("show");
    state.modalAction=null;
    if(action)await action();
});

el("confirmModal").addEventListener("click",e=>{
    if(e.target===el("confirmModal")){
        el("confirmModal").classList.remove("show");
        state.modalAction=null;
    }
});

el("deleteSelectedBtn").addEventListener("click",()=>{
    if(!state.selectedJobId)return;

    confirmAction(
        "Görevi sil",
        "Görev ve indirilen video dosyaları kalıcı olarak kaldırılacak.",
        ()=>deleteJob(state.selectedJobId)
    );
});

el("deleteAllGallery").addEventListener("click",()=>{
    confirmAction(
        "Galeriyi temizle",
        "Tamamlanmış tüm görevler ve yerel video dosyaları silinecek. Bu işlem geri alınamaz.",
        deleteAllGallery
    );
});

document.querySelectorAll(".nav-btn").forEach(btn=>{
    btn.addEventListener("click",()=>{
        const view=btn.dataset.view;
        state.activeView=view;

        document.querySelectorAll(".nav-btn").forEach(b=>
            b.classList.toggle("active",b===btn)
        );

        const gallery=view==="gallery";

        el("controlPanel").classList.toggle("hidden",gallery);
        el("stageTitle").parentElement.classList.toggle("hidden",gallery);
        el("stageDownloadBtn").classList.add("hidden");
        el("stagePanel").classList.toggle("gallery-mode",gallery);

        el("screen").classList.toggle("hidden",gallery);
        el("galleryView").classList.toggle("hidden",!gallery);

        el("stagePanel").querySelector(".screen").classList.toggle("hidden",gallery);
        el("stagePanel").querySelector(".steps").classList.toggle("hidden",gallery);
        el("stagePanel").querySelector(".bottom").classList.toggle("hidden",gallery);

        if(gallery){
            el("stagePanel").style.gridColumn="1/-1";
            el("stagePanel").style.minHeight="0";
            el("stagePanel").style.height="100%";
            el("stagePanel").style.overflow="hidden";
        }else{
            el("stagePanel").style.gridColumn="";
            el("stagePanel").style.height="";
            el("stagePanel").style.overflow="";
        }
    });
});

el("genForm").addEventListener("submit",async e=>{
    e.preventDefault();

    const btn=el("submitBtn");
    btn.disabled=true;
    btn.textContent="SAHNE HAZIRLANIYOR...";

    try{
        const fd=new FormData();

        fd.append("prompt",el("promptInput").value.trim()||"hello");
        fd.append("resolution",state.resolution);
        fd.append("duration",String(state.duration));
        fd.append("ratio",state.ratio);
        fd.append("proxy_mode",el("proxyToggle").checked?"1":"0");

        if(state.startFile)fd.append("start_image",state.startFile);
        if(state.endFile)fd.append("end_image",state.endFile);

        const res=await fetch("/api/generate",{
            method:"POST",
            body:fd
        });

        const data=await res.json();

        if(!res.ok){
            throw new Error(data.error||"Üretim başlatılamadı.");
        }

        state.selectedJobId=data.job_id;
        state.lastRenderedLogs="";
        state.activeView="studio";

        document.querySelector('[data-view="studio"]').click();

        await syncJobs();
        ensurePolling();

    }catch(err){
        alert(err.message);
    }finally{
        btn.disabled=false;
        btn.innerHTML="✦ &nbsp; SAHNEYİ OLUŞTUR";
    }
});

window.addEventListener("DOMContentLoaded",async()=>{
    updateCost();
    await syncJobs();

    if(state.jobs.some(j=>j.status==="running"||j.status==="queued")){
        ensurePolling();
    }
});
</script>
</body>
</html>
"""


@app.route("/")
def index():
    return render_template_string(
        HTML_PAGE,
        proxy_default=kling3IO.PROXY_MODE
    )


@app.route("/api/generate", methods=["POST"])
def api_generate():
    prompt = (request.form.get("prompt") or "hello").strip()

    resolution = request.form.get("resolution", "480P")
    duration = int(request.form.get("duration", 6))
    ratio = request.form.get("ratio", "adaptive")
    use_proxy = request.form.get("proxy_mode", "1") == "1"

    if resolution not in ("480P", "720P", "1080P"):
        return jsonify({"error": "Geçersiz çözünürlük."}), 400

    if not 2 <= duration <= 15:
        return jsonify({"error": "Video süresi 2-15 saniye arasında olmalı."}), 400

    if ratio not in ("adaptive", "16:9", "9:16", "1:1", "4:3", "3:4"):
        return jsonify({"error": "Geçersiz oran."}), 400

    start_file_data = None

    if "start_image" in request.files and request.files["start_image"].filename:
        f = request.files["start_image"]

        if not (f.mimetype or "").startswith("image/"):
            return jsonify({"error": "Start Frame bir görsel olmalı."}), 400

        start_file_data = (
            secure_filename(f.filename) or "start.png",
            f.mimetype or "image/png",
            f.read()
        )

    end_file_data = None

    if "end_image" in request.files and request.files["end_image"].filename:
        f = request.files["end_image"]

        if not (f.mimetype or "").startswith("image/"):
            return jsonify({"error": "End Frame bir görsel olmalı."}), 400

        end_file_data = (
            secure_filename(f.filename) or "end.png",
            f.mimetype or "image/png",
            f.read()
        )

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

    thread = threading.Thread(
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
        daemon=True
    )

    thread.start()

    return jsonify({"job_id": job_id})


@app.route("/api/jobs")
def api_jobs_list():
    with JOBS_LOCK:
        items = [serialize_job(j) for j in JOBS.values()]

    items.sort(
        key=lambda x: x["created_at"],
        reverse=True
    )

    return jsonify({"jobs": items})


@app.route("/api/jobs/<job_id>")
def api_job_status(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)

        if not job:
            return jsonify({"error": "Job bulunamadı"}), 404

        return jsonify(serialize_job(job))


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
def api_job_delete(job_id):
    success, message = remove_job(job_id)

    if not success:
        return jsonify({"error": message}), 404 if "bulunamadı" in message else 409

    return jsonify({
        "success": True,
        "message": message
    })


@app.route("/api/jobs/bulk-delete", methods=["POST"])
def api_jobs_bulk_delete():
    data = request.get_json(silent=True) or {}
    ids = data.get("ids", [])

    if not isinstance(ids, list):
        return jsonify({"error": "Geçersiz görev listesi."}), 400

    deleted = []
    skipped = []

    for job_id in ids:
        if not isinstance(job_id, str):
            continue

        success, _ = remove_job(job_id)

        if success:
            deleted.append(job_id)
        else:
            skipped.append(job_id)

    return jsonify({
        "success": True,
        "deleted": deleted,
        "skipped": skipped,
        "deleted_count": len(deleted)
    })


@app.route("/videos/<path:filename>")
def serve_video(filename):
    safe_name = Path(filename).name

    if safe_name != filename or not safe_name.lower().endswith(".mp4"):
        abort(404)

    return send_from_directory(BASE_DIR, safe_name)


if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=False
    )
