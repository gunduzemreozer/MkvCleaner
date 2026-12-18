"""MMS ile sesi hizala. Yalnızca ilk harfin akustik zamanını kullan."""
import re
import subprocess
from statistics import median

import numpy as np
import torch
import torchaudio

from subtitle_sync import words


class Listener:
    def __init__(self, movie, audio_index):
        self.movie, self.index = movie, audio_index
        self.bundle = torchaudio.pipelines.MMS_FA
        self.model = self.bundle.get_model().eval()
        self.tokenize = self.bundle.get_tokenizer()
        self.align = self.bundle.get_aligner()

    @torch.inference_mode()
    def measure(self, cue):
        tokens = re.findall("[a-z]+", " ".join(words(cue.text)))
        if len(tokens) < 4 or cue.end - cue.start > 8000:
            return None
        start = max(0, cue.start - 1800)
        raw = subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-ss", str(start/1000),
            "-i", str(self.movie), "-t", str((cue.end-start+1600)/1000),
            "-map", f"0:a:{self.index}", "-ar", "16000", "-ac", "1",
            "-af", "aresample=async=1:first_pts=0", "-f", "f32le", "-"],
            capture_output=True, check=True, timeout=60).stdout
        audio = torch.from_numpy(np.frombuffer(raw, dtype="<f4").copy())
        if audio.numel() < 16000:
            return None
        # İki farklı kesitte aynı başlangıç bulunuyor mu? * çevre seslerini kapsar.
        estimates = []
        for trim in (0, 6400):
            clip = audio[trim:len(audio)-trim]
            emission, _ = self.model(clip[None])
            spans = self.align(emission[0], self.tokenize(["*", *tokens, "*"]))[1:-1]
            first = spans[0][0]
            scores = [s.score for word in spans for s in word]
            if first.score < .15 or median(scores) < .35 or first.start < 3:
                return None
            estimates.append(start + trim/16 + first.start*20)
        spread = abs(estimates[0]-estimates[1])
        if spread > 180:
            return None
        # Harf tepe noktası, gerçek ses başlangıcından sapabilir.
        return round(median(estimates)), round(200 + spread/2)
