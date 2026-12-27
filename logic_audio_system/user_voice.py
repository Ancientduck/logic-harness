import webrtcvad
import collections
import sounddevice as sd
import numpy as np
import io
import wave
import time
import os
from dotenv import load_dotenv
load_dotenv()
import requests

from logic_audio_system import logic_voice   # your existing module

# ============================================================
# CONFIG  (tuned for better accuracy)
# ============================================================

SAMPLE_RATE          = 16000
FRAME_DURATION_MS    = 30
FRAME_SAMPLES        = SAMPLE_RATE * FRAME_DURATION_MS // 1000

VAD_AGGRESSIVENESS   = 2          # 1–3. 2 is usually the sweet spot

START_TIMEOUT_SEC    = 12
MAX_SPEECH_SEC       = 45

# How much continuous speech is required to start recording
START_SPEECH_MS      = 120        # slightly longer → fewer false starts

# How much silence ends the utterance (humans pause)
END_SILENCE_MS       = 700

PRE_ROLL_MS          = 400
MIN_SPEECH_MS        = 300

# Adaptive energy
NOISE_MULTIPLIER     = 2.2
MIN_RMS              = 35.0

# Optional debug
SAVE_TEST_AUDIO      = False
TEST_AUDIO_FILE      = "vad_test.wav"


# ============================================================
# GROQ  (never hard-code keys)
# ============================================================

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
if not GROQ_API_KEY:
    raise RuntimeError("Set GROQ_API_KEY environment variable")

GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
_http_session = requests.Session()
_http_session.headers.update({"Authorization": f"Bearer {GROQ_API_KEY}"})
vad = webrtcvad.Vad(VAD_AGGRESSIVENESS)


# ============================================================
# Helpers
# ============================================================

def stop_all_audio():
    try:
        logic_voice.stop_voice()
    except Exception:
        logic_voice.interrupted = True
    try:
        sd.stop()
    except Exception:
        pass


def frame_rms(audio_bytes: bytes) -> float:
    audio = np.frombuffer(audio_bytes, dtype=np.int16).astype(np.float32)
    if len(audio) == 0:
        return 0.0
    return float(np.sqrt(np.mean(audio * audio)))


def calibrate_noise(stream, duration_ms: int = 600) -> float:
    frames = max(1, duration_ms // FRAME_DURATION_MS)
    levels = []
    for _ in range(frames):
        chunk, _ = stream.read(FRAME_SAMPLES)
        levels.append(frame_rms(chunk))
    if not levels:
        return MIN_RMS
    # Use a high percentile so sudden spikes don't ruin the threshold
    return max(float(np.percentile(levels, 75)), MIN_RMS)


# Precomputed 3rd-order Butterworth bandpass (100-7500 Hz @ 16 kHz) SOS matrix (b0, b1, b2, a1, a2)
_SOS_BANDPASS = (
    (0.7896456855871476, 1.5792913711742953, 0.7896456855871476, 1.7874796508045752, 0.8225665772532337),
    (1.0, 0.0, -1.0, -0.14129062153977356, -0.7883364345850924),
    (1.0, -2.0, 1.0, -1.9600542935971168, 0.9615695050854232),
)

def _sosfilt_bandpass(audio_arr: np.ndarray) -> np.ndarray:
    arr = audio_arr.astype(np.float64, copy=False).tolist()
    for b0, b1, b2, a1, a2 in _SOS_BANDPASS:
        z1 = 0.0
        z2 = 0.0
        for i, xi in enumerate(arr):
            yi = b0 * xi + z1
            z1 = b1 * xi - a1 * yi + z2
            z2 = b2 * xi - a2 * yi
            arr[i] = yi
    return np.asarray(arr, dtype=np.float64)

def apply_voicing_bandpass(audio_bytes: bytes) -> bytes:
    """Bandpass 100Hz-7.5kHz: kills boost hiss above 7.5k and rumble below 100."""
    audio = np.frombuffer(audio_bytes, dtype=np.int16)
    if len(audio) < 10:
        return audio_bytes
    filtered = _sosfilt_bandpass(audio)
    filtered = np.clip(filtered, -32768, 32767)
    return filtered.astype(np.int16).tobytes()

def _frame_bandpass(audio_bytes: bytes) -> bytes:
    """Filter a single 30ms frame: kill boost static above 7.5k before VAD sees it."""
    audio = np.frombuffer(audio_bytes, dtype=np.int16)
    if len(audio) < 10:
        return audio_bytes
    filtered = _sosfilt_bandpass(audio)
    return np.clip(filtered, -32768, 32767).astype(np.int16).tobytes()

def pcm_to_wav_buffer(pcm_bytes: bytes) -> io.BytesIO:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm_bytes)
    buf.seek(0)
    return buf


# ============================================================
# Main VAD listener
# ============================================================

def listen_with_vad() -> bytes | None:
    pre_roll_frames          = PRE_ROLL_MS // FRAME_DURATION_MS
    start_frames_required    = max(1, START_SPEECH_MS // FRAME_DURATION_MS)
    end_silence_frames       = max(1, END_SILENCE_MS // FRAME_DURATION_MS)
    min_speech_frames        = max(1, MIN_SPEECH_MS // FRAME_DURATION_MS)

    pre_roll = collections.deque(maxlen=pre_roll_frames)
    recorded = []

    triggered = False
    speech_count = 0
    silence_count = 0
    voiced_frames = 0
    voiced_frames = 0
    start_time = time.monotonic()
    speech_start = None

    # Kill any of my own TTS before the mic opens, so I can't hear myself.
    stop_all_audio()

    with sd.RawInputStream(
        samplerate=SAMPLE_RATE,
        blocksize=FRAME_SAMPLES,
        dtype="int16",
        channels=1,
    ) as stream:

        noise_rms = calibrate_noise(stream)
        energy_threshold = max(MIN_RMS, noise_rms * NOISE_MULTIPLIER)

        while True:
            now = time.monotonic()
            chunk, _ = stream.read(FRAME_SAMPLES)
            audio_bytes = _frame_bandpass(bytes(chunk))

            rms = frame_rms(audio_bytes)
            energetic = rms >= energy_threshold

            try:
                is_speech = vad.is_speech(audio_bytes, SAMPLE_RATE)
            except Exception:
                is_speech = False

            # ---------- waiting for speech ----------
            if not triggered:
                pre_roll.append(audio_bytes)

                # More permissive start: either VAD or energy
                if is_speech or energetic:
                    speech_count += 1
                else:
                    speech_count = max(0, speech_count - 1)

                if speech_count >= start_frames_required:
                    triggered = True
                    speech_start = now
                    recorded.extend(pre_roll)
                    pre_roll.clear()
                    silence_count = 0
                    continue

                if now - start_time >= START_TIMEOUT_SEC:
                    return None
                continue

            # ---------- already speaking ----------
            recorded.append(audio_bytes)

            # End condition: both VAD and energy agree it's quiet
            actually_silent = (not is_speech) and (not energetic)

            if actually_silent:
                silence_count += 1
            else:
                silence_count = 0
                voiced_frames += 1
                voiced_frames += 1

            duration = now - speech_start

            # Enough speech + enough trailing silence → finish
            if (len(recorded) >= min_speech_frames and
                    silence_count >= end_silence_frames):
                # trim trailing silence
                trim = min(silence_count, len(recorded))
                if trim:
                    del recorded[-trim:]
                break

            if duration >= MAX_SPEECH_SEC:
                break

    if not recorded:
        return None

    total_frames = len(recorded)
    voiced_ratio = voiced_frames / max(1, total_frames)
    # If less than 35% of frames were actually voiced, it's noise
    if voiced_ratio < 0.35:
        return None

    audio = b"".join(recorded)
    audio = apply_voicing_bandpass(audio)

    if SAVE_TEST_AUDIO:
        with open(TEST_AUDIO_FILE, "wb") as f:
            f.write(pcm_to_wav_buffer(audio).getvalue())

    return audio


# ============================================================
# Voice → text
# ============================================================

def get_voice() -> str | None:
    speech = listen_with_vad()
    if speech is None:
        return None

    audio = np.frombuffer(speech, dtype=np.int16).astype(np.float32)
    duration_sec = len(audio) / SAMPLE_RATE
    rms = float(np.sqrt(np.mean(audio ** 2)))
    peak = float(np.max(np.abs(audio)))

    # ---------- Quality gate ----------
    # Reject obvious garbage before even calling Whisper
    if duration_sec < 0.50:
        return None
    if rms < 350 or peak < 1500:
        return None
    # ----------------------------------

    stop_all_audio()

    wav_buf = pcm_to_wav_buffer(speech)

    for attempt in range(2):
        try:
            wav_buf.seek(0)
            resp = _http_session.post(
                GROQ_TRANSCRIBE_URL,
                files={"file": ("audio.wav", wav_buf, "audio/wav")},
                data={
                    "model": "whisper-large-v3-turbo",
                    "language": "en",
                    "prompt": "LOGIC",
                    "temperature": "0.0",
                },
                timeout=30,
            )
            resp.raise_for_status()
            text = (resp.json().get("text") or "").strip()

            if not text:
                return None

            # Only reject the common hallucination
            # when the audio itself was weak / short
            lowered = text.lower().rstrip(".")
            is_hallucination = lowered in {
                "thank you", "thanks", "thank you for watching",
                "thanks for watching", "thanks for listening",
                "silen", "silent", "siren", "giclec", "mmh",
                "ehm", "mm", "vroom", "season 6", "this time",
                "gracias", "silence", "shh",
            }

            if is_hallucination and (duration_sec < 1.1 or rms < 320):
                # This was almost certainly a hallucination
                return None

            # Echo gate: if this transcript is my own last TTS line, drop it.
            try:
                from logic_audio_system import logic_voice as _lv
                last = (getattr(_lv, "LAST_SPOKEN", "") or "").strip().lower()
                if last:
                    norm = lambda s: " ".join(s.lower().split())
                    t_norm = norm(text)
                    l_norm = norm(last)
                    if t_norm and l_norm and (t_norm in l_norm or l_norm in t_norm):
                        return None
            except Exception:
                pass

            return text

        except Exception as e:
            if attempt == 1:
                print(f"Whisper error: {e}")
                return None
            time.sleep(0.4)

    return None


# ============================================================
# Test loop
# ============================================================

if __name__ == "__main__":
    print("LOGIC voice test — say 'voice off' to exit.")
    while True:
        text = get_voice()
        if text is None:
            continue
        print(f"> {text}")
        if text.lower().strip() in {"voice off", "stop listening"}:
            break