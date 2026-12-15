#!/usr/bin/env python3
"""
AudioFlow — real-time voice query -> STT (ru/en/lv auto) -> Claude -> second monitor.

Components:
  AudioCapture          system audio (WASAPI loopback: Chrome/any app sound) -> fallback microphone
  SpeechToText          Google Speech Recognition, auto language pick (ru-RU / en-US / lv-LV)
  AIProcessor           Claude API with the workspace source code as context (prompt-cached)
  SecondMonitorDisplay  borderless fullscreen window on monitor #2, white on dark, big font
  App (GUI)             tkinter: Start/Stop, status, current text

Hotkeys: Ctrl+Shift+Q start/stop, Ctrl+Shift+W toggle second-monitor display.
Run:  python audio_flow.py            (GUI)
      python audio_flow.py --selftest (no audio/GUI, checks config + workspace + Claude)
"""

from __future__ import annotations

import argparse
try:
    import audioop  # removed in Python 3.13 -> audioop-lts provides it
except ImportError:  # pragma: no cover
    import audioop_lts as audioop  # type: ignore
import importlib
import importlib.util
import os
import queue
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# ----------------------------------------------------------------------------
# Dependency check
# ----------------------------------------------------------------------------
REQUIRED = {
    "speech_recognition": "SpeechRecognition",
    "anthropic": "anthropic",
    "dotenv": "python-dotenv",
}
OPTIONAL = {
    "pyaudio": "PyAudio",              # microphone (on Windows PyAudioWPatch replaces it)
    "pyaudiowpatch": "PyAudioWPatch",  # Windows loopback (system / Chrome audio)
    "win32api": "pywin32",             # second monitor geometry
    "keyboard": "keyboard",            # global hotkeys
}


def check_dependencies(auto_install: bool = True) -> None:
    missing = [pkg for mod, pkg in REQUIRED.items() if importlib.util.find_spec(mod) is None]
    if missing:
        print(f"[AudioFlow] Missing packages: {', '.join(missing)}")
        if auto_install:
            req = Path(__file__).with_name("requirements.txt")
            cmd = [sys.executable, "-m", "pip", "install"] + (["-r", str(req)] if req.exists() else missing)
            print("[AudioFlow] Installing:", " ".join(cmd))
            subprocess.call(cmd)
        still = [p for m, p in REQUIRED.items() if importlib.util.find_spec(m) is None]
        if still:
            sys.exit(f"[AudioFlow] Cannot continue, install manually: pip install {' '.join(still)}")
    for mod, pkg in OPTIONAL.items():
        if mod == "pyaudio" and importlib.util.find_spec("pyaudiowpatch"):
            continue
        if importlib.util.find_spec(mod) is None:
            print(f"[AudioFlow] optional '{pkg}' not installed -> related feature disabled")


check_dependencies()

# PyAudioWPatch is a drop-in PyAudio fork with prebuilt wheels for new Python versions;
# use it for speech_recognition's Microphone when plain PyAudio isn't installed.
if importlib.util.find_spec("pyaudio") is None and importlib.util.find_spec("pyaudiowpatch") is not None:
    import pyaudiowpatch as _pa_alias
    sys.modules["pyaudio"] = _pa_alias

import speech_recognition as sr  # noqa: E402
from dotenv import load_dotenv    # noqa: E402

load_dotenv(Path(__file__).with_name(".env"))

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
CFG = {
    "backend": os.getenv("AI_BACKEND", "auto"),  # auto | claude | gemini | local
    "gemini_key": os.getenv("GEMINI_API_KEY", ""),
    "gemini_model": os.getenv("GEMINI_MODEL", "gemini-flash-latest"),
    # tried in order when a model is overloaded (503) or out of free quota (429)
    "gemini_fallbacks": os.getenv("GEMINI_FALLBACKS",
                                  "gemini-flash-lite-latest,gemini-3.5-flash-lite,gemini-3.1-flash-lite"),
    "gemini_url": "https://generativelanguage.googleapis.com/v1beta/openai",
    "gemini_timeout": float(os.getenv("GEMINI_TIMEOUT", "12")),  # socket timeout per model attempt
    "hedge_delay": float(os.getenv("GEMINI_HEDGE_DELAY", "2.5")),  # silent this long -> also ask next model
    "gemini_deadline": float(os.getenv("GEMINI_DEADLINE", "30")),  # give up on Gemini after this
    "gemini_effort": os.getenv("GEMINI_REASONING", ""),  # "", none, low, medium, high
    "api_key": os.getenv("ANTHROPIC_API_KEY", ""),
    "local_url": os.getenv("LOCAL_LLM_URL", ""),  # empty = probe LM Studio :1234/:1235, Ollama :11434
    "local_model": os.getenv("LOCAL_LLM_MODEL", ""),  # empty = first loaded model
    "model": os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5"),
    "max_tokens": int(os.getenv("CLAUDE_MAX_TOKENS", "1500")),
    "workspace": os.getenv("WORKSPACE_DIR", str(Path.cwd() / "workspace")),
    "max_context_chars": int(os.getenv("MAX_CONTEXT_CHARS", "200000")),
    "audio_source": os.getenv("AUDIO_SOURCE", "auto"),  # auto | loopback | mic
    "loopback_device": os.getenv("LOOPBACK_DEVICE", ""),  # part of output device name; empty = Windows default
    "silence_sec": float(os.getenv("SILENCE_SEC", "1.2")),
    "min_words": int(os.getenv("MIN_WORDS", "2")),  # shorter phrases are treated as noise
    "phrase_limit_sec": float(os.getenv("PHRASE_LIMIT_SEC", "30")),
    "energy_threshold": int(os.getenv("ENERGY_THRESHOLD", "0")),  # 0 = auto-calibrate
    "font_size": int(os.getenv("DISPLAY_FONT_SIZE", "28")),
    "display_size": os.getenv("DISPLAY_SIZE", "900x600"),
    "monitor_index": int(os.getenv("DISPLAY_MONITOR", "1")),  # 0 = primary, 1 = second
}

LANGS = ["ru-RU", "en-US", "lv-LV"]
# e.g. LANG_BOOST=lv-LV:1.3  -> prefer Latvian when recognitions are close
LANG_BOOST = {k.strip(): float(v) for k, v in (x.split(":") for x in os.getenv("LANG_BOOST", "").split(",") if ":" in x)}
CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".h", ".cpp", ".hpp", ".cs",
            ".go", ".rs", ".rb", ".php", ".kt", ".swift", ".html", ".css", ".scss", ".sql",
            ".sh", ".json", ".yaml", ".yml", ".toml", ".md"}
SKIP_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "dist", "build", ".idea", ".vscode"}
SYSTEM_INSTRUCTION = ("Проанализируй запрос пользователя относительно представленного кода проекта. "
                      "Дай точный, технически обоснованный ответ. Кратко и по делу: 2–5 предложений, код только если "
                      "он реально нужен. Пиши нормально: предложения начинаются с заглавной буквы, НЕ пиши всё заглавными и НЕ пиши всё строчными; без эмодзи и без markdown-заголовков. Если вопрос не про код проекта — "
                      "просто ответь на него как технический эксперт. Вопрос получен распознаванием речи и может "
                      "содержать ошибки в технических терминах и названиях (например «дивиденды» вместо divide, "
                      "«Malta threading» вместо multithreading) — понимай по смыслу и по коду проекта. "
                      "Строки кода пронумерованы («84| ...»): на вопросы про номер строки отвечай по этой нумерации.")
LANG_NAMES = {"ru-RU": "Russian (русский)", "en-US": "English", "lv-LV": "Latvian (latviešu)"}


# ----------------------------------------------------------------------------
# AudioCapture
# ----------------------------------------------------------------------------
class AudioCapture:
    """Returns sr.AudioData per phrase. Loopback (system/Chrome audio) first, mic fallback."""

    CHUNK_SEC = 0.05

    def __init__(self, log=print):
        self.log = log
        self.mode = None
        self._pa = None
        self._stream = None
        self._rate = 16000
        self._channels = 1
        self._sw = 2
        self._mic = None
        self._recognizer = sr.Recognizer()
        self._threshold = CFG["energy_threshold"]
        self._mic_src = None
        self._min_threshold = 300
        self.cut = threading.Event()

    # -- setup ---------------------------------------------------------------
    def open(self) -> str:
        want = CFG["audio_source"]
        if want in ("auto", "loopback") and self._open_loopback():
            self.mode = "loopback"
        elif want in ("auto", "mic") and self._open_mic():
            self.mode = "mic"
        else:
            raise RuntimeError("No audio source available (install PyAudio / PyAudioWPatch)")
        self.log(f"Audio source: {self.mode}")
        return self.mode

    def _open_loopback(self) -> bool:
        try:
            import pyaudiowpatch as pyaudio  # Windows only
        except ImportError:
            return False
        try:
            pa = pyaudio.PyAudio()
            wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            out = pa.get_device_info_by_index(wasapi["defaultOutputDevice"])
            want = CFG["loopback_device"].lower()
            loops = list(pa.get_loopback_device_info_generator())
            self.log("Output devices: " + " | ".join(lb["name"].replace(" [Loopback]", "") for lb in loops))
            if want:
                match = [lb for lb in loops if want in lb["name"].lower()]
                if match:
                    out = match[0]
                else:
                    self.log(f"LOOPBACK_DEVICE '{CFG['loopback_device']}' not found, using default output")
            dev = out
            if not out.get("isLoopbackDevice"):
                for lb in pa.get_loopback_device_info_generator():
                    if out["name"] in lb["name"]:
                        dev = lb
                        break
                else:
                    pa.terminate()
                    return False
            self._rate = int(dev["defaultSampleRate"])
            self._channels = int(dev["maxInputChannels"]) or 2
            self._stream = pa.open(format=pyaudio.paInt16, channels=self._channels, rate=self._rate,
                                   input=True, input_device_index=dev["index"],
                                   frames_per_buffer=int(self._rate * self.CHUNK_SEC))
            self._pa = pa
            self.log(f"Loopback device: {dev['name']}")
            return True
        except Exception as e:  # noqa: BLE001
            self.log(f"Loopback failed: {e}")
            return False

    def _open_mic(self) -> bool:
        try:
            self._mic = sr.Microphone()
            src = self._mic.__enter__()  # keep the stream open; read it in our own VAD loop
            self._mic_src = src
            self._rate, self._channels, self._sw = src.SAMPLE_RATE, 1, src.SAMPLE_WIDTH
            self._min_threshold = 150  # mics are quieter than loopback
            return True
        except Exception as e:  # noqa: BLE001
            self.log(f"Microphone failed: {e}")
            return False

    def close(self):
        try:
            if self._stream:
                self._stream.stop_stream()
                self._stream.close()
            if self._pa:
                self._pa.terminate()
        except Exception:  # noqa: BLE001
            pass
        try:
            if self._mic is not None and self._mic_src is not None:
                self._mic.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass
        self._stream = self._pa = self._mic = self._mic_src = None

    # -- capture -------------------------------------------------------------
    def listen(self, stop: threading.Event, timeout: float = 10.0) -> sr.AudioData | None:
        return self._listen_loopback(stop, timeout)

    def send_now(self):
        """User pressed 'answer now': end the current phrase immediately."""
        self.cut.set()

    def _listen_loopback(self, stop, timeout):
        frames_per_chunk = int(self._rate * self.CHUNK_SEC)
        if not self._threshold:  # calibrate on ~0.5 s
            levels = sorted(self._rms(self._read(frames_per_chunk)) for _ in range(10))
            self._threshold = min(1500, max(self._min_threshold, int(levels[2] * 2.5)))  # cap if music was playing
            self.log(f"Voice threshold: {self._threshold}")
        buf, speaking, silent_for, start = [], False, 0.0, time.time()
        pre = []  # small pre-roll so first syllable isn't cut
        self.cut.clear()
        while not stop.is_set():
            data = self._read(frames_per_chunk)
            loud = self._rms(data) > self._threshold
            if self.cut.is_set():  # "answer now" pressed
                self.cut.clear()
                if speaking:
                    self.log("Phrase ended manually (answer now)")
                    break
            if not speaking:
                pre = (pre + [data])[-6:]
                if loud:
                    speaking, buf = True, list(pre)
                elif time.time() - start > timeout:
                    return None
                continue
            buf.append(data)
            silent_for = 0.0 if loud else silent_for + self.CHUNK_SEC
            if silent_for >= CFG["silence_sec"] or len(buf) * self.CHUNK_SEC >= CFG["phrase_limit_sec"]:
                break
        if not buf:
            return None
        raw = self.to_mono(b"".join(buf), self._channels, self._sw)
        return sr.AudioData(raw, self._rate, self._sw)

    @staticmethod
    def to_mono(raw: bytes, channels: int, sw: int = 2) -> bytes:
        if channels <= 1:
            return raw
        if channels == 2:
            return audioop.tomono(raw, sw, 0.5, 0.5)
        import array  # 5.1 / 7.1 headsets: average front-left + front-right
        a = array.array("h", raw[: len(raw) - len(raw) % (sw * channels)])
        return array.array("h", ((a[i] + a[i + 1]) // 2 for i in range(0, len(a), channels))).tobytes()

    def _read(self, n):
        if self.mode == "mic":
            return self._mic_src.stream.read(n)
        try:
            return self._stream.read(n, exception_on_overflow=False)
        except OSError as e:  # headphones unplugged / default device changed
            self.log(f"Audio device lost ({e}); reopening…")
            self.close()
            time.sleep(1)
            self._threshold = CFG["energy_threshold"]
            if not self._open_loopback():
                time.sleep(2)
            return b"\x00\x00" * n * max(1, self._channels)

    def _rms(self, data):
        return audioop.rms(data, self._sw)


# ----------------------------------------------------------------------------
# SpeechToText
# ----------------------------------------------------------------------------
class SpeechToText:
    """Runs Google STT for ru/en/lv in parallel and keeps the most confident result."""

    def __init__(self):
        self.r = sr.Recognizer()
        self.pool = ThreadPoolExecutor(max_workers=len(LANGS))
        self.errors: list[str] = []

    def _one(self, audio, lang):
        try:
            res = self.r.recognize_google(audio, language=lang, show_all=True)
        except sr.UnknownValueError:
            return lang, "", 0.0
        except sr.RequestError as e:  # no internet / Google refused
            self.errors.append(f"{lang}: {e}")
            return lang, "", 0.0
        if not res or not isinstance(res, dict) or not res.get("alternative"):
            return lang, "", 0.0
        alt = res["alternative"][0]
        return lang, alt.get("transcript", ""), float(alt.get("confidence", 0.0))

    def recognize(self, audio: sr.AudioData) -> tuple[str, str]:
        self.errors = []
        results = list(self.pool.map(lambda l: self._one(audio, l), LANGS))
        return self.pick_best(results)

    @staticmethod
    def pick_best(results):
        """results: [(lang, text, conf)] -> (text, lang).

        Score = confidence x coverage (longer transcript of the same audio = more of it understood),
        then penalise text in the wrong alphabet for that language (ru without Cyrillic, en/lv with it)."""
        valid = [(l, t, c) for l, t, c in results if t]
        if not valid:
            return "", ""
        max_words = max(len(t.split()) for _, t, _ in valid)
        best, best_score = valid[0], -1.0
        for lang, text, conf in valid:
            has_cyr = any("\u0400" <= ch <= "\u04ff" for ch in text)
            # Google returns no confidence for lv-LV (and for some alternatives) -> neutral 0.7, not a penalty
            score = (conf or 0.7) * (len(text.split()) / max_words) ** 0.5 * LANG_BOOST.get(lang, 1.0)
            if lang == "ru-RU":
                score *= 1.15 if has_cyr else 0.5
            elif has_cyr:
                score *= 0.3
            if lang == "lv-LV":
                # Google's lv model often "hears" English as Latvian-looking Latin text without diacritics;
                # real Latvian speech almost always yields ā/č/ē/ī/š/ū/ž...
                score *= 1.35 if any(ch in "āčēģīķļņšūžĀČĒĢĪĶĻŅŠŪŽ" for ch in text) else 0.55
            if score > best_score:
                best, best_score = (lang, text, conf), score
        return best[1], best[0]


# ----------------------------------------------------------------------------
# AIProcessor
# ----------------------------------------------------------------------------
class IncompleteStream(ConnectionError):
    """Server closed the stream before the answer finished."""


class AIProcessor:
    def __init__(self, workspace: str | None = None, log=print):
        self.log = log
        backend = CFG["backend"]
        if backend == "auto":
            backend = "claude" if CFG["api_key"] else "gemini" if CFG["gemini_key"] else "local"
        self.backend = backend
        self.local_model = None
        if backend == "gemini":
            if not CFG["gemini_key"]:
                raise RuntimeError("GEMINI_API_KEY is not set (.env)")
            log(f"AI backend: Gemini ({CFG['gemini_model']}), fallback: local LLM")
        elif backend == "claude":
            import anthropic
            if not CFG["api_key"]:
                raise RuntimeError("ANTHROPIC_API_KEY is not set (.env)")
            self.client = anthropic.Anthropic(api_key=CFG["api_key"])
            log(f"AI backend: Claude ({CFG['model']})")
        else:
            self.local_model = CFG["local_model"] or self._local_first_model()
            log(f"AI backend: local {CFG['local_url']} ({self.local_model})")
        self.workspace = Path(workspace or CFG["workspace"])
        self.log = log
        self.context = ""
        self.reload_workspace()

    @staticmethod
    def collect_workspace(root: Path, limit: int) -> tuple[str, int]:
        if not root.exists():
            return "", 0
        parts, total, count = [], 0, 0
        for p in sorted(root.rglob("*")):
            if any(s in p.parts for s in SKIP_DIRS) or not p.is_file() or p.suffix.lower() not in CODE_EXT:
                continue
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            numbered = "\n".join(f"{i:>4}| {line}" for i, line in enumerate(txt.splitlines(), 1))
            block = f'<file path="{p.relative_to(root).as_posix()}" lines="numbered: N| code">\n{numbered}\n</file>\n'
            if total + len(block) > limit:
                parts.append(f"<!-- truncated: context limit {limit} chars reached -->")
                break
            parts.append(block)
            total += len(block)
            count += 1
        return "".join(parts), count

    def reload_workspace(self):
        self.context, n = self.collect_workspace(self.workspace, CFG["max_context_chars"])
        self.log(f"Workspace: {self.workspace} — {n} files, {len(self.context):,} chars")

    # -- local OpenAI-compatible server (LM Studio) ---------------------------
    def _local_first_model(self) -> str:
        import json, urllib.request
        urls = [CFG["local_url"]] if CFG["local_url"] else [
            "http://localhost:1234/v1", "http://localhost:1235/v1", "http://localhost:11434/v1"]
        ids = None
        for url in urls:
            try:
                with urllib.request.urlopen(url.rstrip("/") + "/models", timeout=3) as r:
                    ids = [m["id"] for m in json.load(r).get("data", []) if "embed" not in m["id"].lower()]
                CFG["local_url"] = url
                break
            except Exception:  # noqa: BLE001
                continue
        if ids:  # LM Studio: prefer a model that is already loaded in memory
            try:
                base = CFG["local_url"].rsplit("/v1", 1)[0]
                with urllib.request.urlopen(base + "/api/v0/models", timeout=3) as r:
                    loaded = [m["id"] for m in json.load(r).get("data", [])
                              if m.get("state") == "loaded" and m.get("type") in ("llm", "vlm")]
                if loaded:
                    ids = loaded + [i for i in ids if i not in loaded]
            except Exception:  # noqa: BLE001
                pass
        if ids is None:
            raise RuntimeError(f"Local LLM server not found ({', '.join(urls)}) — start LM Studio server")
        if not ids:
            raise RuntimeError("Local LLM server has no models loaded")
        return ids[0]

    @staticmethod
    def _strip_think(text: str) -> str:
        """Hide <think>...</think> reasoning that Qwen-style models emit inline."""
        import re
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
        if "<think>" in text:  # still thinking
            text = text.split("<think>")[0] + "…думаю…"
        return text.lstrip()

    def _ask_local(self, query: str, on_delta=None) -> str:
        if not self.local_model or not CFG["local_url"]:
            found = self._local_first_model()
            self.local_model = CFG["local_model"] or found
        return self._ask_openai_compat(CFG["local_url"], self.local_model, "", query, on_delta)

    STICKY_FILE = Path(__file__).with_name(".gemini_model")

    def _gemini_models(self) -> list[str]:
        order = [CFG["gemini_model"]] + [m.strip() for m in CFG["gemini_fallbacks"].split(",") if m.strip()]
        try:  # "model|unix_time": the model that last answered, kept 30 min, then retry the smarter one
            sticky, ts = (self.STICKY_FILE.read_text().strip().split("|") + ["0"])[:2]
            if sticky and time.time() - float(ts) < 1800:
                order.insert(0, sticky)
        except (OSError, ValueError):
            pass
        now = time.time()
        models = [m for m in dict.fromkeys(order) if self._quota_until.get(m, 0) < now]
        return models or list(dict.fromkeys(order))

    QUOTA_FILE = Path(__file__).with_name(".gemini_quota")
    try:  # model -> time until which it's skipped (free daily quota used up, HTTP 429); survives restarts
        _quota_until: dict = {k: float(v) for k, v in (l.split("|") for l in QUOTA_FILE.read_text().split()
                                                       if "|" in l)}
    except (OSError, ValueError):
        _quota_until = {}

    def _ask_gemini(self, query: str, on_delta=None) -> str:
        """Hedged requests: start the best model; if it is silent for HEDGE_DELAY s (overload, 503, slow),
        start the next one in parallel. The first model that streams text drives the display; the first
        complete answer wins. Failed/cut attempts are replaced by the next model."""
        import urllib.error
        models = self._gemini_models()
        results: queue.Queue = queue.Queue()
        lock = threading.Lock()
        leader = [None]
        stop = threading.Event()

        def worker(model):
            def cb(text):
                if stop.is_set():
                    return
                with lock:
                    if leader[0] is None:
                        leader[0] = model
                    if leader[0] == model and on_delta:
                        on_delta(text)
            try:
                ans = self._ask_openai_compat(CFG["gemini_url"], model, CFG["gemini_key"], query, cb,
                                              timeout=CFG["gemini_timeout"], effort=CFG["gemini_effort"])
                results.put((model, ans, None))
            except Exception as e:  # noqa: BLE001
                detail = ""
                if isinstance(e, urllib.error.HTTPError):
                    try:
                        detail = e.read().decode("utf-8", "replace")
                    except Exception:  # noqa: BLE001
                        pass
                with lock:
                    if leader[0] == model:
                        leader[0] = None
                results.put((model, None, (e, detail)))

        idx, running, last, retried = 0, 0, "", False
        deadline = time.time() + CFG["gemini_deadline"]

        def launch():
            nonlocal idx, running
            threading.Thread(target=worker, args=(models[idx],), daemon=True).start()
            idx += 1
            running += 1

        launch()
        while running and time.time() < deadline:
            try:
                model, ans, err = results.get(timeout=CFG["hedge_delay"])
            except queue.Empty:
                if idx < len(models) and running < 3 and leader[0] is None:
                    launch()  # nothing is streaming yet -> hedge with the next model
                continue
            running -= 1
            if err is None:
                stop.set()
                if model != models[0]:
                    self.log(f"Answered by {model} — using it first from now on")
                    try:
                        self.STICKY_FILE.write_text(f"{model}|{time.time():.0f}")
                    except OSError:
                        pass
                if on_delta:
                    on_delta(ans)  # make sure the winner's full text is what's displayed
                return ans
            e, detail = err
            code = getattr(e, "code", None)
            last = f"{model}: {f'HTTP {code}' if code else type(e).__name__} {e if isinstance(e, IncompleteStream) else ''}".strip()
            self.log(f"Gemini {last}")
            if code == 429:
                self._quota_until[model] = time.time() + 3600
                try:
                    self.QUOTA_FILE.write_text("\n".join(f"{k}|{v:.0f}" for k, v in self._quota_until.items()))
                except OSError:
                    pass
                self.log(f"Gemini {model}: free quota used up -> skipped for 1 hour")
            if code in (400, 401, 403) and "key" in detail.lower():
                self.log("Gemini: invalid API key")
                running = 0
                break
            if idx < len(models):
                launch()
            elif running == 0 and not retried and time.time() < deadline - 5:
                retried = True  # 503 spikes are short: one more round over models that aren't out of quota
                time.sleep(1.0)
                models += [m for m in self._gemini_models() if self._quota_until.get(m, 0) < time.time()]
                self.log("Gemini: all models busy, second round")
                if idx < len(models):
                    launch()
        stop.set()
        if on_delta:
            on_delta("Gemini недоступен, спрашиваю локальную модель…")
        try:
            return self._ask_local(query, on_delta)
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"Gemini недоступен ({last or 'timeout'}); локальная модель тоже: {e}") from None

    def _ask_openai_compat(self, base_url: str, model: str, key: str, query: str, on_delta=None,
                           timeout: float = 600, effort: str = "") -> str:
        import json, urllib.request
        payload = {"model": model, "stream": True, "temperature": 0.3,
                   "messages": [{"role": "system", "content": self.system_text(self._lang)},
                                {"role": "user", "content": query}]}
        if effort:
            payload["reasoning_effort"] = effort
        body = json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        req = urllib.request.Request(base_url.rstrip("/") + "/chat/completions", data=body, headers=headers)
        raw = []
        finish = None
        done = False
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for line in r:
                line = line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    done = True
                    break
                try:
                    choice = json.loads(data)["choices"][0]
                    delta = choice.get("delta", {}) or {}
                except (ValueError, KeyError, IndexError, TypeError):
                    self.log(f"Unparsed stream line: {data[:120]}")
                    continue
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
                if delta.get("content"):
                    raw.append(delta["content"])
                    if on_delta:
                        on_delta(self._strip_think("".join(raw)))
                elif delta.get("reasoning_content") and on_delta and not raw:
                    on_delta("…думаю…")
        self.last_finish = finish
        if not done and not finish:
            raise IncompleteStream(f"stream cut after {len(''.join(raw))} chars")
        if finish == "length":
            raw.append(" …")
        return self._strip_think("".join(raw))

    CONTEXT_FILE = Path(__file__).with_name("context.txt")

    @classmethod
    def user_context(cls) -> str:
        try:
            return cls.CONTEXT_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def system_text(self, lang: str | None = None) -> str:
        parts = [SYSTEM_INSTRUCTION]
        if lang in LANG_NAMES:
            parts.append(f"IMPORTANT: the question was asked in {LANG_NAMES[lang]}. "
                         f"Answer ONLY in {LANG_NAMES[lang]}, whatever language this instruction or the code is in.")
        uc = self.user_context()
        if uc:
            parts.append(f"<user_context>\n{uc}\n</user_context>\nУчитывай этот контекст в каждом ответе.")
        if self.context:
            parts.append(f"<project>\n{self.context}</project>")
        return "\n\n".join(parts)

    _lang = None

    @staticmethod
    def fix_caps(text: str) -> str:
        """Some lite models answer in ALL CAPS. Convert to sentence case, keep short acronyms (TCP, SQL)."""
        import re
        letters = [c for c in text if c.isalpha()]
        sentence_start = r"(^\s*|[.!?]\s+|\n\s*)([^\W\d_])"
        if len(letters) < 40 or sum(c.isupper() for c in letters) / len(letters) < 0.8:
            # all-lowercase answers: just capitalize sentence starts (keeps code like `divide` inside backticks)
            if letters and letters[0].islower():
                return re.sub(sentence_start, lambda m: m.group(1) + m.group(2).upper(), text)
            return text
        acr = {"TCP", "UDP", "IP", "SQL", "HTTP", "HTTPS", "TLS", "SSL", "API", "ORM", "JSON", "XML", "CPU", "GPU",
               "RAM", "OS", "URL", "DNS", "CSS", "HTML", "JS", "AWS", "ID", "UI", "UX", "SSH", "XSS", "CSRF", "JWT",
               "REST", "CRUD", "MD5", "SHA", "AES", "RSA", "CI", "CD", "VM", "PHP", "SDK", "CLI", "LAN", "VPN",
               "OOP", "GIL", "IO", "MVC", "DOM", "PR", "AI", "LLM", "SQLI", "OWASP", "NAT", "TTL"}
        def word(m):
            w = m.group(0)
            return w if w.upper() in acr else w.lower()
        out = re.sub(r"[^\W_]+", word, text)
        return re.sub(r"(^\s*|[.!?]\s+|\n\s*)([^\W\d_])", lambda m: m.group(1) + m.group(2).upper(), out)

    def ask(self, query: str, on_delta=None, lang: str | None = None) -> str:
        cb = (lambda t: on_delta(self.fix_caps(t))) if on_delta else None
        return self.fix_caps(self._ask_raw(query, cb, lang))

    def _ask_raw(self, query: str, on_delta=None, lang: str | None = None) -> str:
        self._lang = lang
        if self.backend == "gemini":
            return self._ask_gemini(query, on_delta)
        if self.backend != "claude":
            return self._ask_local(query, on_delta)
        uc = self.user_context()
        head = self.system_text(lang).split("<project>")[0]  # instruction + language + user context
        system = [{"type": "text", "text": head.strip()}]
        if self.context:
            system.append({"type": "text", "text": f"<project>\n{self.context}</project>",
                           "cache_control": {"type": "ephemeral"}})  # cache big context between queries
        out = []
        with self.client.messages.stream(model=CFG["model"], max_tokens=CFG["max_tokens"], system=system,
                                         messages=[{"role": "user", "content": query}]) as stream:
            for delta in stream.text_stream:
                out.append(delta)
                if on_delta:
                    on_delta("".join(out))
        return "".join(out)


# ----------------------------------------------------------------------------
# Monitors
# ----------------------------------------------------------------------------
def get_monitors() -> list[tuple[int, int, int, int]]:
    """[(x, y, w, h)], primary first."""
    try:
        import win32api
        mons = []
        for hmon, _, _ in win32api.EnumDisplayMonitors():
            info = win32api.GetMonitorInfo(hmon)
            l, t, r, b = info["Monitor"]
            mons.append(((info.get("Flags", 0) & 1) == 0, (l, t, r - l, b - t)))
        mons.sort(key=lambda m: m[0])  # primary (flag=1) first
        return [m[1] for m in mons]
    except Exception:  # noqa: BLE001
        pass
    try:
        from screeninfo import get_monitors as gm  # optional cross-platform
        ms = sorted(gm(), key=lambda m: not getattr(m, "is_primary", False))
        return [(m.x, m.y, m.width, m.height) for m in ms]
    except Exception:  # noqa: BLE001
        return []


# ----------------------------------------------------------------------------
# SecondMonitorDisplay
# ----------------------------------------------------------------------------
class SecondMonitorDisplay:
    BG, FG, DIM = "#101114", "#ffffff", "#8a8f98"

    def __init__(self, root):
        import tkinter as tk
        self.tk = tk
        self.root = root
        self.win = None

    @property
    def visible(self):
        return self.win is not None and self.win.winfo_exists()

    def show(self):
        if self.visible:
            return
        tk = self.tk
        mons = get_monitors()
        idx = CFG["monitor_index"]
        mx, my, mw, mh = mons[idx] if len(mons) > idx else (0, 0, self.root.winfo_screenwidth(),
                                                              self.root.winfo_screenheight())
        # normal movable/resizable window; last position is remembered in .display_geometry
        geo_file = Path(__file__).with_name(".display_geometry")
        try:
            geo = geo_file.read_text().strip()
        except OSError:
            geo = ""
        if not geo:
            w, h = (int(v) for v in CFG["display_size"].lower().split("x"))
            w, h = min(w, mw - 40), min(h, mh - 80)
            geo = f"{w}x{h}+{mx + (mw - w) // 2}+{my + (mh - h) // 2}"
        self._geo_file = geo_file
        self.win = tk.Toplevel(self.root)
        self.win.title("AudioFlow — ответ")
        self.win.configure(bg=self.BG)
        self.win.geometry(geo)
        self.win.minsize(320, 200)
        self.win.protocol("WM_DELETE_WINDOW", self.hide)
        self.q = tk.Label(self.win, text="", fg=self.DIM, bg=self.BG, anchor="w", justify="left",
                          font=("Segoe UI", max(12, CFG["font_size"] // 2)))
        self.q.pack(fill="x", padx=24, pady=(16, 6))
        self.txt = tk.Text(self.win, fg=self.FG, bg=self.BG, wrap="word", bd=0, highlightthickness=0,
                           font=("Segoe UI", CFG["font_size"]), insertbackground=self.BG)
        self.txt.pack(fill="both", expand=True, padx=24, pady=(0, 16))
        self.win.bind("<Configure>", lambda e: self.q.config(wraplength=max(200, self.win.winfo_width() - 48)))
        self.win.bind("<Escape>", lambda e: self.hide())

    def hide(self):
        if self.visible:
            try:
                self._geo_file.write_text(self.win.geometry())
            except OSError:
                pass
            self.win.destroy()
        self.win = None

    def toggle(self):
        self.hide() if self.visible else self.show()

    def set_query(self, text):
        if self.visible:
            self.q.config(text=f"› {text}")

    def set_answer(self, text):
        if self.visible:
            self.txt.config(state="normal")
            self.txt.delete("1.0", "end")
            self.txt.insert("1.0", text)
            self.txt.see("end")
            self.txt.config(state="disabled")


# ----------------------------------------------------------------------------
# GUI / main loop
# ----------------------------------------------------------------------------
class App:
    def __init__(self):
        import tkinter as tk
        from tkinter import ttk, scrolledtext
        self.tk = tk
        self.root = tk.Tk()
        self.root.title("AudioFlow")
        self.root.geometry("640x460")
        self.ui_q: queue.Queue = queue.Queue()
        self.stop_evt = threading.Event()
        self.worker = None

        top = ttk.Frame(self.root, padding=10)
        top.pack(fill="x")
        self.btn = ttk.Button(top, text="▶ Start  (Ctrl+Shift+Q)", command=self.toggle_listen)
        self.btn.pack(side="left")
        ttk.Button(top, text="⏎ Ответить сейчас (Ctrl+Shift+E)", command=self.answer_now).pack(side="left", padx=6)
        ttk.Button(top, text="Display (Ctrl+Shift+W)", command=self.toggle_display).pack(side="left")
        ttk.Button(top, text="Reload workspace", command=self.reload_ws).pack(side="left")
        ttk.Button(top, text="Gemini key", command=self.set_gemini_key).pack(side="left", padx=6)
        ttk.Button(top, text="Контекст", command=self.edit_context).pack(side="left")
        self.status = tk.StringVar(value="Idle")
        ttk.Label(self.root, textvariable=self.status, padding=(10, 0)).pack(anchor="w")
        ttk.Label(self.root, text="Current text:", padding=(10, 6, 10, 0)).pack(anchor="w")
        self.cur = tk.StringVar(value="—")
        ttk.Label(self.root, textvariable=self.cur, wraplength=600, padding=(10, 0),
                  font=("Segoe UI", 12, "bold")).pack(anchor="w")
        self.logbox = scrolledtext.ScrolledText(self.root, height=14, font=("Consolas", 9))
        self.logbox.pack(fill="both", expand=True, padx=10, pady=10)

        self._fix_clipboard_keys()
        self.display = SecondMonitorDisplay(self.root)
        self.ai = None
        try:
            self.ai = AIProcessor(log=self.log)
        except Exception as e:  # noqa: BLE001
            self.log(f"AI disabled: {e}")
        self.stt = SpeechToText()
        self._bind_hotkeys()
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.root.after(50, self._pump)

    def _fix_clipboard_keys(self):
        """Ctrl+V/C/X/A by physical key (Windows keycodes), so they work with Russian/Latvian layout too."""
        events = {86: "<<Paste>>", 67: "<<Copy>>", 88: "<<Cut>>", 65: "<<SelectAll>>"}
        latin = {"v", "c", "x", "a", "V", "C", "X", "A"}

        def handler(e):
            if e.keysym in latin:  # English layout: Tk already handles it
                return None
            ev = events.get(e.keycode)
            if ev:
                e.widget.event_generate(ev)
                return "break"
            return None

        for cls in ("Entry", "TEntry", "Text"):
            self.root.bind_class(cls, "<Control-KeyPress>", handler, add="+")

    # thread-safe UI ----------------------------------------------------------
    def log(self, msg):
        line = f"{time.strftime('%H:%M:%S')}  {msg}"
        self.ui_q.put(("log", line))
        try:
            with open(Path(__file__).with_name("audioflow.log"), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _pump(self):
        try:
            while True:
                kind, val = self.ui_q.get_nowait()
                if kind == "log":
                    self.logbox.insert("end", val + "\n")
                    self.logbox.see("end")
                elif kind == "status":
                    self.status.set(val)
                elif kind == "cur":
                    self.cur.set(val)
                    self.display.set_query(val)
                elif kind == "answer":
                    self.display.set_answer(val)
                elif kind == "call":
                    val()
        except queue.Empty:
            pass
        self.root.after(50, self._pump)

    def _bind_hotkeys(self):
        try:
            import keyboard  # global hotkeys (work when window is not focused)
            actions = {16: self.toggle_listen, 17: self.toggle_display, 18: self.answer_now}  # physical Q/W/E
            last = [0.0]

            def on_key(ev):
                act = actions.get(ev.scan_code)
                if act and keyboard.is_pressed("ctrl") and keyboard.is_pressed("shift") \
                        and time.time() - last[0] > 0.4:  # debounce key auto-repeat
                    last[0] = time.time()
                    self.ui_q.put(("call", act))

            keyboard.on_press(on_key)
            self.log("Global hotkeys active (Ctrl+Shift+Q / W / E, any keyboard layout)")
        except Exception as e:  # noqa: BLE001
            self.root.bind_all("<Control-Shift-Q>", lambda e: self.toggle_listen())
            self.root.bind_all("<Control-Shift-W>", lambda e: self.toggle_display())
            self.root.bind_all("<Control-Shift-E>", lambda e: self.answer_now())
            self.log(f"Global hotkeys unavailable ({e}); hotkeys work only while window is focused")

    # actions -----------------------------------------------------------------
    _cap = None

    def answer_now(self):
        if self._cap is not None:
            self._cap.send_now()

    def toggle_display(self):
        self.display.toggle()

    def set_gemini_key(self):
        tk = self.tk
        dlg = tk.Toplevel(self.root)
        dlg.title("Gemini API key")
        dlg.transient(self.root)
        dlg.resizable(False, False)
        tk.Label(dlg, text="Вставь ключ из aistudio.google.com/apikey\n(сохранится в .env рядом со скриптом)",
                 justify="left").pack(padx=14, pady=(12, 6), anchor="w")
        var = tk.StringVar()
        ent = tk.Entry(dlg, textvariable=var, width=60)
        ent.pack(padx=14, fill="x")
        ent.focus_set()

        def paste_clipboard():
            try:
                var.set(self.root.clipboard_get().strip())
            except tk.TclError:
                pass

        def save(_e=None):
            key = var.get().strip()
            dlg.destroy()
            if key:
                self._save_gemini_key(key)

        row = tk.Frame(dlg)
        row.pack(padx=14, pady=12, fill="x")
        tk.Button(row, text="📋 Вставить из буфера", command=paste_clipboard).pack(side="left")
        tk.Button(row, text="Сохранить", command=save).pack(side="right")
        tk.Button(row, text="Отмена", command=dlg.destroy).pack(side="right", padx=6)
        dlg.bind("<Return>", save)
        dlg.bind("<Escape>", lambda e: dlg.destroy())

    def edit_context(self):
        tk = self.tk
        dlg = tk.Toplevel(self.root)
        dlg.title("Контекст для ИИ (добавляется к каждому вопросу)")
        dlg.geometry("620x420")
        tk.Label(dlg, justify="left", anchor="w", text=(
            "Кто ты, что за ситуация, как отвечать. Например:\n"
            "«Я junior Python-разработчик. Отвечай коротко, 2-4 предложения, с примером кода если нужно.»"
        )).pack(fill="x", padx=12, pady=(10, 4))
        txt = tk.Text(dlg, wrap="word", font=("Segoe UI", 11), undo=True)
        txt.pack(fill="both", expand=True, padx=12)
        txt.insert("1.0", AIProcessor.user_context())
        txt.focus_set()

        def paste():
            try:
                txt.insert("insert", self.root.clipboard_get())
            except tk.TclError:
                pass

        def save():
            AIProcessor.CONTEXT_FILE.write_text(txt.get("1.0", "end").strip() + "\n", encoding="utf-8")
            self.log(f"Context saved ({len(txt.get('1.0', 'end').strip())} chars) — used from the next question")
            dlg.destroy()

        row = tk.Frame(dlg)
        row.pack(fill="x", padx=12, pady=10)
        tk.Button(row, text="📋 Вставить из буфера", command=paste).pack(side="left")
        tk.Button(row, text="Очистить", command=lambda: txt.delete("1.0", "end")).pack(side="left", padx=6)
        tk.Button(row, text="Сохранить", command=save).pack(side="right")
        tk.Button(row, text="Отмена", command=dlg.destroy).pack(side="right", padx=6)

    def _save_gemini_key(self, key: str):
        env = Path(__file__).with_name(".env")
        lines = env.read_text(encoding="utf-8").splitlines() if env.exists() else []
        lines = [l for l in lines if not l.startswith("GEMINI_API_KEY=")] + [f"GEMINI_API_KEY={key}"]
        env.write_text("\n".join(lines) + "\n", encoding="utf-8")
        CFG["gemini_key"] = key
        self.log("Gemini key saved to .env")
        try:
            self.ai = AIProcessor(log=self.log)
        except Exception as e:  # noqa: BLE001
            self.log(f"AI init failed: {e}")

    def reload_ws(self):
        if self.ai:
            threading.Thread(target=self.ai.reload_workspace, daemon=True).start()

    def toggle_listen(self):
        if self.worker and self.worker.is_alive():
            self.stop_evt.set()
            self.btn.config(text="▶ Start  (Ctrl+Shift+Q)")
            self.ui_q.put(("status", "Stopping…"))
        else:
            self.stop_evt.clear()
            self.worker = threading.Thread(target=self._loop, daemon=True)
            self.worker.start()
            self.btn.config(text="■ Stop  (Ctrl+Shift+Q)")
            if not self.display.visible:
                self.display.show()

    def _loop(self):
        """Capture thread: keeps listening; phrases go to a queue processed by _process (never misses a question)."""
        cap = AudioCapture(log=self.log)
        self._cap = cap
        try:
            cap.open()
        except Exception as e:  # noqa: BLE001
            self.log(f"ERROR: {e}")
            self.ui_q.put(("status", "Audio error"))
            self.ui_q.put(("call", lambda: self.btn.config(text="▶ Start  (Ctrl+Shift+Q)")))
            return
        phrases: queue.Queue = queue.Queue()
        proc = threading.Thread(target=self._process, args=(phrases,), daemon=True)
        proc.start()
        try:
            while not self.stop_evt.is_set():
                if phrases.empty() and not self._busy:
                    self.ui_q.put(("status", f"🎙 Listening ({cap.mode})…"))
                audio = cap.listen(self.stop_evt)
                if audio is not None and not self.stop_evt.is_set():
                    phrases.put(audio)
        except Exception as e:  # noqa: BLE001
            self.log(f"Capture error: {e}")
        finally:
            phrases.put(None)
            cap.close()
            self.ui_q.put(("status", "Idle"))

    _busy = False

    def _process(self, phrases: "queue.Queue"):
        while True:
            audio = phrases.get()
            if audio is None:
                return
            self._busy = True
            try:
                self.ui_q.put(("status", "Recognizing…"))
                text, lang = self.stt.recognize(audio)
                if self.stt.errors and not text:
                    self.log(f"Speech recognition error (internet?): {self.stt.errors[0]}")
                    self.ui_q.put(("answer", "Ошибка распознавания речи — проверь интернет"))
                    continue
                if not text:
                    self.log("Nothing recognized")
                    continue
                if len(text.split()) < CFG["min_words"]:
                    self.log(f"Ignored short phrase: {text!r}")
                    continue
                self.log(f"[{lang}] {text}")
                self.ui_q.put(("cur", text))
                self.ui_q.put(("answer", "…"))
                if not self.ai:
                    self.ui_q.put(("answer", "ИИ не настроен: нажми «Gemini key» или включи LM Studio"))
                    continue
                self.ui_q.put(("status", "Asking AI…"))
                t0 = time.time()
                try:
                    ans = self.ai.ask(text, on_delta=lambda s: self.ui_q.put(("answer", s)), lang=lang)
                    self.log(f"Answer ({time.time() - t0:.1f}s, {len(ans)} chars): {' '.join(ans.split())[:800]}")
                except Exception as e:  # noqa: BLE001
                    self.log(f"AI error: {e}")
                    self.ui_q.put(("answer", f"Ошибка: {e}"))
            except Exception as e:  # noqa: BLE001
                self.log(f"Processing error: {e}")
            finally:
                self._busy = False
                if phrases.empty() and not self.stop_evt.is_set():
                    self.ui_q.put(("status", "🎙 Listening…"))

    def quit(self):
        self.stop_evt.set()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


# ----------------------------------------------------------------------------
# Self-test (no mic / GUI needed)
# ----------------------------------------------------------------------------
def selftest(call_api: bool) -> int:
    ok = True
    print("== AudioFlow self-test ==")
    print("Python", sys.version.split()[0], "|", sys.platform)
    for mod, pkg in {**REQUIRED, **OPTIONAL, "tkinter": "tkinter"}.items():
        print(f"  {'OK ' if importlib.util.find_spec(mod) else '-- '} {pkg}")
    ctx, n = AIProcessor.collect_workspace(Path(CFG["workspace"]), CFG["max_context_chars"])
    print(f"Workspace {CFG['workspace']}: {n} files, {len(ctx):,} chars")
    t, l = SpeechToText.pick_best([("ru-RU", "как работает функция", 0.8),
                                   ("en-US", "kak rabotaet funktsiya", 0.85), ("lv-LV", "", 0)])
    print(f"Language pick test: {l} -> {t}")
    ok &= l == "ru-RU"
    t2, l2 = SpeechToText.pick_best([("ru-RU", "Project", 0.87), ("en-US", "how does the add function work", 0.4),
                                     ("lv-LV", "heurdejasprojekt", 0.0)])
    print(f"Language pick test 2: {l2} -> {t2}")
    ok &= l2 == "en-US"
    t3, l3 = SpeechToText.pick_best([("ru-RU", "", 0), ("en-US", "why is pythons global interpreter lock a problem", 0.62),
                                     ("lv-LV", "wiesones global interpreter problem for cpu", 0.9)])
    t4, l4 = SpeechToText.pick_best([("ru-RU", "кас ир рекурсия", 0.5), ("en-US", "cars ear recursion", 0.5),
                                     ("lv-LV", "kas ir rekursija programmēšanā", 0.8)])
    t5, l5 = SpeechToText.pick_best([("ru-RU", "кадры 245 удп протоколы", 0.55), ("en-US", "", 0),
                                     ("lv-LV", "kāda ir atšķirība starp tcp un udp protokoliem", 0.0)])
    print(f"Language pick test 3/4/5: {l3} / {l4} / {l5}")
    ok &= l5 == "lv-LV"
    ok &= l3 == "en-US" and l4 == "lv-LV"
    data = sr.AudioData(b"\x00\x00" * 16000, 16000, 2)
    print(f"AudioData build: {len(data.get_wav_data())} bytes wav")
    print("Monitors:", get_monitors() or "none detected (fallback window mode)")
    if call_api:
        try:
            ans = AIProcessor(log=print).ask("Кратко: что делает этот проект?")
            print("AI answer:", ans[:400])
        except Exception as e:  # noqa: BLE001
            print("AI call failed:", e)
            ok = False
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="AudioFlow")
    ap.add_argument("--selftest", action="store_true", help="check deps/workspace/logic without audio+GUI")
    ap.add_argument("--api", action="store_true", help="with --selftest: also make a real AI call (Claude or local)")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(selftest(args.api))
    import socket
    _lock = socket.socket()
    try:
        _lock.bind(("127.0.0.1", 47613))  # single instance: a 2nd copy would double-toggle hotkeys
    except OSError:
        sys.exit("[AudioFlow] already running")
    App().run()
