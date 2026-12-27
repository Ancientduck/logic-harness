import os
import sys
import json
import subprocess
import threading
import queue
import time
import re
import atexit

MODEL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logic_voices", "spencer")
VOICE = "Spencer"
VOICE_CATALOG = MODEL
#QUANT = "q4_0"
QUANT = "q8"
SAMPLE_RATE = 24000
VOICE_SPEED = 1.0  # Speed multiplier: 1.0 default, 1.2 is 20% faster (pitch preserved)

IDLE_UNLOAD_SEC = 25.0

_WORKER_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tts_worker.py")
_proc_lock = threading.RLock()
_tts_proc = None
_proc_events = queue.Queue()
_tts_seq = 0
_stop_sent_seq = 0

speak_queue = queue.Queue()
overlay_queue = queue.Queue()

interrupted = False
LAST_SPOKEN = ""
enable_overlay = False
overlay_instance = None
root = None
gui_thread_started = False

gui_command_queue = queue.Queue()


def time_stretch(audio_arr, rate):
    """Time-stretch without altering pitch (OLA method)."""
    if rate == 1.0 or len(audio_arr) == 0:
        return audio_arr
    import numpy as np
    win_size = 1024
    syn_hop = 256
    ana_hop = int(syn_hop * rate)
    out_len = int(len(audio_arr) / rate)
    out = np.zeros(out_len + win_size, dtype=np.float32)
    win = np.hanning(win_size).astype(np.float32)

    in_pos = 0
    out_pos = 0
    while in_pos + win_size <= len(audio_arr) and out_pos + win_size <= len(out):
        out[out_pos : out_pos + win_size] += audio_arr[in_pos : in_pos + win_size] * win
        out_pos += syn_hop
        in_pos += ana_hop

    norm_factor = syn_hop / (win_size / 2)
    return (out[:out_len] * norm_factor).astype(np.float32)


def _proc_stdout_reader(proc, ev_q):
    try:
        for raw in proc.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
                ev_q.put(ev)
            except Exception:
                pass
    except Exception:
        pass
    finally:
        ev_q.put({"event": "proc_eof", "pid": proc.pid})


def _shutdown_tts_proc():
    global _tts_proc
    with _proc_lock:
        proc = _tts_proc
        _tts_proc = None
    if proc is not None and proc.poll() is None:
        try:
            proc.stdin.write('{"cmd":"quit"}\n')
            proc.stdin.flush()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass


atexit.register(_shutdown_tts_proc)


def _ensure_tts_proc():
    global _tts_proc, _proc_events
    with _proc_lock:
        if _tts_proc is not None and _tts_proc.poll() is None:
            return _tts_proc

        # Drain stale events from previous worker
        _proc_events = queue.Queue()

        env = os.environ.copy()
        env["LOGIC_TTS_MODEL"] = MODEL
        env["LOGIC_TTS_VOICE"] = VOICE
        env["LOGIC_TTS_QUANT"] = QUANT
        env["LOGIC_TTS_SAMPLE_RATE"] = str(SAMPLE_RATE)
        env["LOGIC_TTS_IDLE_SEC"] = str(IDLE_UNLOAD_SEC)
        env["PYTHONUNBUFFERED"] = "1"

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.Popen(
            [sys.executable, "-u", _WORKER_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=creationflags,
        )
        _tts_proc = proc
        t = threading.Thread(target=_proc_stdout_reader, args=(proc, _proc_events), daemon=True)
        t.start()
        return proc


def _send_cmd(obj):
    with _proc_lock:
        proc = _tts_proc
        if proc is None or proc.poll() is not None:
            return False
        try:
            proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
            proc.stdin.flush()
            return True
        except Exception:
            return False


def _send_stop_to_proc(seq):
    global _stop_sent_seq
    with _proc_lock:
        if seq > _stop_sent_seq:
            _stop_sent_seq = seq
        _send_cmd({"cmd": "stop", "seq": seq})


def is_tts_worker_alive():
    with _proc_lock:
        return _tts_proc is not None and _tts_proc.poll() is None


def generate_audio(text):
    """On-demand offline synthesis helper (lazy-loads ptts/numpy only if called directly)."""
    import numpy as np
    import ptts
    ptts.set_num_threads(1)
    chunks = []
    engine = ptts.TTS(MODEL, lang="en", quant=QUANT, voice_catalog=VOICE_CATALOG)
    try:
        for chunk in engine.stream(text, voice=VOICE):
            arr = np.asarray(chunk, dtype=np.float32)
            chunks.append(arr)
        if chunks:
            full = np.concatenate(chunks)
            if VOICE_SPEED != 1.0:
                full = time_stretch(full, VOICE_SPEED)
            return full
    except Exception as e:
        print(f"[TTS Error] {e}")
    finally:
        del engine
    return np.array([], dtype=np.float32)


def sanitize_for_tts(text):
    if not text:
        return ""
    # Strip markdown formatting characters
    text = re.sub(r'[*_`#~]+', '', text)
    # URLs: keep only the domain name (strip scheme, www., and path/query)
    def _clean_url(match):
        url = match.group(0)
        m = re.match(r'(?:https?://)?(?:www\.)?([^/\s:?#]+)', url, re.IGNORECASE)
        return m.group(1) if m else ""
    text = re.sub(r'https?://\S+|www\.\S+', _clean_url, text, flags=re.IGNORECASE)
    # Windows & Unix file paths: keep only the last folder or filename
    def _clean_path(match):
        p = match.group(0).rstrip('\\/.,;:')
        parts = [seg for seg in re.split(r'[\\/]+', p) if seg]
        if not parts:
            return ""
        tail = parts[-1]
        return tail.replace('_', ' ')
    text = re.sub(r"""[A-Za-z]:\\[^\s"'<>|]*""", _clean_path, text)
    text = re.sub(r'(?<![A-Za-z0-9:])/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+', _clean_path, text)
    # Keep only ASCII printable characters + newlines (drops Bangla, emojis, weird Unicode)
    text = re.sub(r'[^\x20-\x7E\n]', ' ', text)
    # Clean up underscores in remaining identifiers/filenames
    text = text.replace('_', ' ')
    # Collapse extra spaces and blank lines
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\s+([.,!?;:])', r'\1', text)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def split_sentences(text):
    return [
        s.strip()
        for s in re.findall(r'[^.!?\n]+[.!?\n]+', text, re.DOTALL)
        if s.strip()
    ]


def split_tts_chunks(text, sentences_per_chunk=3):
    paragraphs = [p.strip() for p in re.split(r'\n\s*\n+', text) if p.strip()]
    chunks = []

    for paragraph in paragraphs:
        sentences = split_sentences(paragraph)

        if not sentences:
            if paragraph:
                chunks.append(paragraph)
            continue

        remainder = paragraph
        consumed = 0

        for sentence in sentences:
            index = remainder.find(sentence, consumed)
            if index >= 0:
                consumed = index + len(sentence)

        if consumed < len(paragraph):
            trailing = paragraph[consumed:].strip()
            if trailing:
                sentences.append(trailing)

        for i in range(0, len(sentences), sentences_per_chunk):
            chunk = " ".join(sentences[i:i + sentences_per_chunk]).strip()
            if chunk:
                chunks.append(chunk)

    if not chunks and text.strip():
        chunks = [text.strip()]

    return chunks


def _gui_thread():
    global root, overlay_instance
    import tkinter as tk
    from logic_audio_system.speech_overlay import LOGICOverlay

    root = tk.Tk()
    root.withdraw()

    def process():
        global overlay_instance

        try:
            while True:
                cmd = gui_command_queue.get_nowait()
                action = cmd[0]

                if action == "text":
                    text = cmd[1]

                    if overlay_instance is None or not overlay_instance.winfo_exists():
                        overlay_instance = LOGICOverlay(root, text=text)
                    else:
                        overlay_instance.update_text(text)

                elif action == "wake":
                    if overlay_instance and overlay_instance.winfo_exists():
                        if hasattr(overlay_instance, "wake"):
                            overlay_instance.wake()
                        elif hasattr(overlay_instance, "_wake"):
                            overlay_instance._wake()

                elif action == "sleep":
                    if overlay_instance and overlay_instance.winfo_exists():
                        if hasattr(overlay_instance, "mark_speech_finished"):
                            overlay_instance.mark_speech_finished()
                        elif hasattr(overlay_instance, "set_idle"):
                            overlay_instance.set_idle()

        except queue.Empty:
            pass
        except Exception:
            overlay_instance = None

        root.after(40, process)

    process()
    root.mainloop()


def _ensure_gui():
    global gui_thread_started

    if not gui_thread_started:
        t = threading.Thread(target=_gui_thread, daemon=True)
        t.start()
        gui_thread_started = True

        while root is None:
            time.sleep(0.01)


def launch_overlay(text):
    if not enable_overlay:
        return

    _ensure_gui()
    gui_command_queue.put(("text", text))


def signal_speech_start():
    if not enable_overlay:
        return

    _ensure_gui()
    gui_command_queue.put(("wake",))


def signal_speech_end():
    if not enable_overlay:
        return

    _ensure_gui()
    gui_command_queue.put(("sleep",))


def _speak_chunk_via_subprocess(text):
    global _tts_seq, _tts_proc
    for attempt in range(2):
        proc = _ensure_tts_proc()
        ev_q = _proc_events
        with _proc_lock:
            _tts_seq += 1
            seq = _tts_seq
            cmd = {
                "cmd": "speak",
                "seq": seq,
                "text": text,
                "voice": VOICE,
                "speed": VOICE_SPEED,
                "idle_sec": IDLE_UNLOAD_SEC,
            }
            ok = _send_cmd(cmd)
        if not ok:
            with _proc_lock:
                _tts_proc = None
            continue

        stop_forwarded = False
        while True:
            if interrupted and not stop_forwarded:
                _send_stop_to_proc(seq)
                stop_forwarded = True
            try:
                ev = ev_q.get(timeout=0.05)
            except queue.Empty:
                if proc.poll() is not None:
                    break
                continue

            etype = ev.get("event")
            if etype in ("proc_eof", "idle_exit"):
                with _proc_lock:
                    if _tts_proc is proc:
                        _tts_proc = None
                break
            if ev.get("seq") == seq and etype in ("done", "interrupted", "error"):
                if etype == "error":
                    print(f"[TTS Stream Error] {ev.get('error')}")
                return
        if attempt == 0 and not interrupted:
            continue
        return


def speak_worker():
    global interrupted

    while True:
        text = speak_queue.get()

        if text is None:
            speak_queue.task_done()
            break

        interrupted = False

        if enable_overlay:
            launch_overlay(text)

        signal_speech_start()

        try:
            _speak_chunk_via_subprocess(text)
        except Exception as e:
            print(f"[TTS Stream Error] {e}")

        speak_queue.task_done()

        if interrupted:
            signal_speech_end()
            with speak_queue.mutex:
                speak_queue.queue.clear()
            continue

        if speak_queue.empty():
            signal_speech_end()


def stop_voice():
    global interrupted, _tts_seq

    interrupted = True
    with _proc_lock:
        _tts_seq += 1
        seq = _tts_seq
    _send_stop_to_proc(seq)
    signal_speech_end()

    with speak_queue.mutex:
        speak_queue.queue.clear()


def speak_async(text):
    if not text.strip():
        return

    global interrupted, LAST_SPOKEN
    LAST_SPOKEN = text or ""

    interrupted = False

    clean_text = sanitize_for_tts(text)
    if not clean_text:
        return
    chunks = split_tts_chunks(clean_text)

    for chunk in chunks:
        speak_queue.put(chunk)


def speak_stream(text):
    global interrupted, LAST_SPOKEN
    LAST_SPOKEN = text or ""

    if not text.strip():
        return

    interrupted = False

    clean_text = sanitize_for_tts(text)
    if not clean_text:
        return
    chunks = split_tts_chunks(clean_text)

    if not chunks:
        chunks = [clean_text]

    num_chunks = len(chunks)

    for i, chunk in enumerate(chunks):
        if interrupted:
            break

        if enable_overlay:
            launch_overlay(chunk)

        signal_speech_start()
        _speak_chunk_via_subprocess(chunk)

        if i == num_chunks - 1:
            signal_speech_end()

    if interrupted:
        signal_speech_end()

        with speak_queue.mutex:
            speak_queue.queue.clear()


speak_thread = threading.Thread(target=speak_worker, daemon=True)
speak_thread.start()


if __name__ == "__main__":
    import psutil
    p = psutil.Process()
    mem_before = p.memory_info().rss / 1024 / 1024
    start_time = time.time()

    print("[Benchmark] Starting TTS test...")
    enable_overlay = True

    test_sentence = (
        "System operational. Voice streaming is now online. "
        "Frame-by-frame audio output reduces first-word latency to around one hundred twenty-five milliseconds. "
        "CPU load is spread evenly across playback instead of spiking up front. "
        "All diagnostic checks are complete and ready for use."
    )
    speak_async(test_sentence)
    speak_queue.join()
    elapsed = time.time() - start_time
    mem_after = p.memory_info().rss / 1024 / 1024
    print(f"[Benchmark Stats] Time taken: {elapsed:.2f}s | Main RAM: {mem_after:.2f} MB (Delta: {mem_after - mem_before:+.2f} MB)")
