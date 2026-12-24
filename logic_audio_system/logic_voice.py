import psutil
psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
import os
# Cap threads to prevent CPU spikes affecting game performance
os.environ["OMP_NUM_THREADS"] = "2"
os.environ["MKL_NUM_THREADS"] = "2"
os.environ["OPENBLAS_NUM_THREADS"] = "2"

import threading
import sounddevice as sd
import numpy as np
import queue
import time
import re
import tkinter as tk
import ptts
ptts.set_num_threads(1)
from logic_audio_system.speech_overlay import LOGICOverlay

MODEL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logic_voices", "spencer")
VOICE = "Spencer"
VOICE_CATALOG = MODEL
#QUANT = "q4_0"
QUANT = "q8"
SAMPLE_RATE = 24000
VOICE_SPEED = 1.0  # Speed multiplier: 1.0 default, 1.2 is 20% faster (pitch preserved)

def time_stretch(audio_arr, rate):
    """Time-stretch without altering pitch (OLA method)."""
    if rate == 1.0 or len(audio_arr) == 0:
        return audio_arr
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

    # Normalize gain change from overlap-add
    norm_factor = syn_hop / (win_size / 2)
    return (out[:out_len] * norm_factor).astype(np.float32)

tts_engine = ptts.TTS(MODEL, lang="en", quant=QUANT, voice_catalog=VOICE_CATALOG)

speak_queue = queue.Queue()
overlay_queue = queue.Queue()

interrupted = False
LAST_SPOKEN = ""
enable_overlay = False
overlay_instance = None
root = None
gui_thread_started = False

gui_command_queue = queue.Queue()


def generate_audio(text):
    chunks = []
    try:
        for chunk in tts_engine.stream(text, voice=VOICE):
            arr = np.asarray(chunk)
            if arr.dtype != np.float32:
                arr = arr.astype(np.float32)
            chunks.append(arr)
        if chunks:
            full = np.concatenate(chunks)
            if VOICE_SPEED != 1.0:
                full = time_stretch(full, VOICE_SPEED)
            return full
    except Exception as e:
        print(f"[TTS Error] {e}")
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
            with sd.OutputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32") as stream:
                for chunk in tts_engine.stream(text, voice=VOICE):
                    if interrupted:
                        break
                    arr = np.asarray(chunk, dtype=np.float32)
                    if VOICE_SPEED != 1.0:
                        arr = time_stretch(arr, VOICE_SPEED)
                    if len(arr) > 0:
                        stream.write(arr.reshape(-1, 1))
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
    global interrupted

    interrupted = True
    sd.stop()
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

        audio = generate_audio(chunk)
        if len(audio) == 0:
            continue

        if enable_overlay:
            launch_overlay(chunk)

        signal_speech_start()

        sd.play(audio, SAMPLE_RATE)
        sd.wait()

        if i == num_chunks - 1:
            signal_speech_end()

    if interrupted:
        signal_speech_end()

        with speak_queue.mutex:
            speak_queue.queue.clear()


speak_thread = threading.Thread(target=speak_worker, daemon=True)
speak_thread.start()


if __name__ == "__main__":
    p = psutil.Process()
    mem_before = p.memory_info().rss / 1024 / 1024
    cpu_before = p.cpu_percent(interval=None)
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
    print(f"[Benchmark Stats] Time taken: {elapsed:.2f}s | RAM used: {mem_after:.2f} MB (Delta: {mem_after - mem_before:+.2f} MB) | CPU usage: {p.cpu_percent(interval=None):.1f}%")
