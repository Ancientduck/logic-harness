# sitecustomize.py - loaded automatically by scripts LOGIC runs.
# Streams spinner/progress frames of captured subprocess.run() calls live to
# the console (marked with \x1e = display-only) and strips them from the
# captured text. Falls back to the normal subprocess.run on anything unusual.
try:
    import codecs
    import locale
    import re
    import subprocess as _sp
    import sys
    import threading

    _M = "\x1e"
    _SPIN = re.compile(r"^[\s\-\\|/]*$")
    _BAR = re.compile(r"[\u2580-\u259f\u2588\u2591-\u2593]|\u00e2(?:\u20ac|\u2013|\u2014|\u0080)")
    _SIZE = re.compile(r"^\s*[\d.]+\s*[KMG]?B\s*/\s*[\d.]+\s*[KMG]?B\s*$", re.I)
    _PCT = re.compile(r"^\s*\d{1,3}\s*%\s*$")
    _lock = threading.Lock()

    def _junk(line):
        return bool(line.strip()) and bool(
            _SPIN.match(line) or _BAR.search(line) or _SIZE.match(line) or _PCT.match(line))

    def _emit(frame):
        if not _junk(frame):
            return
        try:
            with _lock:
                sys.stdout.write(_M + frame.strip() + "\n")
                sys.stdout.flush()
        except Exception:
            pass

    _orig_run = _sp.run

    def _run(*popenargs, input=None, capture_output=False, timeout=None, check=False, **kw):
        out_pipe = capture_output or kw.get("stdout") is _sp.PIPE
        if (not out_pipe or input is not None or timeout is not None
                or (capture_output and ("stdout" in kw or "stderr" in kw))):
            return _orig_run(*popenargs, input=input, capture_output=capture_output,
                             timeout=timeout, check=check, **kw)
        kw = dict(kw)
        if capture_output:
            kw["stdout"] = _sp.PIPE
            kw["stderr"] = _sp.PIPE
        t1 = kw.pop("text", None)
        t2 = kw.pop("universal_newlines", None)
        enc = kw.pop("encoding", None)
        err = kw.pop("errors", None)
        text = bool(t1 or t2 or enc or err)

        proc = _sp.Popen(*popenargs, **kw)
        bufs = {"out": [], "err": []}

        def pump(stream, key, live):
            dec = codecs.getincrementaldecoder("utf-8")("replace")
            pend = ""
            while True:
                chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
                if not chunk:
                    break
                bufs[key].append(chunk)
                if live:
                    pend += dec.decode(chunk)
                    parts = re.split(r"[\r\n]", pend)
                    pend = parts.pop()
                    for p in parts:
                        _emit(p)
            if live and pend:
                _emit(pend)

        threads = []
        if proc.stdout is not None:
            threads.append(threading.Thread(target=pump, args=(proc.stdout, "out", True), daemon=True))
        if proc.stderr is not None:
            threads.append(threading.Thread(target=pump, args=(proc.stderr, "err", False), daemon=True))
        for t in threads:
            t.start()
        try:
            rc = proc.wait()
        except BaseException:
            proc.kill()
            raise
        for t in threads:
            t.join()

        def finish(key, stream, strip):
            if stream is None:
                return None
            data = b"".join(bufs[key])
            if not text:
                return data
            s = data.decode(enc or locale.getpreferredencoding(False), err or "strict")
            s = s.replace("\r\n", "\n").replace("\r", "\n")
            if strip:
                s = "\n".join(l for l in s.split("\n") if not _junk(l))
            return s

        out = finish("out", proc.stdout, True)
        er = finish("err", proc.stderr, False)
        if check and rc:
            raise _sp.CalledProcessError(rc, proc.args, output=out, stderr=er)
        return _sp.CompletedProcess(proc.args, rc, out, er)

    _sp.run = _run
except Exception:
    pass
