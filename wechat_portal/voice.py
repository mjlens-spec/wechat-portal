"""Voice messages: exact SILK lookup in the decrypted cache, MP3 via wx-cli, local transcription."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile

from .common import Failure, find_tool, run, text_safe, write_new

DEFAULT_MODEL = "mlx-community/whisper-large-v3-turbo"
DEFAULT_PROMPT = "以下是普通话的句子，使用简体中文。"
MAX_VOICE_BYTES = 8 * 1024 * 1024
MAX_HINTS = 30
MAX_SEGMENTS = 200
MEDIA_DB = re.compile(r"media_\d+\.db")
CJK = r"[㐀-鿿　-〿＀-￯]"
PUNCT = {",": "，", "?": "？", "!": "！", ":": "：", ";": "；"}


# ---- locate ----------------------------------------------------------------
def _media_dir(wx):
    root = wx.cache_root
    if root.is_symlink() or not root.is_dir():
        raise Failure("CACHE_UNAVAILABLE")
    folder = root / "message"
    if folder.is_symlink() or not folder.is_dir() or folder.stat().st_uid != os.getuid():
        raise Failure("CACHE_UNAVAILABLE")
    return folder


def voice_rows(wx, server_id, create_time):
    """Count VoiceInfo rows for this exact message across media_N.db in the decrypted cache."""
    folder = _media_dir(wx)
    found = 0
    for name in sorted(os.listdir(folder)):
        if not MEDIA_DB.fullmatch(name):
            continue
        try:
            conn = wx._connect(f"message/{name}")
        except Failure:
            continue
        try:
            found += conn.execute("SELECT COUNT(*) FROM VoiceInfo WHERE svr_id = ? AND create_time = ? "
                                  "AND length(voice_data) > 0", (int(server_id), int(create_time))).fetchone()[0]
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    return found


def probe_audio(path):
    tool = find_tool("ffprobe")
    if not tool:
        return {}
    result = run([tool, "-v", "error", "-print_format", "json", "-show_format", str(path)], timeout=30)
    try:
        duration = float(json.loads(result.stdout or "{}").get("format", {}).get("duration") or 0)
    except ValueError:
        return {}
    return {"duration_seconds": round(duration, 2)} if duration else {}


# ---- transcription ------------------------------------------------------------
def asr_tool():
    return find_tool("mlx_whisper")


def model_cached(model=DEFAULT_MODEL):
    """Offline use only: the model must already be in the local Hugging Face cache."""
    hub = Path(os.environ.get("HF_HUB_CACHE") or Path.home() / ".cache/huggingface/hub")
    snapshots = hub / ("models--" + model.replace("/", "--")) / "snapshots"
    return snapshots.is_dir() and any((s / "weights.safetensors").is_file() or (s / "weights.npz").is_file()
                                      for s in snapshots.iterdir())


def tidy_chinese(text):
    """Whisper emits ASCII punctuation in Chinese; use full-width forms next to CJK."""
    text = (text or "").strip()
    for ascii_mark, full in PUNCT.items():
        text = re.sub(rf"(?<={CJK})\s*{re.escape(ascii_mark)}\s*|\s*{re.escape(ascii_mark)}\s*(?={CJK})", full, text)
    return text


def build_prompt(hints=None):
    words = [h.strip() for h in (hints or []) if isinstance(h, str) and h.strip()][:MAX_HINTS]
    words = [re.sub(r"[\r\n\t]", " ", w)[:40] for w in words]
    return DEFAULT_PROMPT + ("常见词：" + "、".join(words) + "。" if words else "")


def transcribe(path, model=DEFAULT_MODEL, language=None, hints=None, timeout=600):
    tool = asr_tool()
    if not tool:
        raise Failure("ASR_UNAVAILABLE", "mlx_whisper")
    if not model_cached(model):
        raise Failure("ASR_UNAVAILABLE", "model_not_cached")
    path = Path(path)
    with tempfile.TemporaryDirectory(prefix=".asr-", dir=path.parent) as folder:
        # Not conditioning on previous text stops Whisper's repetition loops on short voice clips.
        argv = [tool, str(path), "--model", model, "--output-format", "json", "--output-dir", folder,
                "--verbose", "False", "--condition-on-previous-text", "False", "--initial-prompt", build_prompt(hints)]
        if language:
            argv += ["--language", language]
        result = run(argv, timeout=timeout, env={"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"})
        output = Path(folder) / (path.stem + ".json")
        if result.returncode or not output.is_file():
            raise Failure("ASR_FAILED")
        try:
            data = json.loads(output.read_text(encoding="utf-8"))
        except ValueError:
            raise Failure("ASR_FAILED") from None
    lang = data.get("language")
    fix = tidy_chinese if (lang or language or "zh") in ("zh", "yue") else (lambda s: (s or "").strip())
    segments = [{"start": round(float(s.get("start", 0)), 2), "end": round(float(s.get("end", 0)), 2),
                 "text": text_safe(fix(s.get("text")), 2000)}
                for s in (data.get("segments") or [])[:MAX_SEGMENTS] if (s.get("text") or "").strip()]
    segments, removed = collapse_repeats(segments)
    text = "".join(s["text"] for s in segments) if removed else fix(data.get("text"))
    result = {"text": text_safe(text), "language": lang, "segments": segments,
              "engine": "mlx-whisper (local, offline)", "model": model}
    if removed:
        result["repeated_segments_removed"] = removed
    return result


def collapse_repeats(segments):
    """Drop consecutive duplicate segments, a known Whisper hallucination pattern."""
    kept, removed = [], 0
    for segment in segments:
        if kept and segment["text"] == kept[-1]["text"]:
            removed += 1
            kept[-1]["end"] = segment["end"]
            continue
        kept.append(segment)
    return kept, removed


# ---- extraction -----------------------------------------------------------------
def extract_voice(wx, row, stem, do_transcribe=True, model=DEFAULT_MODEL, language=None, hints=None):
    server_id, create_time = int(row["server_id"]), int(row["create_time"])
    if not server_id:
        raise Failure("MEDIA_METADATA_MISSING")
    wx.refresh_cache()
    matches = voice_rows(wx, server_id, create_time)
    if matches == 0:
        raise Failure("VOICE_NOT_CACHED")
    if matches > 1:
        raise Failure("MEDIA_SOURCE_AMBIGUOUS")
    if not find_tool("ffmpeg"):
        raise Failure("TOOL_MISSING", "ffmpeg")
    target = Path(f"{stem}.mp3")
    if target.exists() or target.is_symlink():
        raise Failure("OUTPUT_EXISTS")
    with tempfile.TemporaryDirectory(prefix=".voice-", dir=target.parent) as folder:
        produced = Path(folder) / "voice.mp3"
        result = run([wx.binary, "media", "extract-voice", "--media-dir", str(_media_dir(wx)), str(server_id),
                      "-o", str(produced)], timeout=120)
        if result.returncode or not produced.is_file():
            raise Failure("VOICE_DECODE_FAILED")
        info = produced.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            raise Failure("VOICE_DECODE_FAILED")
        if info.st_size > MAX_VOICE_BYTES:
            raise Failure("FILE_TOO_LARGE")
        write_new(target, produced.read_bytes())
    out = {"status": "ready", "audio_path": str(target), "format": "mp3", "bytes": target.stat().st_size,
           "audio_transcribed": False, "transcript": None}
    out.update(probe_audio(target))
    if do_transcribe:
        try:
            transcript = transcribe(target, model, language, hints)
        except Failure as exc:
            out["transcribe_error"] = {"code": exc.code, "detail": exc.detail}
        else:
            text_path = Path(f"{stem}.txt")
            write_new(text_path, (transcript["text"] + "\n").encode("utf-8"))
            out.update({"audio_transcribed": True, "transcript": transcript["text"], "transcript_path": str(text_path),
                        "language": transcript["language"], "segments": transcript["segments"],
                        "engine": transcript["engine"], "model": transcript["model"]})
            if transcript.get("repeated_segments_removed"):
                out["repeated_segments_removed"] = transcript["repeated_segments_removed"]
    return out


def capability():
    if not find_tool("ffmpeg"):
        return "unavailable (install ffmpeg)"
    if not asr_tool():
        return "audio only (install mlx-whisper for transcription)"
    if not model_cached():
        return "audio only (whisper model not cached)"
    return "ready (audio + local transcription)"
