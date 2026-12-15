"""Voice messages -> text with a local Whisper (faster-whisper, CPU). Nothing leaves the machine.

Install once:  python -m pip install --user faster-whisper "av>=14,<16"
The model loads on the first voice message and is unloaded after `voice_idle_minutes` of silence.
"""
import logging
import threading
import time

log = logging.getLogger("relay.voice")


class Transcriber:
    def __init__(self, cfg):
        self.model_name = cfg.get("voice_model") or "small"
        self.language = cfg.get("voice_language") or "ru"
        self.idle = int(cfg.get("voice_idle_minutes", 15)) * 60
        self.model = None
        self.last_used = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._unloader, daemon=True).start()

    @staticmethod
    def available():
        try:
            import faster_whisper  # noqa: F401
            return True
        except ImportError:
            return False

    def transcribe(self, path):
        with self.lock:
            if self.model is None:
                from faster_whisper import WhisperModel
                t = time.time()
                self.model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
                log.info("whisper %s loaded in %.1fs", self.model_name, time.time() - t)
            self.last_used = time.time()
            segments, info = self.model.transcribe(str(path), language=self.language, vad_filter=True, beam_size=1)
            text = " ".join(s.text.strip() for s in segments).strip()
            self.last_used = time.time()
            log.info("voice %.1fs -> %d chars", info.duration, len(text))
            return text

    def _unloader(self):
        while True:
            time.sleep(60)
            with self.lock:
                if self.model is not None and time.time() - self.last_used > self.idle:
                    self.model = None
                    log.info("whisper unloaded (idle)")
