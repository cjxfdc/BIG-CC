"""Local rotating diagnostics. Never serialize arguments, paths, request URLs or secrets."""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
import threading
import time

_log = logging.getLogger('agentchat.events')
_log.propagate = False
_lock = threading.Lock()
_recent = {}


def configure(directory):
    with _lock:
        if _log.handlers:
            return
        try:
            directory = Path(directory) / 'logs'
            directory.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(directory/'desktop.jsonl', encoding='utf-8',
                                          maxBytes=2*1024**2, backupCount=3, delay=True)
            _log.addHandler(handler)
        except OSError:
            _log.addHandler(logging.StreamHandler())


def failure():
    kind, _, tb = sys.exc_info()
    if not kind:
        return
    while tb and tb.tb_next:
        tb = tb.tb_next
    caller = sys._getframe(1)
    key = (os.path.basename(caller.f_code.co_filename), caller.f_lineno, kind.__name__)
    now = time.monotonic()
    with _lock:
        last, muted = _recent.get(key, (-60, 0))
        if now-last < 10:
            _recent[key] = (last, muted+1)
            return
        if len(_recent) >= 512:
            _recent.clear()
        _recent[key] = (now, 0)
    _log.warning(json.dumps(dict(ts=int(time.time()*1000), module=key[0], line=key[1],
                                 handler=caller.f_code.co_name, error=key[2], suppressed=muted,
                                 origin=os.path.basename(tb.tb_frame.f_code.co_filename) if tb else '',
                                 at=tb.tb_lineno if tb else 0)))
