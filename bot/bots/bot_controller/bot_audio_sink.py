"""M.O.M: one PulseAudio output per bot.

All bots run in one worker container and share its PulseAudio server. Without this, every bot's Chrome plays into the same
default output and every screen recording picks up the sound of all meetings running at that moment. Each bot process gets
its own null sink: Chrome (started later by this process) plays into it through PULSE_SINK, and the recorder's ffmpeg reads
only that sink's monitor through PULSE_SOURCE. If the sink cannot be made, the bot records as before (shared output)."""

import logging
import os
import re
import subprocess
import uuid

logger = logging.getLogger(__name__)
PREFIX = "mombot"


def _pactl(*args):
    r = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError(f"pactl {args[0]} failed: {r.stderr.strip()[:200]}")
    return r.stdout


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def remove_stale():
    """unload sinks left by bot processes that are gone, or by an earlier bot of this same process"""
    for line in _pactl("list", "short", "modules").splitlines():
        m = re.match(rf"(\d+)\s+module-null-sink\s+.*sink_name={PREFIX}_(\d+)_", line)
        if m and (int(m.group(2)) == os.getpid() or not _alive(int(m.group(2)))):
            try:
                _pactl("unload-module", m.group(1))
            except Exception as e:
                logger.warning(f"Could not remove old bot sound output: {e}")


class BotAudioSink:
    def __init__(self):
        self.name = None
        self.module = None
        os.environ.pop("PULSE_SINK", None)  # the worker process is reused for later bots
        try:
            remove_stale()
            name = f"{PREFIX}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
            self.module = _pactl("load-module", "module-null-sink", f"sink_name={name}", "rate=48000", "channels=2").strip()
            self.name = name
            os.environ["PULSE_SINK"] = name
            logger.info(f"Bot has its own sound output: {name}")
        except Exception as e:
            logger.error(f"Bot sound output could not be made, recording uses the shared output: {e}")

    def capture_env(self):
        """environment for the recorder's ffmpeg: listen to this bot's output only"""
        return {**os.environ, "PULSE_SOURCE": f"{self.name}.monitor"} if self.name else None

    def pulse_name(self):
        return self.name or "@DEFAULT_SINK@"

    def close(self):
        if not self.name:
            return
        if os.environ.get("PULSE_SINK") == self.name:
            os.environ.pop("PULSE_SINK")
        try:
            _pactl("unload-module", self.module)
        except Exception as e:
            logger.warning(f"Could not remove bot sound output: {e}")
        self.name = self.module = None
