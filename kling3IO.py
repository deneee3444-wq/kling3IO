import json
import mimetypes
import os
import random
import re
import secrets
import struct
import time
import zlib
from pathlib import Path
import requests

MAIL_WHITE_LIST_DOMAINS = [
    #"howtageek.com",
    #"happypetcorner.com",
    #"skinnytastea.com",
    #"ambitiouskitchena.com",
    #"bitesofwellnessa.com",
    #"cottercruncha.com",
    #"eatingbirdfooda.com",
    #"foodfaithfitnessa.com",
    "foodpoliticsa.com",
    "healthyrecipesblogsa.com",
    "lizshealthytabla.com",
    "nutritionstrippeda.com",
    "thehealthymavena.com",
    "thekitchna.com",
    "verywellfita.com",
]

MAIL_BASE_URL = "https://mail.howtageek.com"
KLING_API_BASE = "https://api.kling3.io"
KLING_WEB_BASE = "https://kling3.io"
WAN30_CREATE_ACTION_ID = "29c0ed292ca79702178f8bcd2d56286254a26799"

PROXY_MODE = True
PROXY_URL = "socks5h://fmxfdozd-rotate:lh982xnf6gxv@p.webshare.io:80"


def random_chrome_profile():
    major = random.choice(["131", "132", "133", "134", "135", "136", "159"])
    ua = (
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )
    sec_ch_ua = f'"Google Chrome";v="{major}", "Not/A)Brand";v="8", "Chromium";v="{major}"'
    return ua, sec_ch_ua


def build_kling_headers(ua, sec_ch_ua, content_type="application/json", extra=None):
    headers = {
        "accept": "*/*",
        "accept-language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
        "origin": KLING_WEB_BASE,
        "priority": "u=1, i",
        "referer": f"{KLING_WEB_BASE}/",
        "sec-ch-ua": sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-site",
        "user-agent": ua,
    }
    if content_type:
        headers["content-type"] = content_type
    if extra:
        headers.update(extra)
    return headers


def init_kling_cookies(session):
    now = int(time.time())
    ga_client = f"GA1.1.{random.randint(1000000000, 2147483647)}.{now - random.randint(100, 900)}"
    reg_device = secrets.token_urlsafe(32)
    ga_session = f"GS2.1.s{now - 100}$o1$g1$t{now}$j{random.randint(10, 60)}$l0$h0"
    for domain in ("api.kling3.io", "kling3.io", ".kling3.io"):
        session.cookies.set("_ga", ga_client, domain=domain)
        session.cookies.set("kling_registration_device", reg_device, domain=domain)
        session.cookies.set("_ga_HHL59CKLQG", ga_session, domain=domain)


def get_new_email(mail_session, ua, domain=MAIL_WHITE_LIST_DOMAINS[0]):
    target_domain = domain or random.choice(MAIL_WHITE_LIST_DOMAINS)
    headers = {
        "accept": "application/json",
        "user-agent": ua,
        "referer": f"{MAIL_BASE_URL}/",
    }
    while True:
        res = mail_session.get(
            f"{MAIL_BASE_URL}/session/reset",
            params={"domain": target_domain},
            headers=headers,
            timeout=20,
        )
        res.raise_for_status()
        data = res.json()
        address = data.get("address", "")
        prefix = address.split("@")[0]
        if prefix and not prefix[0].isdigit():
            return address
        time.sleep(0.5)


def extract_otp_code(subject, html_content, text_content):
    clean_html = re.sub(r"<[^>]+>", " ", html_content or "")
    combined = f"{subject or ''}\n{text_content or ''}\n{clean_html}"
    # Look for a 6-digit verification code
    match = re.search(r"\b(\d{6})\b", combined)
    return match.group(1) if match else None


def wait_for_otp_code(mail_session, ua, timeout_sec=120, check_interval=3):
    headers = {
        "accept": "application/json",
        "user-agent": ua,
        "referer": f"{MAIL_BASE_URL}/",
    }
    last_seq = 0
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            res = mail_session.get(
                f"{MAIL_BASE_URL}/messages/messagesAfter/{last_seq}",
                headers=headers,
                timeout=20,
            )
            data = res.json()
            messages = data.get("messages", [])
            for msg_summary in messages:
                msg_id = msg_summary.get("id")
                detail_res = mail_session.get(
                    f"{MAIL_BASE_URL}/messages/{msg_id}",
                    headers=headers,
                    timeout=20,
                )
                msg_data = detail_res.json().get("message", {})
                code = extract_otp_code(
                    msg_data.get("subject", ""),
                    msg_data.get("html", ""),
                    msg_data.get("text", ""),
                )
                if code:
                    return code
            if messages:
                last_seq = data.get("nextIndex", last_seq)
        except Exception:
            pass
        time.sleep(check_interval)
    raise TimeoutError("OTP kodu belirtilen surede gelmedi.")


def make_default_rgb_png(width=512, height=512):
    """Creates a valid 24-bit RGB PNG (no alpha channel) in memory."""
    raw_rows = bytearray()
    r_base = random.randint(40, 200)
    g_base = random.randint(40, 200)
    b_base = random.randint(40, 200)
    for y in range(height):
        raw_rows.append(0)  # filter type 0
        row = bytes([
            (r_base + (y // 4)) % 256,
            (g_base + (y // 8)) % 256,
            b_base,
        ]) * width
        raw_rows.extend(row)

    def png_chunk(chunk_type, data):
        chunk = chunk_type + data
        return struct.pack(">I", len(data)) + chunk + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", idat)
        + png_chunk(b"IEND", b"")
    )


def load_image_payload(image_path=None):
    if image_path:
        p = Path(image_path)
        data = p.read_bytes()
        mime, _ = mimetypes.guess_type(p.name)
        return p.name, mime or "image/png", data

    # Look for an existing image in the script directory if none specified
    script_dir = Path(__file__).resolve().parent
    for ext in ("*.png", "*.jpg", "*.jpeg", "*.webp"):
        found = sorted(script_dir.glob(ext))
        if found:
            p = found[0]
            mime, _ = mimetypes.guess_type(p.name)
            return p.name, mime or "image/png", p.read_bytes()

    filename = f"{int(time.time() * 1000)}-0.png"
    return filename, "image/png", make_default_rgb_png()


def upload_image(session, headers, filename, content_type, data):
    presign_res = session.post(
        f"{KLING_API_BASE}/api/images/presigned-url",
        headers=headers,
        json={
            "acceptsParts": True,
            "files": [{"name": filename, "type": content_type, "size": len(data)}],
        },
        timeout=30,
    )
    presign_res.raise_for_status()
    upload_info = presign_res.json()["uploads"][0]
    upload_url = upload_info["url"]
    public_url = upload_info["publicUrl"]
    part_size = upload_info.get("partSize")
    actual_ct = upload_info.get("contentType") or content_type

    put_headers = build_kling_headers(
        headers["user-agent"],
        headers["sec-ch-ua"],
        content_type=actual_ct,
    )

    if part_size is not None:
        part_size = int(part_size)
        parts = [data[i : i + part_size] for i in range(0, len(data), part_size)] or [b""]
        for idx, chunk in enumerate(parts, start=1):
            put_res = session.put(
                f"{upload_url}/parts/{idx}",
                headers=put_headers,
                data=chunk,
                timeout=120,
            )
            put_res.raise_for_status()

        complete_headers = build_kling_headers(
            headers["user-agent"],
            headers["sec-ch-ua"],
            content_type=None,
        )
        complete_res = session.post(
            f"{upload_url}/complete",
            headers=complete_headers,
            timeout=30,
        )
        complete_res.raise_for_status()
    else:
        put_res = session.put(
            upload_url,
            headers=put_headers,
            data=data,
            timeout=120,
        )
        put_res.raise_for_status()

    return public_url


def submit_wan30_generation(session, ua, sec_ch_ua, payload):
    action_headers = {
        "accept": "text/x-component",
        "accept-language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
        "content-type": "text/plain;charset=UTF-8",
        "next-action": WAN30_CREATE_ACTION_ID,
        "origin": KLING_WEB_BASE,
        "referer": f"{KLING_WEB_BASE}/generator?subtab=wan30",
        "sec-ch-ua": sec_ch_ua,
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "user-agent": ua,
    }
    res = session.post(
        f"{KLING_WEB_BASE}/generator?subtab=wan30",
        headers=action_headers,
        data=json.dumps([payload]),
        timeout=60,
    )
    res.raise_for_status()

    # Next.js Server Action RSC response: lines like `1:{"taskId":"...", ...}`
    for line in res.text.splitlines():
        if ":" in line:
            _, body = line.split(":", 1)
            body = body.strip()
            if body.startswith("{") and body.endswith("}"):
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict) and (
                        "taskId" in parsed or "error" in parsed or "id" in parsed
                    ):
                        return parsed
                except json.JSONDecodeError:
                    pass
    return {"raw": res.text}


def create_session():
    session = requests.Session()
    if PROXY_MODE:
        session.proxies.update({"http": PROXY_URL, "https": PROXY_URL})
    return session


def download_video(session, ua, video_url, out_path):
    dl_headers = {
        "accept": "*/*",
        "accept-language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
        "user-agent": ua,
    }
    with session.get(
        video_url,
        headers=dl_headers,
        stream=True,
        timeout=180,
    ) as res:
        res.raise_for_status()
        with open(out_path, "wb") as f:
            for chunk in res.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)
    return out_path


def poll_video_task(session, headers, task_id=None, timeout_sec=600, poll_interval=5):
    start_time = time.time()
    deadline = start_time + timeout_sec
    while time.time() < deadline:
        proc_res = session.get(
            f"{KLING_API_BASE}/api/generation-tasks/video",
            params={"limit": 30, "status": "processing"},
            headers=headers,
            timeout=30,
        )
        proc_res.raise_for_status()

        done_res = session.get(
            f"{KLING_API_BASE}/api/generation-tasks/video",
            params={
                "limit": 30,
                "offset": 0,
                "status": "completed,success,succeeded,failed,fail,canceled,cancelled",
            },
            headers=headers,
            timeout=30,
        )
        done_res.raise_for_status()
        done_tasks = done_res.json().get("tasks", [])

        for task in done_tasks:
            if task_id and task.get("taskId") != task_id and task.get("id") != task_id:
                continue
            elapsed = int(time.time() - start_time)
            print(f"Tamamlandi ({elapsed} sn)")
            return task

        elapsed = int(time.time() - start_time)
        print(f"Bekleniyor... (Toplam sure: {elapsed} sn)")
        time.sleep(poll_interval)
    raise TimeoutError("Video olusturma suresi asildi.")


def main():
    mode_input = input("Mod [1: txt2vid | 2: start frame | 3: start + end frame] (varsayilan: 2): ").strip()
    if mode_input in ("", "2"):
        mode = "start"
    elif mode_input == "1":
        mode = "txt2vid"
    elif mode_input == "3":
        mode = "start_end"
    else:
        raise ValueError(f"Gecersiz mod: {mode_input}")

    start_image_path = None
    end_image_path = None
    if mode in ("start", "start_end"):
        start_input = input("Start frame gorsel yolu (ornegin resim.jpg, bos birakirsan otomatik secilir): ").strip().strip('"').strip("'")
        start_image_path = start_input if start_input else None
        if start_image_path and not Path(start_image_path).is_file():
            raise FileNotFoundError(f"Start frame gorseli bulunamadi: {start_image_path}")

    if mode == "start_end":
        end_input = input("End frame gorsel yolu (ornegin end.jpg, bos birakirsan otomatik secilir): ").strip().strip('"').strip("'")
        end_image_path = end_input if end_input else None
        if end_image_path and not Path(end_image_path).is_file():
            raise FileNotFoundError(f"End frame gorseli bulunamadi: {end_image_path}")

    prompt_input = input("Prompt (varsayilan: hello): ").strip()
    res_input = input("Cozunurluk [480P / 720P / 1080P] (varsayilan: 480P): ").strip().upper()
    dur_input = input("Sure (sn, varsayilan: 6): ").strip()
    ratio_input = input("Oran [16:9 / 9:16 / 1:1 / 4:3 / 3:4 / adaptive] (varsayilan: adaptive): ").strip()

    prompt = prompt_input if prompt_input else "hello"
    model = "w3.0-video"
    variant = "standard"
    if res_input in ("", "480", "480P"):
        resolution = "480P"
    elif res_input in ("720", "720P"):
        resolution = "720P"
    elif res_input in ("1080", "1080P"):
        resolution = "1080P"
    else:
        raise ValueError(f"Gecersiz cozunurluk: {res_input}")

    duration = int(dur_input) if dur_input else 6
    valid_ratios = ("16:9", "9:16", "1:1", "4:3", "3:4", "adaptive")
    if not ratio_input:
        ratio = "adaptive"
    elif ratio_input in valid_ratios:
        ratio = ratio_input
    else:
        raise ValueError(f"Gecersiz oran: {ratio_input}")

    ua, sec_ch_ua = random_chrome_profile()
    device_id = secrets.token_hex(32)
    fingerprint = secrets.token_hex(32)

    mail_session = create_session()
    kling_session = create_session()
    init_kling_cookies(kling_session)
    print(f"Proxy Mode: {'ACIK (-rotate)' if PROXY_MODE else 'KAPALI'}")

    headers = build_kling_headers(ua, sec_ch_ua)
    tz_headers = build_kling_headers(
        ua, sec_ch_ua, extra={"x-browser-time-zone": "Europe/Istanbul"}
    )

    # 1. Sifirdan random mail al
    email = get_new_email(mail_session, ua)
    print(f"Mail: {email}")

    # 2. OTP iste
    otp_req = kling_session.post(
        f"{KLING_API_BASE}/api/auth/otp/request",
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
    otp_req.raise_for_status()
    print("OTP istendi:", otp_req.json())

    # 3. Gelen kutusundan 6 haneli OTP kodunu bekle
    otp_code = wait_for_otp_code(mail_session, ua)
    print(f"OTP Kodu: {otp_code}")

    # 4. OTP dogrula
    verify_res = kling_session.post(
        f"{KLING_API_BASE}/api/auth/otp/verify",
        headers=headers,
        json={
            "email": email,
            "code": otp_code,
            "redirectTo": f"{KLING_WEB_BASE}/?auth=success",
        },
        timeout=30,
    )
    verify_res.raise_for_status()

    # 5. Session bilgisi ve kullanici ID al
    no_cache_headers = build_kling_headers(
        ua,
        sec_ch_ua,
        content_type=None,
        extra={"cache-control": "no-cache", "pragma": "no-cache"},
    )
    session_res = kling_session.get(
        f"{KLING_API_BASE}/api/auth/session",
        headers=no_cache_headers,
        timeout=30,
    )
    session_res.raise_for_status()
    user_info = session_res.json().get("data", {}).get("user", {})
    user_id = user_info.get("id")

    # 6. Kredi bilgisini cek ve print et
    credits_res = kling_session.get(
        f"{KLING_API_BASE}/api/credits/me",
        params={"sessionUserId": user_id, "verify": 1, "refresh": 1, "_": int(time.time() * 1000)},
        headers=tz_headers,
        timeout=30,
    )
    credits_res.raise_for_status()
    credits_data = credits_res.json()
    print(f"Kredi: {credits_data.get('credits')} (Available: {credits_data.get('availableCredits')})")

    # Opsiyonel durum kontrolleri (tarayici akisiyla uyumlu)
    for ep in (
        "/api/users/share-reward/status",
        "/api/users/invite/status",
        "/api/payments/has-succeeded",
        "/api/credits/compensation/maintenance/status",
    ):
        kling_session.get(f"{KLING_API_BASE}{ep}", headers=tz_headers, timeout=20)

    # 7. Moda gore gorselleri yukle
    first_frame_url = None
    last_frame_url = None
    if mode in ("start", "start_end"):
        img_name, img_type, img_bytes = load_image_payload(start_image_path)
        first_frame_url = upload_image(kling_session, headers, img_name, img_type, img_bytes)
        print(f"Yuklenen start frame: {first_frame_url}")

    if mode == "start_end":
        img_name, img_type, img_bytes = load_image_payload(end_image_path)
        last_frame_url = upload_image(kling_session, headers, img_name, img_type, img_bytes)
        print(f"Yuklenen end frame: {last_frame_url}")

    # 8. Video olusturma istegi gonder
    gen_payload = {
        "variant": variant,
        "model": model,
        "resolution": resolution,
        "ratio": ratio,
        "duration": duration,
        "audio": True,
        "prompt": prompt,
    }
    if first_frame_url:
        gen_payload["first_frame"] = first_frame_url
    if last_frame_url:
        gen_payload["last_frame"] = last_frame_url
    print("Olusturma baslatiliyor:", gen_payload)
    create_res = submit_wan30_generation(kling_session, ua, sec_ch_ua, gen_payload)
    if create_res.get("error"):
        raise RuntimeError(f"Olusturma hatasi: {create_res}")

    task_id = create_res.get("taskId") or create_res.get("id")
    print(f"Task ID: {task_id}")

    # 9. Sonucu bekle, yazdir ve indir
    final_task = poll_video_task(kling_session, tz_headers, task_id=task_id)
    result_urls = final_task.get("resultUrls") or []
    if result_urls:
        out_dir = Path(__file__).resolve().parent
        for idx, u in enumerate(result_urls, start=1):
            print(f"Result: {u}")
            suffix = f"_{idx}" if len(result_urls) > 1 else ""
            out_file = out_dir / f"{task_id}{suffix}.mp4"
            saved_path = download_video(kling_session, ua, u, out_file)
            print(f"Indirildi: {saved_path}")
    else:
        print("Task detayi:", json.dumps(final_task, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
