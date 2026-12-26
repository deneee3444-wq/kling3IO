"""
Sahne — Wan 3.0 video stüdyosu (tek dosyalık Flask uygulaması)

Kurulum:
    pip install "flask>=2.2.3" "requests>=2.31.0"

Çalıştırma (kendi fal.ai anahtarınla: https://fal.ai/dashboard/keys):
    macOS / Linux : export FAL_KEY="..." && python app.py
    PowerShell    : $env:FAL_KEY="..." ; python app.py

Sonra: http://127.0.0.1:5000
Not: Üretimler ücretlidir ve fal.ai hesabından düşülür.
"""

import base64
import os
import threading
import time
import uuid
from pathlib import Path

import requests
from flask import Flask, Response, jsonify, request, send_from_directory

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 25 * 1024 * 1024

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = BASE_DIR / "outputs"

FAL_KEY = os.environ.get("FAL_KEY", "").strip()
FAL_QUEUE_URL = os.environ.get("FAL_QUEUE_URL", "https://queue.fal.run").rstrip("/")
MODEL_T2V = "alibaba/wan-3.0/text-to-video"
MODEL_I2V = "alibaba/wan-3.0/image-to-video"

# USD / saniye. fal.ai fiyatları değişebilir; güncelini model sayfasından kontrol et.
RATES = {"480p": 0.05, "720p": 0.10, "1080p": 0.20}
RATIOS = ("adaptive", "16:9", "9:16", "1:1", "4:3", "3:4")
MIN_DURATION, MAX_DURATION = 2, 15
MAX_IMAGE_BYTES = 10 * 1024 * 1024
JOB_TIMEOUT = 30 * 60
POLL_INTERVAL = 3

# Görevler yalnızca bellekte tutulur; videolar outputs/ klasörüne kaydedilir.
JOBS = {}
JOBS_LOCK = threading.Lock()


# --------------------------------------------------------------------------- #
# Görev yardımcıları
# --------------------------------------------------------------------------- #
def update_job(job_id, **changes):
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(changes)


def append_log(job_id, message):
    line = f"[{time.strftime('%H:%M:%S')}] {message}"
    with JOBS_LOCK:
        if job_id in JOBS:
            JOBS[job_id]["logs"].append(line)


def serialize_job(job):
    data = dict(job)
    data["logs"] = list(job["logs"])
    data["elapsed"] = int((job["finished_at"] or time.time()) - job["created_at"])
    return data


def error_text(response):
    """API hata gövdesini okunur tek satıra çevirir."""
    try:
        body = response.json()
        detail = body.get("detail") or body.get("error") or body
        if isinstance(detail, list):
            detail = "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
    except (ValueError, AttributeError):
        detail = response.text
    return f"HTTP {response.status_code}: {str(detail)[:400]}"


def ensure_ok(response):
    if not response.ok:
        raise RuntimeError(error_text(response))
    return response


# --------------------------------------------------------------------------- #
# Üretim
# --------------------------------------------------------------------------- #
def run_job(job_id, model, payload):
    auth = {"Authorization": f"Key {FAL_KEY}"}
    try:
        update_job(job_id, status="running", step="submit")
        append_log(job_id, f"İstek gönderiliyor: {model}")

        # Gönderim bilerek tekrar denenmez: çift ücretlendirmeyi önler.
        submitted = ensure_ok(
            requests.post(f"{FAL_QUEUE_URL}/{model}", headers=auth, json=payload, timeout=120)
        ).json()
        status_url = submitted["status_url"]
        response_url = submitted["response_url"]
        update_job(job_id, request_id=submitted.get("request_id"), step="queue")
        append_log(job_id, f"Kuyruğa alındı: {submitted.get('request_id')}")

        deadline = time.time() + JOB_TIMEOUT
        failures = 0
        last_state = None
        while True:
            if time.time() > deadline:
                raise TimeoutError("Süre aşıldı. İşlemi fal.ai panelinden kontrol et.")
            try:
                res = requests.get(status_url, headers=auth, timeout=30)
                if res.status_code == 429 or res.status_code >= 500:
                    raise requests.RequestException(error_text(res))
                status = ensure_ok(res).json()
                failures = 0
            except requests.RequestException as exc:
                failures += 1
                if failures >= 8:
                    raise
                append_log(job_id, f"Bağlantı sorunu, tekrar deneniyor ({failures}/8): {exc}")
                time.sleep(POLL_INTERVAL)
                continue

            state = status.get("status")
            if state != last_state:
                last_state = state
                if state == "IN_QUEUE":
                    append_log(job_id, f"Sırada bekliyor (konum: {status.get('queue_position', '?')})")
                elif state == "IN_PROGRESS":
                    update_job(job_id, step="render")
                    append_log(job_id, "Video oluşturuluyor")
            if state == "COMPLETED":
                if status.get("error"):
                    raise RuntimeError(str(status["error"]))
                break
            time.sleep(POLL_INTERVAL)

        result = ensure_ok(requests.get(response_url, headers=auth, timeout=60)).json()
        video_url = (result.get("video") or {}).get("url")
        if not video_url:
            raise RuntimeError("API video adresi döndürmedi.")

        update_job(job_id, step="download", remote_url=video_url)
        append_log(job_id, "Video indiriliyor")
        OUTPUT_DIR.mkdir(exist_ok=True)
        name = f"{job_id}.mp4"
        partial = OUTPUT_DIR / f"{name}.part"
        with requests.get(video_url, stream=True, timeout=180) as res:
            ensure_ok(res)
            with open(partial, "wb") as handle:
                for chunk in res.iter_content(256 * 1024):
                    handle.write(chunk)
        partial.replace(OUTPUT_DIR / name)

        append_log(job_id, f"Hazır: outputs/{name}")
        update_job(job_id, status="completed", step="done",
                   video=f"/videos/{name}", finished_at=time.time())
    except Exception as exc:  # iş parçacığında hata yutulmasın
        append_log(job_id, f"HATA: {exc}")
        update_job(job_id, status="failed", error=str(exc), finished_at=time.time())


def read_image(field):
    """Yüklenen görseli doğrular ve data URI döndürür (yoksa None)."""
    upload = request.files.get(field)
    if not upload or not upload.filename:
        return None
    data = upload.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Her görsel en fazla 10 MB olabilir.")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        mime = "image/webp"
    else:
        raise ValueError("Yalnızca PNG, JPG veya WEBP yükleyebilirsin.")
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


# --------------------------------------------------------------------------- #
# Arayüz
# --------------------------------------------------------------------------- #
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="tr" data-theme="dark">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Sahne — Wan 3.0 Stüdyo</title>
<script>
  (function () {
    var t;
    try { t = localStorage.getItem("sahne-theme"); } catch (e) {}
    if (t !== "light" && t !== "dark") t = matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
    document.documentElement.dataset.theme = t;
  })();
</script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Instrument+Serif:ital@0;1&family=Manrope:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
:root {
  --bg: #0a0a0b; --surface: #121214; --raised: #1a1a1d; --line: #27272b; --line-2: #3a3a40;
  --text: #f2f0eb; --muted: #98958e; --accent: #e8a15a; --accent-ink: #1a0f04;
  --ok: #6fcf97; --bad: #ff7b72; --glow: rgba(232,161,90,.13);
  --serif: "Instrument Serif", Georgia, serif;
  --sans: "Manrope", system-ui, sans-serif;
  color-scheme: dark;
}
:root[data-theme="light"] {
  --bg: #f4f2ed; --surface: #fdfcf9; --raised: #efece5; --line: #e2ded5; --line-2: #cbc6ba;
  --text: #191815; --muted: #67635a; --accent: #9c5512; --accent-ink: #fff8ef;
  --ok: #1d7a4a; --bad: #b3261e; --glow: rgba(156,85,18,.09);
  color-scheme: light;
}
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
  font: 500 14px/1.5 var(--sans); background: var(--bg); color: var(--text);
  min-height: 100vh; -webkit-font-smoothing: antialiased; transition: background .3s, color .3s;
  background-image: radial-gradient(ellipse 70% 45% at 65% -10%, var(--glow), transparent 70%);
}
button, input, textarea { font: inherit; color: inherit; }
button { cursor: pointer; background: none; border: 0; }
[hidden] { display: none !important; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
.sr { position: absolute; width: 1px; height: 1px; opacity: 0; overflow: hidden; }

header {
  display: flex; align-items: center; justify-content: space-between; gap: 12px;
  max-width: 1500px; margin: 0 auto; padding: 18px clamp(14px, 3vw, 36px);
}
.brand { font: 400 30px/1 var(--serif); letter-spacing: -.01em; white-space: nowrap; }
.brand i { color: var(--accent); }
.brand small { font: 600 10px var(--sans); letter-spacing: .24em; color: var(--muted); margin-left: 10px; text-transform: uppercase; }
nav { display: flex; gap: 4px; }
.tab { padding: 7px 14px; border-radius: 99px; color: var(--muted); font-weight: 600; }
.tab[aria-pressed="true"] { background: var(--raised); color: var(--text); }
.count { font-size: 11px; margin-left: 5px; opacity: .7; font-variant-numeric: tabular-nums; }
.icon-btn { width: 38px; height: 38px; border-radius: 50%; border: 1px solid var(--line); display: grid; place-items: center; flex: none; }
.icon-btn:hover { border-color: var(--line-2); background: var(--raised); }
.icon-btn svg { width: 17px; height: 17px; }
[data-theme="dark"] .moon, [data-theme="light"] .sun { display: none; }

main { max-width: 1500px; margin: 0 auto; padding: 0 clamp(14px, 3vw, 36px) 40px; }
.studio { display: grid; grid-template-columns: minmax(0, 1fr) 380px; gap: 24px; align-items: start; }
.left { display: flex; flex-direction: column; gap: 16px; min-width: 0; }

/* Sahne: her iki temada da karanlık salon */
.screen {
  position: relative; aspect-ratio: 16 / 9; max-height: 68vh; width: 100%;
  background: #050506; color: #f2f0eb; border-radius: 18px; overflow: hidden;
  display: grid; place-items: center; box-shadow: 0 30px 70px -35px rgba(0,0,0,.65);
}
.screen::before {
  content: ""; position: absolute; inset: 0; pointer-events: none;
  background: radial-gradient(ellipse 55% 60% at 50% 108%, rgba(232,161,90,.2), transparent 70%);
}
.screen video { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; background: #000; }
.stage-msg { position: relative; text-align: center; padding: 16px 24px; max-width: 520px; }
.stage-msg h1 { font: 400 clamp(24px, 3.6vw, 46px)/1.08 var(--serif); }
.stage-msg p { color: #a5a29b; margin-top: 8px; font-size: 13px; overflow-wrap: anywhere; }
.stage-msg.error h1 { color: #ff7b72; }
.beam { height: 2px; width: 180px; margin: 18px auto 0; background: #232326; overflow: hidden; border-radius: 2px; }
.beam::after { content: ""; display: block; height: 100%; width: 40%; background: #e8a15a; animation: sweep 1.5s ease-in-out infinite; }
@keyframes sweep { from { transform: translateX(-100%); } to { transform: translateX(250%); } }

.meta { display: flex; justify-content: space-between; align-items: center; gap: 12px; flex-wrap: wrap; }
.steps { display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; list-style: none; }
.steps li { border-top: 2px solid var(--line); padding-top: 8px; font-size: 11.5px; color: var(--muted); }
.steps li.done { border-color: var(--text); color: var(--text); }
.steps li.active { border-color: var(--accent); color: var(--accent); }
.steps li.error { border-color: var(--bad); color: var(--bad); }
.timer { font-variant-numeric: tabular-nums; color: var(--muted); font-size: 12px; }

.link-btn { display: inline-flex; align-items: center; padding: 7px 13px; border-radius: 99px; border: 1px solid var(--line-2); font-size: 12px; font-weight: 600; text-decoration: none; color: var(--text); }
.link-btn:hover { border-color: var(--accent); color: var(--accent); }

.dock { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
.card { background: var(--surface); border: 1px solid var(--line); border-radius: 16px; min-width: 0; }
.dock .card { padding: 14px; height: 240px; display: flex; flex-direction: column; }
h2 { font: 400 20px var(--serif); margin-bottom: 8px; }
.scroll { overflow-y: auto; flex: 1; min-height: 0; }
.job-row { display: flex; align-items: center; gap: 4px; }
.del { flex: none; padding: 5px 9px; border-radius: 8px; color: var(--muted); font-size: 12px; font-weight: 600; }
.del:hover, .del.armed { color: var(--bad); background: var(--raised); }
.job { display: flex; align-items: center; gap: 10px; flex: 1; min-width: 0; text-align: left; padding: 9px 10px; border-radius: 10px; }
.job:hover { background: var(--raised); }
.job[aria-current="true"] { background: var(--raised); box-shadow: inset 2px 0 var(--accent); }
.dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent); flex: none; animation: blink 1.4s infinite; }
.dot.completed { background: var(--ok); animation: none; }
.dot.failed { background: var(--bad); animation: none; }
@keyframes blink { 50% { opacity: .25; } }
.job-text { min-width: 0; flex: 1; }
.job-text b, .job-text span { display: block; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.job-text b { font-weight: 600; font-size: 13px; }
.job-text span { color: var(--muted); font-size: 11px; }
.log { font: 11.5px/1.7 ui-monospace, SFMono-Regular, Menlo, monospace; color: var(--muted); overflow-wrap: anywhere; }
.log .err { color: var(--bad); }
.empty { color: var(--muted); font-size: 13px; }

/* Kontrol paneli */
form.card { padding: 18px; display: flex; flex-direction: column; gap: 20px; }
.label { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; font-size: 12px; font-weight: 700; }
.label em { font-style: normal; font-weight: 500; color: var(--muted); }
.mini { color: var(--muted); font-size: 12px; font-weight: 600; text-decoration: underline; text-underline-offset: 3px; }
.mini:hover { color: var(--accent); }
textarea {
  width: 100%; min-height: 108px; resize: vertical; padding: 12px 13px; border-radius: 12px;
  border: 1px solid var(--line); background: var(--bg);
}
textarea:focus { border-color: var(--accent); outline: none; box-shadow: 0 0 0 3px var(--glow); }
.frames { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
.frame { position: relative; aspect-ratio: 4 / 3; }
.drop {
  position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center;
  text-align: center; border: 1px dashed var(--line-2); border-radius: 12px; cursor: pointer; overflow: hidden;
}
.drop:hover, .drop.over, .drop:focus-within { border-color: var(--accent); background: var(--glow); }
.drop:focus-within { outline: 2px solid var(--accent); outline-offset: 2px; }
.drop b { font: 400 18px var(--serif); }
.drop span { color: var(--muted); font-size: 11px; }
.drop img { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }
.remove { position: absolute; top: 6px; right: 6px; width: 28px; height: 28px; border-radius: 50%; background: rgba(0,0,0,.72); color: #fff; z-index: 2; }
.seg { display: flex; flex-wrap: wrap; gap: 6px; }
.seg label { flex: 1 1 auto; cursor: pointer; }
.seg span { display: block; text-align: center; padding: 8px 10px; border-radius: 10px; border: 1px solid var(--line); color: var(--muted); font-size: 12px; font-weight: 600; }
.seg label:hover span { border-color: var(--line-2); color: var(--text); }
.seg input:checked + span { background: var(--text); border-color: var(--text); color: var(--bg); }
.seg input:focus-visible + span { outline: 2px solid var(--accent); outline-offset: 2px; }
input[type="range"] { width: 100%; accent-color: var(--accent); cursor: pointer; height: 24px; }
.go {
  display: flex; justify-content: space-between; align-items: center; gap: 10px; width: 100%;
  padding: 14px 18px; border-radius: 12px; background: var(--accent); color: var(--accent-ink); font-weight: 700; font-size: 15px;
}
.go:hover:not(:disabled) { filter: brightness(1.08); }
.go:disabled { opacity: .5; cursor: not-allowed; }
.go small { font-size: 12px; font-weight: 600; font-variant-numeric: tabular-nums; }
.notice { border: 1px solid var(--bad); color: var(--bad); border-radius: 12px; padding: 11px 13px; font-size: 12.5px; }

/* Galeri */
.gallery { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 320px), 1fr)); gap: 18px; }
.gallery .card { overflow: hidden; }
.gallery video { display: block; width: 100%; aspect-ratio: 16 / 9; background: #000; object-fit: contain; }
.g-body { padding: 14px; }
.g-body p { font: 400 18px/1.3 var(--serif); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; }
.g-body .info { color: var(--muted); font-size: 11.5px; margin: 6px 0 12px; }
.g-actions { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 8px; }

.toast {
  position: fixed; left: 50%; bottom: max(20px, env(safe-area-inset-bottom)); transform: translateX(-50%);
  width: max-content; max-width: calc(100vw - 28px); padding: 11px 18px; border-radius: 12px; z-index: 20;
  background: var(--text); color: var(--bg); font-weight: 600; font-size: 13px; box-shadow: 0 10px 30px rgba(0,0,0,.3);
}

@media (max-width: 1040px) {
  .studio { grid-template-columns: minmax(0, 1fr); }
  .left { display: contents; }
  .screen { order: 1; max-height: none; }
  .meta { order: 2; }
  .steps { order: 3; }
  form.card { order: 4; }
  .dock { order: 5; }
  .studio { gap: 16px; }
}
@media (max-width: 640px) {
  header { flex-wrap: wrap; }
  .brand small { display: none; }
  nav { order: 3; width: 100%; }
  .tab { flex: 1; }
  .screen { aspect-ratio: 4 / 3; border-radius: 14px; }
  .dock { grid-template-columns: minmax(0, 1fr); }
  .steps li { font-size: 10px; }
  textarea { font-size: 16px; }
  .go { padding: 16px 18px; }
}
@media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation: none !important; transition: none !important; } }
</style>
</head>
<body>
<header>
  <div class="brand">Sah<i>ne</i><small>Wan 3.0 Stüdyo</small></div>
  <nav aria-label="Görünüm">
    <button type="button" class="tab" data-view="studio" aria-pressed="true">Stüdyo</button>
    <button type="button" class="tab" data-view="gallery" aria-pressed="false">Galeri<span class="count" id="galleryCount">0</span></button>
  </nav>
  <button type="button" class="icon-btn" id="themeBtn" aria-label="Açık / koyu tema">
    <svg class="sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.4 1.4M17.6 17.6 19 19M19 5l-1.4 1.4M6.4 17.6 5 19"/></svg>
    <svg class="moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"><path d="M20 14.5A8.5 8.5 0 0 1 9.5 4 8.5 8.5 0 1 0 20 14.5Z"/></svg>
  </button>
</header>

<main>
  <div class="studio" id="studioView">
    <div class="left">
      <div class="screen">
        <div class="stage-msg" id="stageMsg" aria-live="polite">
          <h1 id="stageTitle">Sahne senin.</h1>
          <p id="stageSub">Bir an tarif et ya da ilk kareyi yükle; gerisini kamera halletsin.</p>
          <div class="beam" id="beam" hidden></div>
        </div>
        <video id="player" controls muted loop playsinline hidden></video>
      </div>
      <div class="meta">
        <span class="timer" id="timer">Henüz üretim yok</span>
        <a class="link-btn" id="download" download hidden>MP4 indir</a>
      </div>
      <ol class="steps" id="steps">
        <li data-step="submit">İstek</li>
        <li data-step="queue">Kuyruk</li>
        <li data-step="render">Render</li>
        <li data-step="download">İndirme</li>
        <li data-step="done">Hazır</li>
      </ol>
      <div class="dock">
        <section class="card">
          <h2>Görevler</h2>
          <div class="scroll" id="jobList"><p class="empty">İlk üretimin burada görünecek.</p></div>
        </section>
        <section class="card">
          <h2>Canlı günlük</h2>
          <div class="scroll log" id="log" role="log">Bekleniyor…</div>
        </section>
      </div>
    </div>

    <form class="card" id="form">
      <p class="notice" id="keyNotice" hidden>API anahtarı bulunamadı. <b>FAL_KEY</b> ortam değişkenini ayarlayıp uygulamayı yeniden başlat.</p>
      <div>
        <div class="label">
          <label for="prompt">Sahne promptu</label>
          <button type="button" class="mini" id="copyPrompt">Kopyala</button>
        </div>
        <textarea id="prompt" name="prompt" maxlength="5000" placeholder="Yağmurlu bir gecede neon ışıklı sokak, kamera yavaşça ileri kayıyor…"></textarea>
      </div>
      <div>
        <div class="label">Referans kareler <em id="mode">Metinden video</em></div>
        <div class="frames">
          <div class="frame">
            <label class="drop" data-slot="start_image">
              <input class="sr" type="file" accept="image/png,image/jpeg,image/webp" aria-label="İlk kare yükle">
              <b>İlk kare</b><span>Sürükle ya da seç</span>
            </label>
            <button type="button" class="remove" aria-label="İlk kareyi kaldır" hidden>✕</button>
          </div>
          <div class="frame">
            <label class="drop" data-slot="end_image">
              <input class="sr" type="file" accept="image/png,image/jpeg,image/webp" aria-label="Son kare yükle">
              <b>Son kare</b><span>İlk kare gerekir</span>
            </label>
            <button type="button" class="remove" aria-label="Son kareyi kaldır" hidden>✕</button>
          </div>
        </div>
      </div>
      <div>
        <div class="label" id="resLabel">Çözünürlük</div>
        <div class="seg" role="radiogroup" aria-labelledby="resLabel">
          <label><input class="sr" type="radio" name="resolution" value="480p" checked><span>480p</span></label>
          <label><input class="sr" type="radio" name="resolution" value="720p"><span>720p</span></label>
          <label><input class="sr" type="radio" name="resolution" value="1080p"><span>1080p</span></label>
        </div>
      </div>
      <div>
        <div class="label"><label for="duration">Süre</label><em id="durationOut">6 sn</em></div>
        <input type="range" id="duration" name="duration" min="2" max="15" value="6">
      </div>
      <div>
        <div class="label" id="ratioLabel">En / boy oranı</div>
        <div class="seg" role="radiogroup" aria-labelledby="ratioLabel">
          <label><input class="sr" type="radio" name="ratio" value="adaptive" checked><span>Oto</span></label>
          <label><input class="sr" type="radio" name="ratio" value="16:9"><span>16:9</span></label>
          <label><input class="sr" type="radio" name="ratio" value="9:16"><span>9:16</span></label>
          <label><input class="sr" type="radio" name="ratio" value="1:1"><span>1:1</span></label>
          <label><input class="sr" type="radio" name="ratio" value="4:3"><span>4:3</span></label>
          <label><input class="sr" type="radio" name="ratio" value="3:4"><span>3:4</span></label>
        </div>
      </div>
      <button type="submit" class="go" id="go"><span>Sahneyi oluştur</span><small id="cost">≈ $0.30</small></button>
    </form>
  </div>

  <div id="galleryView" hidden>
    <p class="empty" id="galleryEmpty">Tamamlanan videolar burada listelenecek.</p>
    <div class="gallery" id="gallery"></div>
  </div>
</main>
<div class="toast" id="toast" role="alert" hidden></div>

<script>
"use strict";
const $ = (id) => document.getElementById(id);
const form = $("form");
const files = { start_image: null, end_image: null };
const state = { jobs: [], selected: null, rates: { "480p": 0.05, "720p": 0.10, "1080p": 0.20 }, ready: true, sending: false, timer: null, ticket: 0 };
const STEPS = ["submit", "queue", "render", "download", "done"];
const TITLES = { submit: "İstek gönderiliyor", queue: "Sırada bekliyor", render: "Kare kare işleniyor", download: "Son dokunuşlar" };
let toastTimer;

function make(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function toast(message) {
  $("toast").textContent = message;
  $("toast").hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 3500);
}

async function copy(text) {
  if (!text) return toast("Kopyalanacak metin yok.");
  try {
    await navigator.clipboard.writeText(text);
    toast("Prompt kopyalandı.");
  } catch (e) {
    toast("Tarayıcı kopyalamaya izin vermedi.");
  }
}

$("themeBtn").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  try { localStorage.setItem("sahne-theme", next); } catch (e) {}
});

document.querySelectorAll(".tab").forEach((tab) => tab.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach((t) => t.setAttribute("aria-pressed", String(t === tab)));
  const gallery = tab.dataset.view === "gallery";
  $("studioView").hidden = gallery;
  $("galleryView").hidden = !gallery;
  document.querySelectorAll("video").forEach((v) => v.pause());
}));

function refreshForm() {
  const seconds = Number($("duration").value);
  const resolution = form.elements.resolution.value;
  $("durationOut").textContent = seconds + " sn";
  $("cost").textContent = "≈ $" + (seconds * state.rates[resolution]).toFixed(2);
  $("mode").textContent = files.end_image ? "İlk + son kare" : files.start_image ? "İlk kareden video" : "Metinden video";
  $("go").disabled = !state.ready || state.sending;
}
form.addEventListener("input", refreshForm);

const slots = {};
document.querySelectorAll(".drop").forEach((drop) => {
  const key = drop.dataset.slot;
  const input = drop.querySelector("input");
  const remove = drop.parentElement.querySelector(".remove");

  function set(file) {
    if (file && !["image/png", "image/jpeg", "image/webp"].includes(file.type)) return toast("Yalnızca PNG, JPG veya WEBP yükleyebilirsin.");
    if (file && file.size > 10 * 1024 * 1024) return toast("Görsel en fazla 10 MB olabilir.");
    const old = drop.querySelector("img");
    if (old) { URL.revokeObjectURL(old.src); old.remove(); }
    files[key] = file;
    if (file) {
      const img = make("img");
      img.alt = file.name;
      img.src = URL.createObjectURL(file);
      drop.appendChild(img);
    }
    input.value = "";
    remove.hidden = !file;
    refreshForm();
  }
  slots[key] = set;

  input.addEventListener("change", () => { if (input.files[0]) set(input.files[0]); });
  remove.addEventListener("click", () => set(null));
  drop.addEventListener("dragover", (e) => { e.preventDefault(); drop.classList.add("over"); });
  drop.addEventListener("dragleave", () => drop.classList.remove("over"));
  drop.addEventListener("drop", (e) => {
    e.preventDefault();
    drop.classList.remove("over");
    if (e.dataTransfer.files[0]) set(e.dataTransfer.files[0]);
  });
});
["dragover", "drop"].forEach((type) => window.addEventListener(type, (e) => e.preventDefault()));

$("copyPrompt").addEventListener("click", () => copy($("prompt").value.trim()));
$("prompt").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); form.requestSubmit(); }
});

// İlk tık onay ister, ikinci tık siler.
function deleteButton(id, label) {
  const button = make("button", "del", label);
  button.type = "button";
  button.setAttribute("aria-label", "Görevi ve videosunu sil");
  let armed;
  const reset = () => { clearTimeout(armed); armed = null; button.textContent = label; button.classList.remove("armed"); };
  button.addEventListener("click", async () => {
    if (!armed) {
      button.textContent = "Emin misin?";
      button.classList.add("armed");
      armed = setTimeout(reset, 3000);
      return;
    }
    reset();
    button.disabled = true;
    try {
      const res = await fetch(`/api/jobs/${id}`, { method: "DELETE", headers: { "X-Requested-With": "sahne" } });
      const body = await res.json().catch(() => ({}));
      if (!res.ok && res.status !== 404) throw new Error(body.error || "Silinemedi.");
      toast("Silindi.");
      await sync();
    } catch (err) {
      toast(err.message);
      button.disabled = false;
    }
  });
  return button;
}

function pruneDeleted(container) {
  container.querySelectorAll("[data-id]").forEach((node) => {
    if (state.jobs.some((j) => j.id === node.dataset.id)) return;
    const video = node.querySelector("video");
    if (video) { video.pause(); video.removeAttribute("src"); video.load(); }
    node.remove();
  });
}

function resetStage() {
  const player = $("player");
  player.pause();
  player.removeAttribute("src");
  player.load();
  player.hidden = true;
  $("download").hidden = true;
  $("beam").hidden = true;
  $("stageMsg").hidden = false;
  $("stageMsg").classList.remove("error");
  $("stageTitle").textContent = "Sahne senin.";
  $("stageSub").textContent = "Bir an tarif et ya da ilk kareyi yükle; gerisini kamera halletsin.";
  $("timer").textContent = "Henüz üretim yok";
  $("steps").querySelectorAll("li").forEach((li) => { li.className = ""; });
  $("log").textContent = "Bekleniyor…";
  delete $("log").dataset.signature;
}

function renderStage() {
  const job = state.jobs.find((j) => j.id === state.selected);
  if (!job) return resetStage();
  const player = $("player");
  const done = job.status === "completed";
  const failed = job.status === "failed";

  $("stageMsg").hidden = done;
  $("stageMsg").classList.toggle("error", failed);
  $("beam").hidden = failed || done;
  player.hidden = !done;
  $("download").hidden = !done;

  if (done) {
    if (player.getAttribute("src") !== job.video) {
      player.src = job.video;
      player.muted = true;
      player.play().catch(() => {});
    }
    $("download").href = job.video;
  } else {
    if (player.hasAttribute("src")) { player.pause(); player.removeAttribute("src"); player.load(); }
    $("stageTitle").textContent = failed ? "Sahne çekilemedi" : (TITLES[job.step] || "Hazırlanıyor");
    $("stageSub").textContent = failed ? job.error : job.prompt || "Görselden video oluşturuluyor";
  }

  $("timer").textContent = `${job.resolution} · ${job.duration} sn · geçen süre ${job.elapsed} sn`;

  const current = STEPS.indexOf(job.step);
  $("steps").querySelectorAll("li").forEach((li) => {
    const i = STEPS.indexOf(li.dataset.step);
    li.className = done || i < current ? "done" : i === current ? (failed ? "error" : "active") : "";
  });

  const log = $("log");
  const signature = job.id + ":" + job.logs.length;
  if (log.dataset.signature !== signature) {
    log.dataset.signature = signature;
    log.replaceChildren(...job.logs.map((line) => make("div", line.includes("HATA:") ? "err" : "", line)));
    log.scrollTop = log.scrollHeight;
  }
}

function renderJobs() {
  const list = $("jobList");
  pruneDeleted(list);
  const empty = list.querySelector(".empty");
  if (!state.jobs.length) {
    if (!empty) list.append(make("p", "empty", "İlk üretimin burada görünecek."));
    return;
  }
  if (empty) empty.remove();
  // Satırlar yeniden yaratılmaz; odak ve kaydırma konumu korunur.
  state.jobs.slice().reverse().forEach((job) => {
    let row = list.querySelector(`[data-id="${job.id}"]`);
    if (!row) {
      row = make("div", "job-row");
      row.dataset.id = job.id;
      const pick = make("button", "job");
      pick.type = "button";
      const text = make("span", "job-text");
      text.append(make("b", "", job.prompt || "Görselden video"), make("span"));
      pick.append(make("i", "dot"), text);
      pick.addEventListener("click", () => { state.selected = job.id; renderStage(); renderJobs(); });
      row.append(pick, deleteButton(job.id, "Sil"));
      list.prepend(row);
    }
    const finished = job.status === "completed" || job.status === "failed";
    const label = job.status === "completed" ? "Hazır" : job.status === "failed" ? "Başarısız" : "Sürüyor";
    row.querySelector(".dot").className = "dot " + job.status;
    row.querySelector(".job-text span").textContent = `${label} · ${job.mode} · ${job.resolution} · ${job.elapsed} sn`;
    row.querySelector(".job").setAttribute("aria-current", String(job.id === state.selected));
    row.querySelector(".del").hidden = !finished;
  });
}

function renderGallery() {
  const done = state.jobs.filter((j) => j.status === "completed");
  $("galleryCount").textContent = done.length;
  $("galleryEmpty").hidden = done.length > 0;
  pruneDeleted($("gallery"));
  // Yalnızca yeni videolar eklenir; oynayan video sıfırlanmaz.
  done.slice().reverse().forEach((job) => {
    if ($("gallery").querySelector(`[data-id="${job.id}"]`)) return;
    const card = make("article", "card");
    card.dataset.id = job.id;
    const video = make("video");
    video.src = job.video;
    video.controls = true;
    video.playsInline = true;
    video.preload = "metadata";
    const body = make("div", "g-body");
    const actions = make("div", "g-actions");
    const copyBtn = make("button", "mini", "Promptu kopyala");
    copyBtn.type = "button";
    copyBtn.addEventListener("click", () => copy(job.prompt));
    const link = make("a", "link-btn", "MP4 indir");
    link.href = job.video;
    link.download = "";
    actions.append(copyBtn, deleteButton(job.id, "Sil"), link);
    body.append(
      make("p", "", job.prompt || "Görselden video"),
      make("div", "info", `${job.mode} · ${job.resolution} · ${job.duration} sn · ${job.ratio}`),
      actions
    );
    card.append(video, body);
    $("gallery").prepend(card);
  });
}

async function sync() {
  clearTimeout(state.timer);
  let again = false;
  const ticket = ++state.ticket;
  try {
    const res = await fetch("/api/jobs", { cache: "no-store" });
    if (!res.ok) throw new Error(res.status);
    const jobs = (await res.json()).jobs;
    if (ticket !== state.ticket) return;
    state.jobs = jobs;
    if (!state.jobs.some((j) => j.id === state.selected)) state.selected = state.jobs[0] ? state.jobs[0].id : null;
    renderStage();
    renderJobs();
    renderGallery();
    again = state.jobs.some((j) => j.status === "running" || j.status === "queued");
  } catch (e) {
    again = true;
  }
  clearTimeout(state.timer);
  if (again) state.timer = setTimeout(sync, 1500);
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.ready || state.sending) return;
  if (!files.start_image && !$("prompt").value.trim()) { $("prompt").focus(); return toast("Önce bir prompt yaz ya da ilk kare yükle."); }
  if (files.end_image && !files.start_image) return toast("Son kare için ilk kare de gerekli.");

  const data = new FormData(form);
  data.set("prompt", $("prompt").value.trim());
  Object.entries(files).forEach(([key, file]) => { if (file) data.set(key, file); });

  state.sending = true;
  refreshForm();
  try {
    const res = await fetch("/api/generate", { method: "POST", headers: { "X-Requested-With": "sahne" }, body: data });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.error || "İstek başlatılamadı.");
    state.selected = body.job_id;
    await sync();
    window.scrollTo({ top: 0, behavior: "smooth" });
  } catch (err) {
    toast(err.message);
  } finally {
    state.sending = false;
    refreshForm();
  }
});

(async function init() {
  try {
    const config = await (await fetch("/api/config")).json();
    state.rates = config.rates;
    state.ready = config.ready;
    $("keyNotice").hidden = config.ready;
  } catch (e) {
    toast("Sunucuya ulaşılamadı.");
  }
  refreshForm();
  sync();
})();
</script>
</body>
</html>
"""


# --------------------------------------------------------------------------- #
# Rotalar
# --------------------------------------------------------------------------- #
@app.route("/")
def index():
    return Response(HTML_PAGE, mimetype="text/html")


@app.route("/api/config")
def api_config():
    return jsonify({"ready": bool(FAL_KEY), "rates": RATES})


@app.route("/api/generate", methods=["POST"])
def api_generate():
    # Başka sitelerin senin adına (ücretli) istek göndermesini engeller.
    if request.headers.get("X-Requested-With") != "sahne":
        return jsonify({"error": "Geçersiz istek."}), 403
    if not FAL_KEY:
        return jsonify({"error": "FAL_KEY ortam değişkeni ayarlı değil."}), 400

    prompt = request.form.get("prompt", "").strip()[:5000]
    resolution = request.form.get("resolution", "480p")
    ratio = request.form.get("ratio", "adaptive")
    try:
        duration = int(request.form.get("duration", "6"))
        start = read_image("start_image")
        end = read_image("end_image")
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if resolution not in RATES or ratio not in RATIOS:
        return jsonify({"error": "Geçersiz çözünürlük ya da oran."}), 400
    if not MIN_DURATION <= duration <= MAX_DURATION:
        return jsonify({"error": f"Süre {MIN_DURATION}-{MAX_DURATION} saniye olmalı."}), 400
    if end and not start:
        return jsonify({"error": "Son kare için ilk kare de gerekli."}), 400
    if not prompt and not start:
        return jsonify({"error": "Prompt yaz ya da ilk kare yükle."}), 400

    payload = {"resolution": resolution, "aspect_ratio": ratio, "duration": duration, "audio": True}
    if prompt:
        payload["prompt"] = prompt
    if start:
        payload["start_image_url"] = start
    if end:
        payload["end_image_url"] = end

    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "step": "submit",
            "mode": "İlk + son kare" if end else "İlk kare" if start else "Metin",
            "prompt": prompt,
            "resolution": resolution,
            "duration": duration,
            "ratio": ratio,
            "created_at": time.time(),
            "finished_at": None,
            "request_id": None,
            "remote_url": None,
            "video": None,
            "logs": [],
            "error": None,
        }
    threading.Thread(
        target=run_job, args=(job_id, MODEL_I2V if start else MODEL_T2V, payload), daemon=True
    ).start()
    return jsonify({"job_id": job_id})


@app.route("/api/jobs")
def api_jobs():
    with JOBS_LOCK:
        jobs = [serialize_job(job) for job in JOBS.values()]
    jobs.sort(key=lambda j: j["created_at"], reverse=True)
    return jsonify({"jobs": jobs})


@app.route("/api/jobs/<job_id>")
def api_job(job_id):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Görev bulunamadı."}), 404
        return jsonify(serialize_job(job))


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
def api_job_delete(job_id):
    if request.headers.get("X-Requested-With") != "sahne":
        return jsonify({"error": "Geçersiz istek."}), 403
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            return jsonify({"error": "Görev bulunamadı."}), 404
        # Süren üretim silinirse fal.ai tarafında yine ücretlendirilir ve sonucu kaybolur.
        if job["status"] in ("queued", "running"):
            return jsonify({"error": "Süren görev bitmeden silinemez."}), 409
        try:
            for name in (f"{job_id}.mp4", f"{job_id}.mp4.part"):
                (OUTPUT_DIR / name).unlink(missing_ok=True)
        except OSError:
            return jsonify({"error": "Dosya silinemedi; başka bir programda açık olabilir."}), 500
        del JOBS[job_id]
    return jsonify({"deleted": job_id})


@app.route("/videos/<path:filename>")
def serve_video(filename):
    return send_from_directory(OUTPUT_DIR, filename)


@app.errorhandler(413)
def too_large(_error):
    return jsonify({"error": "Yükleme çok büyük (en fazla 25 MB)."}), 413


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
