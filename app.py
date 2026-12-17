import os, uuid, shutil, subprocess
from pathlib import Path
from flask import Flask, request, render_template, send_file, jsonify
from scenedetect import detect, ContentDetector

BASE = Path(__file__).resolve().parent
WORK = BASE / "work"
WORK.mkdir(exist_ok=True)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 800 * 1024 * 1024  # 800 MB upload limit

FILTERS = {
    "none": None,
    "orange": "eq=contrast=1.2:brightness=0.05:saturation=1.3,colorbalance=rs=0.3:gs=-0.1:bs=-0.3",
    "gold": "eq=contrast=1.15:brightness=0.08:saturation=1.2,colorbalance=rs=0.25:gs=0.15:bs=-0.3",
    "red": "eq=contrast=1.25:brightness=0.03:saturation=1.4,colorbalance=rs=0.4:gs=-0.2:bs=-0.3",
    "blue": "eq=contrast=1.2:brightness=0.05:saturation=1.3,colorbalance=rs=-0.3:gs=-0.1:bs=0.4",
    "cyan": "eq=contrast=1.15:brightness=0.08:saturation=1.4,colorbalance=rs=-0.3:gs=0.1:bs=0.3",
    "purple": "eq=contrast=1.25:saturation=1.4,colorbalance=rs=0.2:gs=-0.2:bs=0.4",
    "pink": "eq=contrast=1.15:brightness=0.05:saturation=1.4,colorbalance=rs=0.3:gs=-0.05:bs=0.15",
    "green": "eq=contrast=1.2:brightness=0.08:saturation=1.4,colorbalance=rs=-0.3:gs=0.3:bs=-0.2",
    "sepia": "colorchannelmixer=.393:.769:.189:0:.349:.686:.168:0:.272:.534:.131",
    "bw": "hue=s=0",
    "neon": "eq=contrast=1.4:brightness=0.1:saturation=2.0,colorbalance=rs=0.5:gs=0.1:bs=-0.4",
}

def run(cmd):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if p.returncode:
        raise RuntimeError((p.stderr or "FFmpeg error")[-2500:])
    return p

def duration(path):
    out = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "default=noprint_wrappers=1:nokey=1", str(path)]).stdout.strip()
    return float(out)

def has_audio(path):
    p = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0",
                        "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return p.stdout.strip() == "audio"

def safe_unlink(path):
    try: Path(path).unlink(missing_ok=True)
    except Exception: pass

@app.get("/")
def index():
    return render_template("index.html")

@app.post("/process")
def process_video():
    job = WORK / uuid.uuid4().hex
    job.mkdir(parents=True)
    try:
        video = request.files.get("video")
        music = request.files.get("music")
        if not video:
            return jsonify(error="Выберите исходное видео."), 400

        src = job / "input_video"
        video.save(src)
        if src.stat().st_size == 0:
            raise ValueError("Видео пустое.")
        total = duration(src)
        if total <= 0:
            raise ValueError("Не удалось определить длительность видео.")

        cut = max(0.0, min(float(request.form.get("cut", 0)), 30.0))
        seg = max(2.0, min(float(request.form.get("segment", 6)), 60.0))
        start, end = min(cut, total), max(min(cut, total), total - cut)
        if end - start < 1:
            raise ValueError("После обрезки видео слишком короткое.")

        # Scene detection is performed on the uploaded source.
        scenes = detect(str(src), ContentDetector())
        scene_ranges = []
        last = 0.0
        for scene_start, scene_end in scenes:
            a, b = scene_start.get_seconds(), scene_end.get_seconds()
            if a > last:
                scene_ranges.append((last, a))
            last = b
        if last < total:
            scene_ranges.append((last, total))
        if not scene_ranges:
            scene_ranges = [(0.0, total)]

        min_len = max(1.0, seg * 0.45)
        pieces = []
        for a, b in scene_ranges:
            a, b = max(a, start), min(b, end)
            if b - a >= min_len:
                # Split long scenes into manageable clips.
                t = a
                while t < b:
                    d = min(seg, b - t)
                    if d >= 1.0:
                        pieces.append((t, d))
                    t += seg
        if not pieces:
            t = start
            while t < end:
                d = min(seg, end - t)
                if d >= 1.0: pieces.append((t, d))
                t += seg

        if request.form.get("shuffle") == "1":
            import random
            random.shuffle(pieces)

        concat_lines = []
        for i, (offset, length) in enumerate(pieces):
            part = job / f"part_{i:04d}.mp4"
            run(["ffmpeg", "-y", "-ss", str(offset), "-i", str(src), "-t", str(length),
                 "-an", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                 "-pix_fmt", "yuv420p", "-avoid_negative_ts", "make_zero", str(part)])
            concat_lines.append(f"file '{part.as_posix()}'")

        concat_file = job / "concat.txt"
        concat_file.write_text("\n".join(concat_lines), encoding="utf-8")
        joined = job / "joined.mp4"
        run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file),
             "-c", "copy", str(joined)])

        width = request.form.get("resolution", "1920:1080")
        allowed = {"1920:1080", "1280:720", "1080:1920", "1080:1080", "original"}
        if width not in allowed: width = "1920:1080"
        vf = []
        if width != "original":
            w, h = width.split(":")
            vf += [f"scale={w}:{h}:force_original_aspect_ratio=decrease",
                   f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"]
        color = request.form.get("filter", "none")
        if color not in FILTERS: color = "none"
        if FILTERS[color]: vf.append(FILTERS[color])

        output = job / "Davs_Redaktor_Final.mp4"
        cmd = ["ffmpeg", "-y", "-i", str(joined)]
        if music and music.filename:
            music_path = job / "music_upload"
            music.save(music_path)
            cmd += ["-stream_loop", "-1", "-i", str(music_path)]
            cmd += ["-map", "0:v:0", "-map", "1:a:0"]
            cmd += ["-c:a", "aac", "-b:a", "192k", "-shortest"]
        elif has_audio(src) and request.form.get("mute") != "1":
            cmd += ["-map", "0:v:0", "-map", "0:a?"]
            cmd += ["-c:a", "aac", "-b:a", "160k"]
        else:
            cmd += ["-an"]
        if vf: cmd += ["-vf", ",".join(vf)]
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22",
                "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(output)]
        run(cmd)

        # Return output and clean the temporary job after the response closes.
        response = send_file(output, as_attachment=True, download_name="Davs_Redaktor_Final.mp4",
                             mimetype="video/mp4")
        @response.call_on_close
        def cleanup():
            shutil.rmtree(job, ignore_errors=True)
        return response
    except Exception as e:
        shutil.rmtree(job, ignore_errors=True)
        return jsonify(error=str(e)), 500

@app.get("/health")
def health():
    return {"ok": True}

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
