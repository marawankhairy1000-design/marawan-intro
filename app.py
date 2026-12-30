import base64
import io
import ipaddress
import os
import shutil
import socket
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urljoin, urlparse

import imageio_ffmpeg
import requests
from flask import Flask, render_template_string, request, send_file

app = Flask(__name__)

MAX_VIDEO_BYTES = 100 * 1024 * 1024
MAX_SCRIPT_BYTES = 80 * 1024 * 1024
ALLOWED_DIMENSIONS = {360, 540, 720, 1080}

INDEX_HTML = r"""<!doctype html>
<html lang="ar" dir="rtl">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>مروان إنتو | تحويل فيديو إلى إنترو</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      padding: 24px;
      font-family: Tahoma, Arial, sans-serif;
      color: #eef2ff;
      background: radial-gradient(circle at top, #172554, #070b18 65%);
    }
    main {
      width: min(680px, 100%);
      padding: 32px;
      border: 1px solid #334155;
      border-radius: 24px;
      background: rgba(15, 23, 42, .92);
      box-shadow: 0 24px 80px rgba(0, 0, 0, .35);
    }
    h1 { margin: 0 0 8px; color: #93c5fd; }
    p { line-height: 1.8; color: #cbd5e1; }
    form { display: grid; gap: 16px; margin-top: 24px; }
    label { font-weight: bold; }
    input, select, button {
      width: 100%;
      padding: 14px;
      border-radius: 12px;
      border: 1px solid #475569;
      font: inherit;
    }
    input, select { color: #0f172a; background: #f8fafc; }
    button {
      border: 0;
      color: white;
      background: #2563eb;
      cursor: pointer;
      font-weight: bold;
    }
    button:hover { background: #1d4ed8; }
    .note { font-size: 14px; }
    .error {
      padding: 12px;
      border-radius: 10px;
      color: #fecaca;
      background: #7f1d1d;
    }
  </style>
</head>
<body>
  <main>
    <h1>مروان إنتو</h1>
    <p>الصق رابط فيديو، واختر الدقة، وحمّل سكربت الإنترو بصيغة <b>intro.lua</b>.</p>
    {% if error %}<p class="error">{{ error }}</p>{% endif %}
    <form action="/convert" method="post">
      <label for="video_url">رابط الفيديو</label>
      <input id="video_url" name="video_url" type="url" required maxlength="2048"
             placeholder="https://example.com/video.mp4" value="{{ video_url }}">
      <label for="max_dimension">دقة الإطارات</label>
      <select id="max_dimension" name="max_dimension">
        <option value="360">360px — سريع وحجم أصغر</option>
        <option value="540">540px — متوازن</option>
        <option value="720" selected>720px — جودة جيدة</option>
        <option value="1080">1080px — أعلى جودة</option>
      </select>
      <button type="submit">حوّل الفيديو الآن</button>
    </form>
    <p class="note">يحتفظ التحويل بترتيب الإطارات وFPS الأصلي، بدون صوت. الحجم النهائي يعتمد على طول الفيديو والدقة.</p>
  </main>
</body>
</html>
"""

# The Luau template is embedded below so the three deployment files are enough.
LUAU_TEMPLATE = r"""@@MARWAN_LUAU_TEMPLATE@@"""

LUAU_TEMPLATE = LUAU_TEMPLATE.replace(
    "-- Full-quality image-sequence intro for video_6061h4.mp4.",
    "-- Marwan Intro — separate JPEG frames, chronological playback, no audio.",
)
LUAU_TEMPLATE = LUAU_TEMPLATE.replace("local FPS = 30", "local FPS = @@FPS@@")
LUAU_TEMPLATE = LUAU_TEMPLATE.replace(
    'local FILE_PREFIX = "video_6061_720_"',
    'local FILE_PREFIX = "@@FILE_PREFIX@@"',
)
LUAU_TEMPLATE = LUAU_TEMPLATE.replace(
    'local Folder = "FRrFares_Video_6061"',
    'local Folder = "@@FOLDER@@"',
)


class UserError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def ffmpeg_executable():
    executable = imageio_ffmpeg.get_ffmpeg_exe()
    if os.access(executable, os.X_OK):
        return executable
    # Some serverless filesystems preserve files without executable permission.
    target = "/tmp/marwan_ffmpeg"
    shutil.copy2(executable, target)
    os.chmod(target, 0o755)
    return target


def validate_video_url(url):
    if not url or len(url) > 2048:
        raise UserError("أدخل رابط فيديو صالح.")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise UserError("الرابط يجب أن يبدأ بـ http أو https.")
    if parsed.username or parsed.password:
        raise UserError("روابط البيانات المشفرة غير مدعومة.")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(parsed.hostname, port, type=socket.SOCK_STREAM)
    except (OSError, ValueError) as exc:
        raise UserError("تعذر التحقق من عنوان الرابط.") from exc
    if not addresses:
        raise UserError("تعذر التحقق من عنوان الرابط.")
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address[4][0])
        except ValueError as exc:
            raise UserError("عنوان الرابط غير صالح.") from exc
        if not ip.is_global:
            raise UserError("يُسمح بالروابط العامة فقط.")
    return url


def download_video(url, destination):
    current_url = url
    for _ in range(4):
        current_url = validate_video_url(current_url)
        try:
            with requests.get(
                current_url,
                stream=True,
                timeout=(10, 30),
                allow_redirects=False,
                headers={"User-Agent": "MarwanIntro/1.0"},
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("Location")
                    if not location:
                        raise UserError("التحويل التلقائي للرابط غير صالح.")
                    current_url = urljoin(current_url, location)
                    continue
                response.raise_for_status()
                declared = response.headers.get("Content-Length")
                if declared:
                    try:
                        if int(declared) > MAX_VIDEO_BYTES:
                            raise UserError("حجم الفيديو أكبر من الحد المسموح.", 413)
                    except ValueError:
                        pass
                total = 0
                with open(destination, "wb") as output:
                    for chunk in response.iter_content(1024 * 1024):
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_VIDEO_BYTES:
                            raise UserError("حجم الفيديو أكبر من الحد المسموح.", 413)
                        output.write(chunk)
                if total == 0:
                    raise UserError("الملف الذي تم تنزيله فارغ.")
                return
        except requests.RequestException as exc:
            raise UserError("تعذر تنزيل الفيديو من الرابط.") from exc
    raise UserError("عدد تحويلات الرابط كبير جدًا.")


def probe_fps(video_path):
    reader = imageio_ffmpeg.read_frames(str(video_path))
    try:
        metadata = next(reader)
    finally:
        reader.close()
    try:
        fps = float(metadata.get("fps") or 0)
    except (TypeError, ValueError) as exc:
        raise UserError("تعذر قراءة معدل frames الفيديو.") from exc
    if fps <= 0:
        raise UserError("الفيديو لا يحتوي على مسار فيديو صالح.")
    return fps


def extract_frames(video_path, frame_directory, max_dimension=720, jpeg_quality=5):
    frame_directory.mkdir(parents=True, exist_ok=True)
    output_pattern = str(frame_directory / "frame_%06d.jpg")
    scale = (
        f"scale={max_dimension}:{max_dimension}:flags=lanczos:"
        "force_original_aspect_ratio=decrease"
    )
    command = [
        ffmpeg_executable(),
        "-y",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-map",
        "0:v:0",
        "-an",
        "-vf",
        scale,
        "-fps_mode",
        "passthrough",
        "-q:v",
        str(jpeg_quality),
        output_pattern,
    ]
    try:
        subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=180,
        )
    except subprocess.TimeoutExpired as exc:
        raise UserError("استغرق تحويل الفيديو وقتًا طويلًا.", 504) from exc
    except subprocess.CalledProcessError as exc:
        raise UserError("تعذر قراءة الفيديو أو تحويله إلى إطارات.") from exc
    frames = sorted(frame_directory.glob("frame_*.jpg"))
    if not frames:
        raise UserError("لم يتم العثور على إطارات في الفيديو.")
    return frames


def make_luau(frames, fps):
    entries = []
    for path in frames:
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        entries.append('    "' + encoded + '",')
    count = len(frames)
    fps_text = format(fps, ".6f").rstrip("0").rstrip(".")
    replacements = {
        "@@FRAMES@@": "\n".join(entries),
        "@@FRAME_COUNT@@": str(count),
        "@@DATA_COUNT@@": str(count),
        "@@FREEZE_START@@": str(count + 1),
        "@@FREEZE_INDEX@@": str(count),
        "@@FPS@@": fps_text,
        "@@FILE_PREFIX@@": "marwan_",
        "@@FOLDER@@": "Marwan_Intro",
    }
    output = LUAU_TEMPLATE
    for marker, value in replacements.items():
        output = output.replace(marker, value)
    if "@@" in output:
        raise RuntimeError("Unresolved Luau template marker")
    return output


def convert_video_file(video_path, max_dimension=720):
    fps = probe_fps(video_path)
    with tempfile.TemporaryDirectory(prefix="marwan_frames_") as temporary:
        frames = extract_frames(
            video_path,
            Path(temporary),
            max_dimension=max_dimension,
            jpeg_quality=5,
        )
        script = make_luau(frames, fps)
    payload = script.encode("utf-8")
    if len(payload) > MAX_SCRIPT_BYTES:
        raise UserError("السكربت كبير جدًا؛ جرّب دقة أقل.", 413)
    return payload


def error_page(message, status, video_url=""):
    return render_template_string(
        INDEX_HTML,
        error=message,
        video_url=video_url,
    ), status


@app.get("/")
def index():
    return render_template_string(INDEX_HTML, error=None, video_url="")


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/convert")
def convert():
    video_url = request.form.get("video_url", "").strip()
    try:
        max_dimension = int(request.form.get("max_dimension", "720"))
        if max_dimension not in ALLOWED_DIMENSIONS:
            raise UserError("اختر دقة مدعومة.")
        with tempfile.TemporaryDirectory(prefix="marwan_video_") as temporary:
            video_path = Path(temporary) / "source_video"
            download_video(video_url, video_path)
            payload = convert_video_file(video_path, max_dimension=max_dimension)
    except UserError as exc:
        return error_page(str(exc), exc.status, video_url)
    except Exception:
        app.logger.exception("Video conversion failed")
        return error_page("حدث خطأ غير متوقع أثناء التحويل.", 502, video_url)
    return send_file(
        io.BytesIO(payload),
        as_attachment=True,
        download_name="intro.lua",
        mimetype="text/plain",
        max_age=0,
    )


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
        use_reloader=False,
    )
