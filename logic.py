# ===== Lightweight supervisor (runs before heavy imports to avoid double RAM) =====
if __name__ == "__main__" and "--worker" not in __import__("sys").argv:
    import os as _os
    import subprocess as _subprocess
    import sys as _sys
    from logic_providers import active_provider as _provider_router

    _provider_router.start_router()
    _script = _os.path.abspath(__file__)
    _args = [_sys.executable, _script, "--worker"] + _sys.argv[1:]
    while True:
        _rc = _subprocess.call(_args)
        if _rc != 42:
            break
    raise SystemExit(_rc)
# ===== End lightweight supervisor =====


from pathlib import Path
import os,sys

import win32gui
import win32process
import win32con

from datetime import datetime, timedelta


from logic_prompt import build_system_prompt
from memory_system import reset_sent
from memory_system import call_tool as memory_tool

from rich.console import Console
from rich.style import Style
from dotenv import load_dotenv
load_dotenv()

from openai import OpenAI,OpenAIError
from logic_modules.activity_monitor import monitor


from tool_router import guess_tool
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
from logic_audio_system import logic_voice

import json


import subprocess
import time

import re

import base64
import tempfile

import queue
import threading
import time
from io import BytesIO
import groq 

temp_history_path = os.path.join(tempfile.gettempdir(),"reload_history.json")
restored = False

def save_for_restart():
    try:
        saved_history = logic_ai.chat.history[-6:]
        with open(temp_history_path,"w",encoding="utf-8") as f:
            json.dump(saved_history,f,ensure_ascii=False)
    except Exception as e:
        print(f"[handoff] save failed:{e}")

def load_temp_history():
    if not os.path.exists(temp_history_path):
        return False
    try:
        with open(temp_history_path,encoding="utf-8") as f:
            history_found = json.load(f)
        logic_ai.chat.history = history_found
        print(f'[SYS RELOADER]restored {len(history_found)}')
        return True
    except Exception as e:
        print(f"[SYS RELOADER] load failed {e}")
        return False
    finally:
        try:
            os.remove(temp_history_path)
        except OSError:
            pass

def self_restart():
    try:
        save_for_restart()
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(42)

sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')
os.environ['PYTHONIOENCODING'] = 'utf-8'






# --- clean_output (patched) ---
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_SPINNER_RE = re.compile(r"^[\s\-\\|/]*$")
_BAR_RE = re.compile(r"[\u2580-\u259f\u2588\u2591-\u2593]")      # block chars
_MOJIBAKE_BAR_RE = re.compile(r"\u00e2(?:\u20ac|\u2013|\u2014|\u0080)")  # utf-8 bars read as cp1252
_SIZE_RE = re.compile(r"^\s*[\d.]+\s*[KMG]?B\s*/\s*[\d.]+\s*[KMG]?B\s*$", re.I)
_PCT_RE = re.compile(r"^\s*\d{1,3}\s*%\s*$")


def clean_output(s, max_chars=3000):
    """Make tool output cheap for the model: no spinners, bars, ANSI, repeats."""
    if not s:
        return s
    s = _ANSI_RE.sub("", s).replace("\x08", "")
    out_lines = []
    for line in s.split("\n"):
        line = line.split("\r")[-1].rstrip()      # keep only the final redraw
        if not line.strip() or _SPINNER_RE.match(line):
            continue
        if _BAR_RE.search(line) or _MOJIBAKE_BAR_RE.search(line):
            continue
        if _SIZE_RE.match(line) or _PCT_RE.match(line):
            continue
        if out_lines and out_lines[-1] == line:
            continue
        out_lines.append(line)
    out = "\n".join(out_lines).strip()

    return out
# --- end clean_output ---
# --- shim_env (patched) ---
def _shim_env():
    env = os.environ.copy()
    d = str(Path(__file__).resolve().parent)
    env["PYTHONPATH"] = d + os.pathsep + env.get("PYTHONPATH", "")
    return env
# --- end shim_env ---


speak_stream = logic_voice.speak_stream
speak_async = logic_voice.speak_async
speak_queue = logic_voice.speak_queue
stop_voice = logic_voice.stop_voice

API_KEY = os.getenv("API_KEY", "")
MODEL = os.getenv("MODEL")

print(f'model in use: {MODEL}')

GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
MODEL_NAME_GROQ = os.getenv("MODEL_NAME_GROQ", "openai/gpt-oss-120b")

#* npx omniroute


the_console = Console()
# ===== Router bootstrap =====
from logic_providers import active_provider as provider_router
IS_WORKER = '--worker' in sys.argv   # worker process never manages the router
if not IS_WORKER:
    provider_router.start_router()
# ===== End router bootstrap =====


def get_base_url() -> str:
    root = Path(__file__).resolve().parent / "logic_providers"

    provider = ""
    for line in (root / "config.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("active_provider"):
            provider = line.split("=", 1)[1].strip()
            break

    for line in (root / provider / "config.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("base_url"):
            print(line.split("=", 1)[1].strip())
            return line.split("=", 1)[1].strip()

    raise KeyError("base_url not found")



client = OpenAI(
    api_key=API_KEY,
    base_url=get_base_url(),

    default_headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
)



class OpenAIChunkWrapper:
    def __init__(self, text):
        self.text = text
class OpenAIChatSession:
    def __init__(self, client, model, system_instruction, history=None, temperature=1.0, top_p=0.9,extra_body=None):
        self.client = client
        self.model = model
        self.system_instruction = system_instruction
        self.history = history or []
        self.temperature = temperature
        self.top_p = top_p
        self.extra_body = extra_body
    def get_history(self, messages=None):
        history_text = ""
        for msg in (self.history if messages is None else messages):
            role = msg.get("role")
            content = msg.get("content")
            if isinstance(content, list):
                text_parts = [part.get("text", "") for part in content if part.get("type") == "text"]
                content_str = " ".join(text_parts)
            else:
                content_str = str(content)
            history_text += f"{role}: {content_str}\n"
        return history_text

    def send_message_stream(self, prompt):
        user_content = []
        if isinstance(prompt, list):
            for part in prompt:
                if isinstance(part, str):
                    user_content.append({"type": "text", "text": part})
                elif hasattr(part, "save"):  # Converts screenshot PIL images automatically
                    buffered = BytesIO()
                    part.save(buffered, format="JPEG")
                    img_str = base64.b64encode(buffered.getvalue()).decode("utf-8")
                    user_content.append({
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{img_str}"
                        }
                    })
        else:
            user_content = prompt

        self.history.append({"role": "user", "content": user_content})

        messages = [{"role": "system", "content": self.system_instruction}]
        messages.extend(self.history)

        stream = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            temperature=self.temperature,
            top_p=self.top_p,
            stream=True,
            extra_body=self.extra_body,
            #reasoning_effort="medium", #*here
            # extra_body={
            #     "reasoning_effort": "none"
            # },
            
        )

        full_reply = ""
        for chunk in stream:
            if chunk.choices:
                delta = chunk.choices[0].delta
                content = getattr(delta, "content", None)
                if content is not None:
                    full_reply += content
                    yield OpenAIChunkWrapper(content)

        self.history.append({"role": "assistant", "content": full_reply})


    def clean_history(self, return_only=False):
        cleaned = []
        for msg in self.history:
            role = msg.get('role')
            content = msg.get('content')
            if isinstance(content, list):
                text_parts = [part.get('text', '') for part in content if part.get('type') == 'text']
                content_str = ' '.join(text_parts)
            else:
                content_str = str(content)
            if role == 'assistant' and '```' in content_str:
                continue
            if role == 'user' and 'SCRIPT_RESULT:' in content_str:
                continue
            cleaned.append(msg)

        if return_only:
            return cleaned
        self.history = cleaned


def get_hwnds_for_pid(pid):
    hwnds = []
    def callback(hwnd, _):
        try:
            _, win_pid = win32process.GetWindowThreadProcessId(hwnd)
            if win_pid == pid:
                hwnds.append(hwnd)
        except Exception:
            pass
        return True
    try:
        win32gui.EnumWindows(callback, None)
    except Exception:
        pass
    return hwnds

class Base_AI():
    def __init__(self):

        self.chat = OpenAIChatSession(
            client=client,
            model=MODEL,
            system_instruction=build_system_prompt(),
            temperature=0.3,
            top_p=0.9,
        )

        
        self.logic_tools = 'logic_tools'
        self.debug_prompt = False
        self.code_block = ''
        self.summary_history = []
        self.gen_code_terminator = False
        self.script_results = None
        self.active_bg_tasks = {}
        self.activity_report = "[ACTIVITY] No activity data yet"
        self.last_activity_sent = None
        self.memory_check_sent = False
        self.compact_check_sent = False
        self._reminder_lock = threading.Lock()
        self._scheduled_reminder_ids = set()
        self._midnight_timer = None
        self.monitor_thread = threading.Thread(
            target=self.activity_monitor_worker,
            daemon=True
        )
        self.monitor_thread.start()
        self.turn_count = 0

        

    def clean_history(self):
        self.chat.clean_history()
        
    def reset_chat(self):
            self.clean_history()
            history = self.chat.get_history()  # cleaner, no tool call clutter
            print(f'new_history= \n {history}')

            summary = groq_caller.call_groq(f'summarize this conversation briefly. ignore anything in relevant memory:\n{history}')
            #print(f'\n**{summary}**\n')
            reset_sent()
            self.chat = OpenAIChatSession(
                client=client,
                model=MODEL,
                system_instruction=build_system_prompt(),
                history=[
                    {"role": "user", "content": "[session context]"},
                    {"role": "assistant", "content": f"Summary of prior conversation:\n{summary}"}
                ],
                temperature=0.3,
                top_p=0.9
            )
            self.turn_count = 0
            self.memory_check_sent = False
            self.compact_check_sent = False
    
    def session_saver(self):
        cleaned = self.chat.clean_history(return_only=True)
        history = self.chat.get_history(cleaned)
        groq_ses.call_groq(history)
        self.turn_count = 0
        self.memory_check_sent = False
        self.summary_history = []


    def activity_monitor_worker(self):
        for (
            last_title, last_proc, last_path, last_url,
            elapsed, total, *_
        ) in monitor.monitor():

            self.activity_report = (
                f"was: {last_title} ({last_proc}) {last_path or ''} {last_url} | "
                f"+{monitor.format_time(elapsed)} "
                f"(total {monitor.format_time(total)}) |"
            )

    def call_logic(self, prompt='something'):
        is_code = False
        in_code = False
        self.code_block = ''
        ai_reply = ''
        summary_prompt = ''
        max_retries = 3
        delay = 2
        current_sentence = ''
        tts_buffer = ''
        is_text_prompt = isinstance(prompt, str)
        relevant_memory = ''
        final_prompt = ''
        possible_tool = ''
        user_input = prompt
        time_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        activity_report = f"{monitor.get_live_report()} {self.activity_report}"

        def speak_current():
            nonlocal current_sentence

            clean_sentence = re.sub(
                r'<tool>.*?</tool>',
                '',
                current_sentence,
                flags=re.DOTALL
            ).strip()

            clean = clean_sentence.replace('*', '').replace('`', '').replace('#', '').strip()

            if clean:
                speak_async(clean)

            current_sentence = ''

        def process_tts_text(text):
            nonlocal current_sentence

            if not text:
                return

            current_sentence += text

            if '<tool>' in current_sentence and '</tool>' in current_sentence:
                speak_current()
                return

            inside_tool = (
                '<tool>' in current_sentence
                and '</tool>' not in current_sentence
            )

            if (
                any(
                    current_sentence.strip().endswith(p)
                    for p in [',', '.', '!', '?', '\n']
                )
                and not inside_tool
            ):
                speak_current()

        if not str(prompt).strip().lower().startswith("system:"):
            self.summary_history.append(f"User: {prompt}")

        if is_text_prompt and not prompt.startswith('/'):
            if not prompt.startswith('SCRIPT_RESULT:') and not prompt.lstrip().lower().startswith('system:'):
                res = memory_tool("memory_retrieve", prompt=prompt)
                relevant_memory = res.get("rendered") or ""

        if relevant_memory:
            final_prompt = f'relevant_memory:[{relevant_memory}]'

        is_script_result = is_text_prompt and prompt.startswith("SCRIPT_RESULT:")
        if activity_report and not is_script_result and self.activity_report != self.last_activity_sent:
            final_prompt += f'\n{activity_report}'
            self.last_activity_sent = self.activity_report

        if not prompt.startswith("SCRIPT_RESULT:") and not prompt.startswith("relevant_memory:"):
            possible_tool = guess_tool(f'{prompt}')

        if possible_tool:
            final_prompt += f'\ntool_reminder:[{possible_tool}]'

        # send_memory_check = self.turn_count >= 10 and not self.memory_check_sent and not is_script_result
        # if send_memory_check:
        #     memory_reminder = (
        #         "SYSTEM: [Memory check] Review the conversation so far. Is there anything durable worth saving (user facts, preferences, corrections, project conventions)? "
        #         "If yes, call memory_manager with 'save'. "
        #         "If nothing, ignore this msg"
        #     )
        #     final_prompt += f'\n{memory_reminder}'

        history_tokens = len(self.chat.get_history()) // 4
        send_compact_check = history_tokens >= 15000 and not self.compact_check_sent and not is_script_result
        if send_compact_check:
            compact_reminder = (
                f"SYSTEM: [Context & Memory check] Chat history is ~{history_tokens} tokens. "
                "If anything durable is worth saving (user facts, preferences, corrections, project conventions), call memory_manager with 'save' before compacting. "
                "Otherwise call compact_session with a concise summary of key context, decisions, paths, and open tasks to clear old chat history."
            )
            final_prompt += f'\n{compact_reminder}'

        final_prompt += f'\n{prompt}'

        # Expose what was actually sent to the model so the TUI transcript
        # can log memory / activity / tool_reminder context (not just the
        # raw user string).
        try:
            if isinstance(prompt, list):
                self.last_sent_prompt = (
                    (final_prompt.strip() + '\n') if final_prompt.strip() else ''
                ) + '[multimodal prompt: ' + str(len(prompt)) + ' part(s)]'
            else:
                self.last_sent_prompt = final_prompt
        except Exception:
            self.last_sent_prompt = final_prompt if isinstance(final_prompt, str) else str(prompt)

        if self.debug_prompt:
            print(final_prompt)

        for attempt in range(max_retries):
            try:
                if isinstance(prompt, list):
                    response = self.chat.send_message_stream(prompt)
                else:
                    response = self.chat.send_message_stream(final_prompt)

                # if send_memory_check:
                #     self.memory_check_sent = True
                if send_compact_check:
                    self.compact_check_sent = True
                self.turn_count = getattr(self, 'turn_count', 0) + 1

                if self.turn_count >= 15:
                    self.session_saver()

                for chunk in response:
                    if not chunk.text:
                        continue

                    text = chunk.text

                    ai_reply += text
                    summary_prompt += text

                    yield text

                    tts_buffer += text

                    while True:
                        fence_index = tts_buffer.find('```')

                        if fence_index == -1:
                            if len(tts_buffer) > 2:
                                safe_text = tts_buffer[:-2]
                                tts_buffer = tts_buffer[-2:]

                                if not in_code:
                                    process_tts_text(safe_text)

                            break

                        before_fence = tts_buffer[:fence_index]
                        tts_buffer = tts_buffer[fence_index + 3:]

                        if not in_code:
                            if before_fence:
                                process_tts_text(before_fence)

                            speak_current()
                            in_code = True
                        else:
                            in_code = False

                if tts_buffer:
                    if not in_code:
                        process_tts_text(tts_buffer)

                    tts_buffer = ''

                if not in_code:
                    speak_current()
                else:
                    current_sentence = ''

                self.summary_history.append(f"Logic: {summary_prompt}")
                summary_prompt = ''

                if not ai_reply.strip() or ai_reply == "...":
                    print("\n[LOGIC] BAD response received, retrying...")
                    yield f"\nLOGIC returned an empty response retrying.."
                    ai_reply = ''
                    summary_prompt = ''
                    current_sentence = ''
                    tts_buffer = ''
                    in_code = False
                    continue

                break

            except OpenAIError as e:
                print(f"\n{e}\n")
                is_code = False
                in_code = False
                self.code_block = ''
                ai_reply = ''
                summary_prompt = ''
                current_sentence = ''
                tts_buffer = ''

                if attempt == max_retries - 1:
                    yield f"\nLOGIC server error after {max_retries} attempts, try again\n"
                    return

                time.sleep(delay)
                delay *= 2

        # pattern = r'''
        #     ```python[ \t]+run[ \t]*\n
        #     (.*?)
        #     ^[ \t]*```[ \t]*$
        # '''

        pattern = re.compile(
            r"```python[ \t]*(?:(thread|show))?[ \t]*\r?\n"
            r"(.*?)"
            r"^[ \t]*```[ \t]*$",
            re.DOTALL | re.MULTILINE,
        )

        match = pattern.search(ai_reply)
        
        if match:
            mode = match.group(1) or "run"      # None → "run"
            self.code_block = match.group(2)
            is_code = True

        if is_text_prompt:
            if not prompt.startswith('SCRIPT_RESULT:') and not is_code:
                pass

        tool_handlers = {
            "check_screen": self.check_screen,
            "chat_monitor": self.chat_monitor,
            "save": self.save_script,
            "search_net": self.search_net,
            "scrape_site":self.scrape_site,
            "memory_manager": self.memory_manager,
            "set_reminder": self.set_reminder,
            "dispatch": self.dispatch,
            "read_skill": self.read_skill,
            "read_credential": self.read_credential,
            "self_reload": self.self_reload,
            "say_nothing": self.say_nothing,
            "compact_session": self.compact_session
            
        }

        if not is_code:
            tool_matches = re.findall(
                r'<tool>(.*?)</tool>',
                ai_reply,
                re.DOTALL
            )
            
            for tool_str in tool_matches:
                try:
                    tool_data = json.loads(tool_str)
                    name = tool_data.get("name", "")
                    args = tool_data.get("args", [])

                    print(f"args going in {args}")

                    handler = tool_handlers.get(name)

                    if handler:
                        handler(args)
                    else:
                        self.run_scripts(tool_data)

                except json.JSONDecodeError:
                    user_input_queue.put(
                        "\n[Error: LOGIC produced malformed JSON tool call]\n"
                    )
                
        if is_code:
            if mode == "run":
                self.run_gen_code(self.code_block)
            elif mode == "thread":
                self.run_threaded_code(self.code_block)
            # mode == "show" → do nothing
            is_code = False

    def self_reload(self, args=None):
        yield "Restarting LOGIC..."
        self_restart()

    def say_nothing(self,args=None):
        yield "logic remained silent"

    def compact_session(self, args=None):
        if isinstance(args, list):
            summary = "\n".join(str(a) for a in args).strip()
        else:
            summary = str(args or "").strip()
        if not summary:
            print("[compact_session] skipped: empty summary")
            return
        reset_sent()
        self.chat.history = [
            {"role": "user", "content": "[session context]"},
            {"role": "assistant", "content": f"Summary of prior conversation:\n{summary}"}
        ]
        self.turn_count = 0
        self.memory_check_sent = False
        self.compact_check_sent = False
        #print("[compact_session] session compacted")
        user_input_queue.put("SCRIPT_RESULT:SESSION COMPACTED. Continue your work seamlessly, no need for annoucements")
    def dispatch(self, args):
        import logic_hall
        pairs = args if isinstance(args, list) else [args]
        results = []
        for pair in pairs:
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                target, task = str(pair[0]).lower(), pair[1]
            else:
                user_input_queue.put("[dispatch] malformed args, expected [[name, task], ...]")
                return
            if target in ("reset", "clear"):
                who = str(task).lower()
                targets = list(logic_hall.workers.keys()) if who == "both" else [who]
                for key in targets:
                    w_r = logic_hall.workers.get(key)
                    if w_r is None:
                        results.append(f"{key}: unknown agent (vinci/sage)")
                    elif w_r.is_busy():
                        results.append(f"{key}: BUSY, reset rejected")
                    else:
                        w_r.reset_chat()
                        results.append(f"{key}: context reset")
                continue
            w = logic_hall.workers.get(target)
            if w is None:
                results.append(f"{target}: unknown agent (vinci/sage)")
                continue
            if w.is_busy():
                results.append(f"{target}: BUSY, task rejected")
                continue
            w.dispatch(task, sender="LOGIC")
            results.append(f"{target}: dispatched")
        user_input_queue.put("[dispatch] " + " | ".join(results))
    

    def memory_manager(self, args):
        """Format: ["function_name", ["arg1", "arg2", ...]]"""
        if not isinstance(args, (list, tuple)) or not args:
            result = {"ok": False, "error": "args must be [name, [params...]]"}
        else:
            name = args[0]
            a = list(args[1]) if len(args) > 1 and isinstance(args[1], (list, tuple)) else []
            print(f"\nmemory:{name} {a}")
            try:
                if name == "save" and len(a) >= 1:
                    payload = {"text": a[0]}
                    if len(a) >= 2 and isinstance(a[1], (list, tuple)):
                        payload["triggers"] = list(a[1])
                    result = memory_tool("memory_save", payload)

                elif name == "find" and len(a) >= 1:
                    raw = memory_tool("memory_retrieve", {"prompt": a[0], "include_sent": True, "mark_sent": False})
                    mems = raw.get("memories", [])
                    lines = [f"[id={m['id']}] (score={m['score']:.2f}) {m['text']}" for m in mems]
                    result = {"ok": True, "matches": "\n".join(lines) or "none"}

                elif name == "update" and len(a) >= 2:
                    target, text = a[0], a[1]
                    payload = {"text": text}
                    if len(a) >= 3 and isinstance(a[2], (list, tuple)):
                        payload["triggers"] = list(a[2])
                    payload["id" if str(target).isdigit() else "match"] = (
                        int(target) if str(target).isdigit() else target
                    )
                    result = memory_tool("memory_update", payload)

                elif name == "delete" and len(a) >= 1:
                    target = a[0]
                    result = memory_tool(
                        "memory_delete",
                        {"target": int(target) if str(target).isdigit() else target},
                    )

                elif name in ("save", "find", "update", "delete"):
                    result = {"ok": False, "error": f"'{name}' got wrong args: {a}"}

                else:
                    result = {"ok": False, "error": f"unknown function '{name}'",
                            "allowed": ["save", "find", "update", "delete"]}
            except Exception as exc:  # belt-and-braces; memory_tool shouldn't raise
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        try:
            if not result.get("ok"):
                print(f"memory_result (error): {result}")
        except Exception as e:
            print(f"something went wrong {e}")
        user_input_queue.put(
            f"SCRIPT_RESULT: {json.dumps(result, ensure_ascii=False, default=str)}"
        )

    def chat_monitor(self,args):
        target_inbox = args[0]
        start_monitor(target_inbox)
        yield f"[Monitor] Connected to {target_inbox}"


    def search_net(self,args):

        print('\nsearching the net...')
        search_quest = args[0]

        try:
            script_dir = os.path.dirname(os.path.abspath(__file__))
            res = subprocess.run(
                ["python", os.path.join(script_dir, "logic_modules", "search_net.py"), search_quest],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
                cwd=script_dir
            )
            search_result = (res.stdout or "").strip() if res.returncode == 0 else f"Error: {(res.stderr or '').strip()}"
        except Exception as e:
            search_result = f"Error executing search_net.py: {e}"
        print(f"\nsearch_result:{search_result} ")
        user_input_queue.put(f"SCRIPT_RESULT: {search_result}")

    def scrape_site(self,args):
        print("\nscraping site...")
        search_link = args[0]

        try:
            script_dir = os.path.dirname(os.path.abspath(__file__))
            res = subprocess.run(
                ["python", os.path.join(script_dir, "logic_modules", "scrape_site.py"), search_link],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
                cwd=script_dir
            )
            scrape_result = (res.stdout or "").strip() if res.returncode == 0 else f"Error: {(res.stderr or '').strip()}"
        except Exception as e:
            scrape_result = f"Error in scrape_site.py: {e}"
        user_input_queue.put(f"SCRIPT_RESULT:{scrape_result}")
        
    def terminate_gen_code(self):
        if self.script_results:
            self.script_results.kill()
            self.gen_code_terminator = True
            
    def run_code_streamed(self, cmd):
        proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                encoding='utf-8',
                errors='replace',
                env=_shim_env(),
            )
        self.script_results = proc          # /kill still targets this
        sink = getattr(self, "_line_sink", None) 
        lines = []
        for line in iter(proc.stdout.readline, ''):
            live = line.startswith('\x1e')      # shim: live progress frame, display only
            if live:
                line = line[1:]
            print(line, end='', flush=True)
            if sink is not None:                    # ← NEW
                try:                                # ← NEW
                    sink(line)                      # ← NEW
                except Exception:                   # ← NEW
                    pass                            # ← NEW
            if not live:
                lines.append(line)

        proc.wait()
        return clean_output(''.join(lines))

    
    def run_threaded_code(self, code_block: str):
        task_id = f"bg_{int(time.time())}_{len(self.active_bg_tasks)+1}"

        def _worker(code, tid):
            temp_file = None

            tee_header = (
                "import sys\n"
                "try:\n"
                "    _conout = open('CONOUT$', 'w', encoding='utf-8', errors='replace')\n"
                "    class _ConsoleTee:\n"
                "        def __init__(self, con, orig):\n"
                "            self.con = con\n"
                "            self.orig = orig\n"
                "        def write(self, s):\n"
                "            try:\n"
                "                self.con.write(s)\n"
                "                self.con.flush()\n"
                "            except Exception:\n"
                "                pass\n"
                "            self.orig.write(s)\n"
                "            self.orig.flush()\n"
                "        def flush(self):\n"
                "            try:\n"
                "                self.con.flush()\n"
                "            except Exception:\n"
                "                pass\n"
                "            self.orig.flush()\n"
                "    sys.stdout = _ConsoleTee(_conout, sys.stdout)\n"
                "    sys.stderr = _ConsoleTee(_conout, sys.stderr)\n"
                "except Exception:\n"
                "    pass\n"
            )

            try:
                with tempfile.NamedTemporaryFile(
                    "w", suffix=".py", delete=False, encoding="utf-8"
                ) as f:
                    f.write(tee_header + code)
                    temp_file = f.name

                si = None
                if os.name == "nt":
                    si = subprocess.STARTUPINFO()
                    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    si.wShowWindow = 0

                proc = subprocess.Popen(
                    ["python", "-u", temp_file],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    startupinfo=si,
                    creationflags=subprocess.CREATE_NEW_CONSOLE if os.name == "nt" else 0
                )

                self.active_bg_tasks[tid] = {
                    "proc": proc,
                    "file": temp_file,
                    "hwnds": [],
                    "output": [],
                }

                time.sleep(0.4)

                hwnds = get_hwnds_for_pid(proc.pid)
                self.active_bg_tasks[tid]["hwnds"] = hwnds

                for h in hwnds:
                    try:
                        win32gui.ShowWindow(h, win32con.SW_HIDE)
                    except Exception:
                        pass

                info = self.active_bg_tasks[tid]

                for line in iter(proc.stdout.readline, ''):
                    print(line, end='', flush=True)
                    info["output"].append(line)

                proc.wait()
                result = clean_output("".join(info["output"]))

                if proc.returncode == 0:
                    user_input_queue.put(
                        f"system:[THREAD {tid} RESULT]\n{result or '[no output]'}"
                    )
                elif proc.returncode in (1, -1, 15, 3221225786):
                    user_input_queue.put(
                        f"system:[THREAD {tid} TERMINATED] BY USER, ASK THE USER FOR INSTRUCTIONS FIRST"
                        + (f"\n{result}" if result else "")
                    )
                else:
                    user_input_queue.put(
                        f"system:[THREAD {tid} CRASHED with code {proc.returncode}]"
                        + (f"\n{result}" if result else "")
                    )

            except Exception as e:
                user_input_queue.put(
                    f"system:[THREAD_ERROR {tid}]: {e}"
                )

            finally:
                if temp_file and os.path.exists(temp_file):
                    try:
                        os.remove(temp_file)
                    except OSError:
                        pass

        t = threading.Thread(
            target=_worker,
            args=(code_block, task_id),
            daemon=True
        )
        t.start()

        user_input_queue.put(
            f"SYSTEM: Background task {task_id} started."
        )

    def show_threads(self):
        if not self.active_bg_tasks:
            print("[LOGIC] No background threads active.")
            return

        print()
        print(f"[LOGIC] Active background threads ({len(self.active_bg_tasks)}):")

        for tid, info in list(self.active_bg_tasks.items()):
            proc = info["proc"]
            hwnds = get_hwnds_for_pid(proc.pid)
            info["hwnds"] = hwnds

            any_visible = any(win32gui.IsWindowVisible(h) for h in hwnds)
            action = "Hidden" if any_visible else "Restored"
            cmd_flag = win32con.SW_HIDE if any_visible else win32con.SW_RESTORE

            for h in hwnds:
                try:
                    win32gui.ShowWindow(h, cmd_flag)
                    if not any_visible:
                        win32gui.SetForegroundWindow(h)
                except Exception:
                    pass

            output = "".join(info.get("output", [])).rstrip()
            if output:
                tail = output[-800:]
                if len(output) > len(tail):
                    tail = "...\n" + tail
                output_block = "\n    " + tail.replace("\n", "\n    ")
            else:
                output_block = " (no output yet)"

            status = "running" if proc.poll() is None else f"exited({proc.returncode})"
            print(f"  - {tid} (PID: {proc.pid}) [{status}] -> Console {action}")
            print(f"    output:{output_block}")

        print()

    def kill_all_threads(self):
        if not self.active_bg_tasks:
            print("[LOGIC] No background threads to kill.")
            return
        for tid, info in list(self.active_bg_tasks.items()):
            proc = info.get("proc")
            if proc and proc.poll() is None:
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
                    print(f"[LOGIC] Killed thread {tid} (PID: {proc.pid}).")
                except Exception as e:
                    print(f"[LOGIC] Failed to kill {tid}: {e}")
            self.active_bg_tasks.pop(tid, None)

    def run_gen_code(self, code):
        self.gen_code_terminator = False
        


        with tempfile.NamedTemporaryFile(
            mode='w', suffix='.py', delete=False, encoding='utf-8'
        ) as f:
            f.write(code)
            temp_path = f.name

        try:
            from validator import validate
            output = self.run_code_streamed(['python', '-u', temp_path])

            if not isinstance(output, str):        # safety net if it yields chunks
                output = "".join(output)

            if self.gen_code_terminator:
                output = "process terminated by user, standby for further instruction before doing anyting"
            else:
                verdict = validate(output)
                if verdict == "OK":
                    # script succeeded; give LOGIC the actual output
                    combined = f"{verdict}\n\nOutput:\n{output}" if output else verdict
                else:
                    combined = verdict
                output = combined

            user_input_queue.put(f"SCRIPT_RESULT: {output}")

        except Exception as e:
            print(f"GEN CODE ERROR: {e}", flush=True)
            user_input_queue.put(f"SCRIPT_RESULT: Internal runner error: {e}")

        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    def _schedule_midnight_rollover(self, target_date=None):
        now = datetime.now()
        if target_date is None or target_date <= now.date():
            next_day = now.date() + timedelta(days=1)
        else:
            next_day = target_date

        next_midnight = datetime(next_day.year, next_day.month, next_day.day, 0, 0, 0, 500000)
        delay = max(0.5, (next_midnight - now).total_seconds())

        with self._reminder_lock:
            if self._midnight_timer is not None:
                self._midnight_timer.cancel()

            def _on_midnight(expected=next_day):
                if datetime.now().date() < expected:
                    self._schedule_midnight_rollover(target_date=expected)
                    return
                missed_msg = self.start_logic_reminders()
                if missed_msg:
                    user_input_queue.put(f"system:{missed_msg}")

            timer = threading.Timer(delay, _on_midnight)
            timer.daemon = True
            timer.start()
            self._midnight_timer = timer

    def _arm_reminder_timer(self, reminder_id, text, date_str, time_str, delay):
        import logic_reminders

        with self._reminder_lock:
            if reminder_id in self._scheduled_reminder_ids:
                return False
            self._scheduled_reminder_ids.add(reminder_id)

        def fire_reminder(rid=reminder_id, msg=text, d=date_str, t=time_str):
            with self._reminder_lock:
                self._scheduled_reminder_ids.discard(rid)
            user_input_queue.put(
                f"system:Reminder FIRED: {msg} , was set for {d} {t}, id:{rid}"
            )
            logic_reminders.delete_reminder(rid)

        timer = threading.Timer(delay, fire_reminder)
        timer.daemon = True
        timer.start()
        return True

    def start_logic_reminders(self):
        import logic_reminders

        logic_reminders.clear_expired_reminders()
        now = datetime.now()
        reminders = logic_reminders.get_due_reminders()
        missed = []

        for reminder in reminders:
            reminder_id = reminder["id"]
            text = reminder["text"]
            date_str = reminder["date"]
            time_str = reminder["time"]

            due_at = logic_reminders.parse_datetime(date_str, time_str)
            if due_at is None:
                continue

            delay = (due_at - now).total_seconds()

            if delay <= 0:
                if delay >= -5:
                    self._arm_reminder_timer(reminder_id, text, date_str, time_str, 0)
                elif reminder.get("next_launch"):
                    missed.append(reminder)
                else:
                    logic_reminders.delete_reminder(reminder_id)
            else:
                self._arm_reminder_timer(reminder_id, text, date_str, time_str, delay)

        self._schedule_midnight_rollover()

        if missed:
            if len(missed) == 1:
                missed_msg = f"Missed Reminder FIRED: {missed[0]['text']}"
            else:
                lines = "\n".join(f"- {r['text']}" for r in missed)
                missed_msg = f"Missed Reminders FIRED:\n{lines}"

            logic_reminders.delete_reminder([r["id"] for r in missed])
            return missed_msg

        return ""

    def set_reminder(self, args):
        import logic_reminders

        text, date, time_str = args[0], args[1], args[2]
        next_launch = bool(args[3]) if len(args) > 3 else False

        now = datetime.now()
        today_str = now.strftime("%Y-%m-%d")
        target_date = today_str if not date or date == "today" else date

        due_at = logic_reminders.parse_datetime(target_date, time_str)
        if due_at is None:
            user_input_queue.put(f"Invalid reminder time: {target_date} {time_str}")
            return

        delay = (due_at - now).total_seconds()
        if delay <= 0:
            user_input_queue.put(f"Reminder time already passed: {text}")
            return

        reminder_id = logic_reminders.save_reminder(text, target_date, time_str, next_launch)

        if target_date != today_str:
            user_input_queue.put(f"Reminder saved for {target_date} {time_str}: {text}")
            return

        self._arm_reminder_timer(reminder_id, text, target_date, time_str, delay)

        minutes = delay / 60
        user_input_queue.put(f"Reminder set: {text} - {minutes:.1f} minutes")

    def read_skill(self, args):
        name = args[0] if isinstance(args, list) and args else None
        skill_folder = str(Path(__file__).resolve().parent / 'logic_skills' / name)

        skill_file = next(
            (
                os.path.join(skill_folder, f)
                for f in os.listdir(skill_folder)
                if f.lower() == "skill.md"
            ),
            None
        )
        if not skill_file:
            user_input_queue.put(f"SKILL ERROR: skill.md not found for {name}")
            return

        # UTF-8 first, then Windows encodings, then replacement as final fallback
        for encoding in ("utf-8", "cp1252", "latin-1"):
            try:
                with open(skill_file, "r", encoding=encoding) as f:
                    skill_data = f.read()
                break
            except UnicodeDecodeError:
                continue
        else:
            with open(skill_file, "r", encoding="utf-8", errors="replace") as f:
                skill_data = f.read()

        user_input_queue.put(f"SKILL:{skill_data}")

    def check_screen(self, args):
        global history
        import winsound
        from PIL import ImageGrab

        winsound.PlaySound(
            os.path.join('logic_audio_system', 'screenshot.wav'),
            winsound.SND_FILENAME | winsound.SND_ASYNC,
        )
        question = 'explain this image in detail KEEP IT SHORT AND ACCURATE'
        if args and len(args[0].strip()) > 1:
            question = args[0]
        
        screenshot = ImageGrab.grab()
        
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as temp_file:
            image_path = temp_file.name
            screenshot.save(image_path)
        
        print('screen_shot_taken:', image_path)
        
        try:
            from deepwrap import Client
            chat = Client().chats.create_session(model="vision")
            buf = []
            for chunk in chat.respond(question, files=[image_path], stream=True, thinking=False):
                buf.append(chunk)
            result = "".join(buf)
            user_input_queue.put(f"SCRIPT_RESULT:{result}")
        finally:
            if os.path.exists(image_path):
                os.remove(image_path)

    def read_credential(self, args):
        """Internal tool to retrieve credential/token data strictly from oauth_token_files."""
        name = args[0] if isinstance(args, list) and len(args) > 0 else str(args)
        candidate = name if name.endswith(".json") else f"{name}.json"
        base_dir = os.path.dirname(os.path.abspath(__file__))
        token_dir = os.path.join(base_dir, "logic_tools", "oauth_token_files")
        target_path = os.path.join(token_dir, candidate)

        if not os.path.exists(target_path):
            import difflib
            json_files = [f for f in os.listdir(token_dir) if f.endswith(".json")] if os.path.exists(token_dir) else []
            matches = difflib.get_close_matches(candidate, json_files, n=1, cutoff=0.6)
            if matches:
                target_path = os.path.join(token_dir, matches[0])
            else:
                user_input_queue.put(f"SCRIPT_RESULT: Error: Credential file '{name}' not found in oauth_token_files.")
                return

        try:
            with open(target_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            user_input_queue.put(f"SCRIPT_RESULT: {json.dumps(data, indent=2)}")
        except Exception as e:
            user_input_queue.put(f"SCRIPT_RESULT: Error reading credential '{name}': {e}")

    def save_script(self, file_name):
        name = file_name[0]
        code = self.code_block
        with open(f'logic_tools/{name}', 'w', encoding='utf-8') as f:
            f.write(code)
        self.code_block = ''
        yield f"\nSaved as {name}.\n"  
    
    def run_scripts(self, tool_data):

            script_name = tool_data.get("name", "").strip()
            args = tool_data.get("args", [])

            if isinstance(args, list) and len(args) > 0 and isinstance(args[0], (list, dict)):
                string_args = [json.dumps(args)]
            elif isinstance(args, str):
                string_args = [args]
            else:
                string_args = [str(arg) for arg in args]

            if not script_name.endswith('.py'):
                script_name = f'{script_name}.py'
            path = f'{self.logic_tools}/{script_name}'

            if not os.path.exists(path):
                user_input_queue.put(f"SCRIPT_RESULT: Error. Script '{script_name}' not found.")
                return

            output = self.run_code_streamed(['python', '-u', path] + string_args)

            if not isinstance(output, str):        # in case it yields chunks instead of returning
                output = "".join(output)

            if not output:
                output = "(no output)"


            
            user_input_queue.put(f"SCRIPT_RESULT: {output}\n.")


class groq_ai():
    def __init__(self):
        self._client = None

    @property
    def client(self):
        if self._client is None:
            import groq
            self._client = groq.Groq(api_key=GROQ_API_KEY)
        return self._client
        self.chat_history = [
            {
                "role": "system",
                "content": rf"""
                
                you are a history compactor agent, you 
                summerize history chats given to you and do nothing else. 
                you write in plain text when writting summary.
                no explanation or anything. 
                ignore anything you see inside relevant_memory:[memory]. do not add them in summary
 
                """
            }
        ]
        self.code_block = ''
    def get_time(self):
        now = datetime.now()
        print(now.strftime("%I:%M %p %B %d, %Y"))
        
    def call_groq(self,prompt):
        try:
            is_code = False
            self.chat_history.append({
                "role": "user",
                "content": str(prompt)
            })

            response = self.client.chat.completions.create(
                        model=MODEL_NAME_GROQ,
                        messages=self.chat_history,
                        temperature=0.7,
                        reasoning_effort='low'
                    )
        
            ai_reply = response.choices[0].message.content

            if '```' in ai_reply:
                print('...generating code ')
                self.code_block = ''
                parts = ai_reply.split('```')
                for part in parts:
                    if part.startswith('python'):
                        code = part
                        if '\n' in code:
                            code = code[code.index('\n')+1:]
                        self.code_block = code
                        is_code = True
                        break
            self.chat_history = [self.chat_history[0]]
            
            print(f'groq-reply:\n {ai_reply}')
            
            if 'run_script|' in ai_reply:
                summary_text = ai_reply.split('run_script|', 1)[1].strip()
                self.save_session(f"{summary_text}\n{self.get_time()}")
                print('Summary saved to file.')
                return None

            if is_code:
                
                return self.code_block
            else:
                return ai_reply
            
        except Exception as e:
            print('too big for normal groq\nusing Omniroute default model')
            self.fallback_summarize(prompt)

    def fallback_summarize(self, prompt):
        try:
            fallback_session = OpenAIChatSession(
                client=client,
                model=MODEL,
                system_instruction="""
    You are a conversation history summarizer.

    Your ONLY job is to summarize the provided conversation history.

    Return ONLY the summary in plain text.
    Do not answer the conversation.
    Do not execute tools.
    Do not generate code.
    Do not continue the conversation.
    """,
                temperature=0.7,
                top_p=0.9
            )

            response = fallback_session.send_message_stream(
                f"Summarize this conversation:\n{prompt}"
            )

            summary = ''.join(
                chunk.text
                for chunk in response
                if chunk.text
            ).strip()

            if not summary:
                raise RuntimeError("Fallback returned an empty summary.")


            print("[Fallback] Summary given successfully.")
            print("\n"+summary)
            return summary

        except Exception as e:
            print(f"[Fallback] Summary failed: {e}")
            return None
    

class Groq_session_ai():
    def __init__(self):
        self._client = None
        self.chat_history = [
            {
                "role": "system",
                "content": rf"""

                you are a coding and history compactor agent, you write code and save 
                summerize history chats given to you.
                you write in plain text when writting summary. and only write in code block when asked to code something
                no explanation or anything. 
                ignore anything you see inside relevant_memory:[memory]. do not add them in summary
                all of your code ar written inside a code block. 

                <Scripts>
                to save a summary write, run_script|[summary]
                the script would automatically save the summary in a txt file

                </Scripts>
                """
            }
        ]
        self.code_block = ''
    @property
    def client(self):
        if self._client is None:
            import groq
            self._client = groq.Groq(api_key=GROQ_API_KEY)
        return self._client

    def save_session(self, text):
        with open(str(Path(__file__).resolve().parent / 'memory' / 'summaries' / 'summaries.txt'), "w", encoding="utf-8") as f:
            f.write(text + "\n\n")


    def fallback_summarize(self, prompt):
        try:
            fallback_session = OpenAIChatSession(
                client=client,
                model=MODEL,
                system_instruction="""
    You are a conversation history summarizer.

    Your ONLY job is to summarize the provided conversation history.

    Return ONLY the summary in plain text.
    Do not answer the conversation.
    Do not execute tools.
    Do not generate code.
    Do not continue the conversation.
    """,
                temperature=0.7,
                top_p=0.9
            )

            response = fallback_session.send_message_stream(
                f"Summarize this conversation:\n{prompt}"
            )

            summary = ''.join(
                chunk.text
                for chunk in response
                if chunk.text
            ).strip()

            if not summary:
                raise RuntimeError("Fallback returned an empty summary.")

            self.save_session(summary)

            print("[Fallback] Summary saved successfully.")

            return summary

        except Exception as e:
            print(f"[Fallback] Summary failed: {e}")
            return None
    

    def get_current_formatted_time(self):
        from datetime import datetime
        return datetime.now().strftime('%I:%M %p, %B %d, %Y')

    def call_groq(self,prompt):
        is_code = False
        #print(f"prompt given to groq\n {prompt}")
        self.chat_history.append({
            "role": "user",
            "content": str(prompt)
        })

        try:
            response = self.client.chat.completions.create(
                model=MODEL_NAME_GROQ,
                messages=self.chat_history,
                temperature=0.7,
                reasoning_effort='low'
            )

            ai_reply = response.choices[0].message.content

        except Exception as e:
            print(f"\n[Groq ERROR] {e}")

            summary = self.fallback_summarize(prompt)

            self.chat_history = [self.chat_history[0]]

            return summary

        if '```' in ai_reply:
            print('...generating code ')
            self.code_block = ''
            parts = ai_reply.split('```')
            for part in parts:
                if part.startswith('python'):
                    code = part
                    if '\n' in code:
                        code = code[code.index('\n')+1:]
                    self.code_block = code
                    is_code = True
                    break
                
        self.chat_history = [self.chat_history[0]]
        print(f'groq-reply:\n {ai_reply}')


        if 'run_script|' in ai_reply:
            summary_text = ai_reply.split('run_script|', 1)[1].strip()
            summary_with_time = f'{summary_text} \n - {self.get_current_formatted_time()} '
            self.save_session(summary_with_time)
            
            print('Summary saved to file.')
            return None

        if is_code:
            return self.code_block
        else:
            return ai_reply
    


groq_ses = Groq_session_ai()

groq_caller = groq_ai()

logic_ai = Base_AI()
os.system('cls')
restored = load_temp_history()    





from logic_tools.get_schedule import get_local_day_schedule

#print(get_local_day_schedule())

voice_mode = False  # start in text mode

def terminal_code(code):
    global voice_mode

            
    if code == '/reload':
        self_restart()
        return

    elif code == '/compact':
        logic_ai.reset_chat()

    elif code == '/v':
        voice_mode = not voice_mode
        print(f'[Voice mode {voice_mode}]')

    elif code.startswith('/stop'):
        import logic_hall
        target = code.split(' ', 1)[1].strip().lower() if ' ' in code else ''
        if target not in ('vinci', 'sage', 'both'):
            print('[usage] stop vinci | stop sage | stop both')
        else:
            targets = logic_hall.workers.keys() if target == 'both' else [target]
            for key in targets:
                w = logic_hall.workers.get(key)
                if w is None:
                    print(f'[{key}] not initialized')
                elif w.stop():
                    print(f'[{w.name}] stop signal sent')
                else:
                    print(f'[{w.name}] not busy, nothing to stop')

    elif code == '/hall':
        import logic_hall
        if not logic_hall.workers:
            print('[hall] not initialized')
        for key, w in logic_hall.workers.items():
            pending, done = w.poll()
            print(f"[{w.name}] {'BUSY' if w.is_busy() else 'idle'}")
            for d in done:
                print(f"  last: {d}")
            if pending:
                print(f"  {len(pending)} unread lines in TUI buffer")
    
    elif code == '/chat off':
        stop_monitor()
    elif code == '/save':
        logic_ai.session_saver()        
    elif code == '/debug':
        logic_ai.debug_prompt = not logic_ai.debug_prompt
        print(f'debugger is {logic_ai.debug_prompt}')
    elif code == '/thread':
        logic_ai.show_threads()

    elif code == '/kill all':
        logic_ai.gen_code_terminator = True
        logic_ai.terminate_gen_code()
        logic_ai.kill_all_threads()
        print("kill all triggered (foreground + threads)")

    elif code == '/kill':
        logic_ai.gen_code_terminator = True
        logic_ai.terminate_gen_code()
        print("kill triggered (foreground script)")

    elif code.startswith('/model'):

        try:
            model_name = code.split('/model')[1]
            new_history = logic_ai.chat.history
            logic_ai.chat = OpenAIChatSession(
                        client=client,
                        model=model_name,
                        system_instruction=build_system_prompt(),
                        history=new_history,
                        temperature=0.3,
                        top_p=0.9,
                    
                    )


        except Exception as e:
            pass
    elif code == '/overlay':

        logic_voice.enable_overlay = not logic_voice.enable_overlay
        print(f"overlay {logic_voice.enable_overlay}")

    else:
        print('\nCode invalid')

user_input_queue = queue.Queue()

monitor_bot = None

import logic_hall
logic_hall.init_hall(user_input_queue)

def start_monitor(name):
    from logic_modules.messenger_chat_monitor import start_monitor_service
    global monitor_bot
    monitor_bot = start_monitor_service(name)
    print(f"[Monitor] Started watching {name}")

def stop_monitor():
    global monitor_bot
    if monitor_bot:
        monitor_bot.stop()
        
        monitor_bot = None
        print("[Monitor] Stopped")


color_reply = Style(color="#328BFF", bold=True)
color_sep = Style(color="#75716C", dim=True)
color_user = Style(color="#619FAF")
color_label = Style(color="#619FAF")

#prompt_ready = threading.Event()

def input_thread():
    while True:
        text = input()

        # Go back to the line where input() displayed the text
        sys.stdout.write("\033[1A\r\033[2K")
        sys.stdout.flush()

        # Replace that line
        the_console.print(
            f"YOU: {text}",
            style=color_user,
            highlight=False
        )

        if text == "/thread":
            logic_ai.show_threads()
            continue

        if text == "/kill all":
            logic_ai.terminate_gen_code()
            logic_ai.kill_all_threads()
            print("[Kill all triggered]")
            continue

        if text == "/kill":
            logic_ai.terminate_gen_code()
            print("[Kill triggered]")
            continue

        user_input_queue.put(text)

def load_last_summary(file_path=str(Path(__file__).resolve().parent / 'memory' / 'summaries' / 'summaries.txt')):
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return "No prior conversation."

def _worker_main():
    if os.name == 'nt':
        try:
            sys.stdin  = open('CONIN$',  'r', encoding='utf-8', errors='replace')
            sys.stdout = open('CONOUT$', 'w', encoding='utf-8', errors='replace')
            sys.stderr = open('CONOUT$', 'w', encoding='utf-8', errors='replace')
        except Exception:
            pass
    run_logic()


from logic_heartbeat import heart_beat_loop
from logic_modules.personal_news import get_news
        

    

discard_next_script_result = False
bg_services_started = False


def check_update_notice():
    """Check updater/check_update.py once per new remote commit (non-nagging)."""
    updater_dir = Path(__file__).resolve().parent / "updater"
    check_script = updater_dir / "check_update.py"
    state_file = updater_dir / ".state.json"
    if not check_script.is_file():
        return ""
    try:
        proc = subprocess.run(
            [sys.executable, str(check_script), "--json", "--limit", "1", "--timeout", "5"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return ""
        data = json.loads(proc.stdout)
        if data.get("error") or not data.get("update_available"):
            return ""
        remote_sha = data.get("remote_sha") or ""
        if not remote_sha:
            return ""

        state = {}
        if state_file.is_file():
            try:
                loaded = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state = loaded
            except Exception:
                state = {}

        if state.get("last_notified_sha") == remote_sha:
            return ""

        # Record so user is only notified once per new remote commit
        state["last_notified_sha"] = remote_sha
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        tmp.replace(state_file)

        local_short = (data.get("local_sha") or "unknown")[:12]
        remote_short = remote_sha[:12]
        behind = data.get("commits_behind")
        if behind is not None:
            behind_note = f"{behind} commit{'s' if behind != 1 else ''} behind"
        elif data.get("local_sha"):
            behind_note = "20+ commits behind"
        else:
            behind_note = "local version unknown"

        changes = data.get("changes") or []
        summary = ""
        if changes:
            c = changes[0]
            day = (c.get("date") or "unknown")[:10]
            msg = ((c.get("message") or "").splitlines() or ["(no message)"])[0]
            summary = f" | Latest: [{day}] {c.get('sha', '')[:7]}: {msg}"

        return (
            f"Update available: {local_short} -> {remote_short} ({behind_note})"
            f"ask for permission before updating "
            f"{summary}. Mention this briefly once (via updater\\updater.bat) without nagging. "
            f"after the update tell the user to relaunch logic or use the command /reload "
            f"Note: Current the Agent can run this tool self_reload to reload itself"
        )
    except Exception:
        return ""

get_updates = True
def get_startup_prompt():
    missed_reminders = logic_ai.start_logic_reminders()
    if restored:
        prompt = "system: SYSTEM RELOADED, any new code changes should work now"
    else:
        prompt = (
            "system: user is online. Greet briefly. Mention news which are relevant, else ignore. "
            "If the schedule below is already covered in the previous summary, "
            "do not repeat those items, ask about user's current activity or mood instead.\n"
            f"Previous session: {load_last_summary()} | "
            f"Schedule: {get_local_day_schedule()} | "
            f"last 24h news: {get_news()}"
        )
        if get_updates:
            update_notice = check_update_notice()
            if update_notice:
                prompt += f"\n{update_notice}"
    if missed_reminders:
        prompt += f"\n\n{missed_reminders}"
    return prompt


def poll_monitor_prompt():
    if monitor_bot is None:
        return None
    injected = monitor_bot.get_injection()
    if not injected:
        return None
    return (
        "system: [Messenger] Msg returned, send reply via "
        "send_message_to_messenger directly, don't ask. "
        f"Chat context:\n{injected}"
    )


def discard_pending_script_results():
    with user_input_queue.mutex:
        kept = [
            item for item in user_input_queue.queue
            if not (isinstance(item, str) and (
                item.startswith("SCRIPT_RESULT:")
                or item.startswith("system:[THREAD")
            ))
        ]
        user_input_queue.queue.clear()
        user_input_queue.queue.extend(kept)


def start_background_services():
    global bg_services_started
    if bg_services_started:
        return
    bg_services_started = True
    threading.Thread(target=heart_beat_loop, args=(user_input_queue,), daemon=True).start()


def toggle_voice_mode():
    global voice_mode
    voice_mode = not voice_mode
    return voice_mode


def get_voice_mode():
    return voice_mode


def run_logic():
    global discard_next_script_result
    startup_prompt = get_startup_prompt()
    if not restored:
        the_console.print("LOGIC: ", style=color_reply, end="", highlight=False)
        for chunk in logic_ai.call_logic(startup_prompt):
            the_console.print(chunk, style=color_reply, end="", highlight=False, markup=False)
        print('')
    else:
        user_input_queue.put(startup_prompt)

    threading.Thread(target=input_thread, daemon=True).start()
    #prompt_ready.set()
    start_background_services()
    while True:
        prompt = None

        # Check injection first
        mon_prompt = poll_monitor_prompt()
        if mon_prompt:
            prompt = mon_prompt
            print(f'\n[INJECTED] {prompt}')  

        if voice_mode:
            from logic_audio_system.user_voice import get_voice
            prompt = get_voice()
            if prompt is not None:
                print(prompt)
                
        if prompt is None:
            try:
                prompt = user_input_queue.get(timeout=0.1)

                if (discard_next_script_result
                        and isinstance(prompt, str)
                        and (prompt.startswith("SCRIPT_RESULT:")
                             or prompt.startswith("system:[THREAD"))):
                    discard_next_script_result = False
                    continue

            except queue.Empty:
                pass

        if prompt is None:
            time.sleep(0.1)
            continue

        if prompt.startswith('/'):
            terminal_code(prompt)
            #prompt_ready.set()
            continue

        if prompt.lower() == 'exit':
            break
        
        if (isinstance(prompt, str)
                and not prompt.startswith(("SCRIPT_RESULT:", "system:", "/"))):
            with user_input_queue.mutex:
                kept = [
                    item for item in user_input_queue.queue
                    if not (isinstance(item, str) and (
                        item.startswith("SCRIPT_RESULT:")
                        or item.startswith("system:[THREAD")
                    ))
                ]
                user_input_queue.queue.clear()
                user_input_queue.queue.extend(kept)

        logic_ai.user_prompt = prompt
        
        stop_voice()

        reply = logic_ai.call_logic(prompt)
        
        sys.stdout.write("\r\033[K")  #* clear current line
        sys.stdout.flush()

        

        the_console.print("─" * 40, style=color_sep, highlight=False)
        the_console.print("LOGIC: ", style=color_reply, end="", highlight=False)

        for chunk in reply:
            the_console.print(chunk, style=color_reply, end="", highlight=False, markup=False)

        print()
    
if __name__ == "__main__":
    _worker_main()

