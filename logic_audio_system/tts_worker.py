import os
import sys
import json
import queue
import threading
import time

# Cap threads to prevent CPU spikes affecting game performance
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

try:
    import psutil
    psutil.Process().nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
except Exception:
    pass

import numpy as np
import sounddevice as sd
import ptts

ptts.set_num_threads(1)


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

    norm_factor = syn_hop / (win_size / 2)
    return (out[:out_len] * norm_factor).astype(np.float32)


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main():
    model = os.environ.get(
        "LOGIC_TTS_MODEL",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logic_voices", "spencer"),
    )
    voice = os.environ.get("LOGIC_TTS_VOICE", "Spencer")
    quant = os.environ.get("LOGIC_TTS_QUANT", "q8")
    sample_rate = int(os.environ.get("LOGIC_TTS_SAMPLE_RATE", "24000"))
    idle_sec = float(os.environ.get("LOGIC_TTS_IDLE_SEC", "25.0"))

    cmd_queue = queue.Queue()
    stop_event = threading.Event()
    state_lock = threading.Lock()
    stop_seq = 0
    eof_reached = threading.Event()

    def stdin_reader():
        nonlocal stop_seq
        try:
            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                cmd = msg.get("cmd")
                if cmd == "stop":
                    seq = int(msg.get("seq", 0))
                    with state_lock:
                        if seq > stop_seq:
                            stop_seq = seq
                    stop_event.set()
                    try:
                        sd.stop()
                    except Exception:
                        pass
                    cmd_queue.put(msg)
                elif cmd == "quit":
                    eof_reached.set()
                    cmd_queue.put(msg)
                    break
                else:
                    cmd_queue.put(msg)
        finally:
            eof_reached.set()
            cmd_queue.put({"cmd": "quit"})

    reader_t = threading.Thread(target=stdin_reader, daemon=True)
    reader_t.start()

    tts_engine = None
    emit({"event": "ready"})

    while True:
        try:
            timeout = idle_sec if idle_sec > 0 else None
            msg = cmd_queue.get(timeout=timeout)
        except queue.Empty:
            # Idle timeout reached — exit to return all native RAM to OS
            emit({"event": "idle_exit"})
            break

        cmd = msg.get("cmd")
        if cmd == "quit":
            break
        if cmd == "stop":
            emit({"event": "stopped", "seq": int(msg.get("seq", 0))})
            continue
        if cmd == "ping":
            emit({"event": "pong"})
            continue
        if cmd != "speak":
            continue

        seq = int(msg.get("seq", 0))
        text = msg.get("text", "")
        speed = float(msg.get("speed", 1.0))
        cur_voice = msg.get("voice", voice)
        if "idle_sec" in msg:
            idle_sec = float(msg["idle_sec"])

        with state_lock:
            cur_stop_seq = stop_seq
        if seq <= cur_stop_seq or not text.strip():
            emit({"event": "interrupted", "seq": seq})
            continue

        stop_event.clear()

        if tts_engine is None:
            tts_engine = ptts.TTS(model, lang="en", quant=quant, voice_catalog=model)

        with state_lock:
            cur_stop_seq = stop_seq
        if seq <= cur_stop_seq or stop_event.is_set():
            emit({"event": "interrupted", "seq": seq})
            continue

        emit({"event": "start", "seq": seq})
        was_interrupted = False

        try:
            with sd.OutputStream(samplerate=sample_rate, channels=1, dtype="float32") as stream:
                for chunk in tts_engine.stream(text, voice=cur_voice):
                    with state_lock:
                        cur_stop_seq = stop_seq
                    if stop_event.is_set() or seq <= cur_stop_seq or eof_reached.is_set():
                        was_interrupted = True
                        break
                    arr = np.asarray(chunk, dtype=np.float32)
                    if speed != 1.0:
                        arr = time_stretch(arr, speed)
                    if len(arr) > 0:
                        stream.write(arr.reshape(-1, 1))
        except Exception as e:
            emit({"event": "error", "seq": seq, "error": str(e)})

        if was_interrupted or stop_event.is_set():
            emit({"event": "interrupted", "seq": seq})
        else:
            emit({"event": "done", "seq": seq})

    tts_engine = None


if __name__ == "__main__":
    main()
