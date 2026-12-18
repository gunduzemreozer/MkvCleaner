"""Zaman damgası kullanmadan iki dilde aynı repliği ara."""
import os
from collections import Counter
from pathlib import Path

import numpy as np

LAB = Path(__file__).resolve().parent
os.environ["HF_HOME"] = str(LAB / "models/huggingface")
os.environ["HF_HUB_OFFLINE"] = "1"
os.environ["TORCH_HOME"] = str(LAB / "models/torch")

from sentence_transformers import SentenceTransformer
from subtitle_sync import words

MODELS = {"mini": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
          "e5": "intfloat/multilingual-e5-small"}


def phrases(cues):
    lines = [" ".join(words(c.text)) for c in cues]
    spans = []
    for i, line in enumerate(lines):
        if not line:
            continue
        spans.append((i, i + 1, line))
        if (i + 1 < len(lines) and lines[i+1]
                and cues[i+1].start - cues[i].end < 1200):
            spans.append((i, i + 2, line + " " + lines[i+1]))
    counts = Counter(s for _, _, s in spans)
    return [(i, end, s) for i, end, s in spans
            if counts[s] == 1 and len(s) >= 14 and len(set(s.split())) >= 3]


def match(en, tr, name="mini", device="cpu"):
    left, right = phrases(en), phrases(tr)
    if min(len(left), len(right)) < 6:
        return []
    model = SentenceTransformer(MODELS[name], device=device, local_files_only=True,
                                trust_remote_code=False)
    prefix = "query: " if name == "e5" else ""
    def encode(spans):
        return model.encode([prefix + s for _, _, s in spans],
                            normalize_embeddings=True, show_progress_bar=False)

    a, b = encode(left), encode(right)
    multi = np.array([end-i == 2 for i,end,_ in left])
    joined = np.array([end-i == 2 for i,end,_ in right])
    # Her İngilizce aday için en yakın Türkçe adayı bul. Tersi de tutmalı.
    # Parçalar halinde hesaplayarak tüm puan tablosunu bellekte tutmuyoruz.
    best = np.full(len(right), -np.inf)
    reverse = np.zeros(len(right), dtype=int)
    choices = []
    for start in range(0, len(left), 128):
        scores = a[start:start+128] @ b.T
        scores[np.ix_(multi[start:start+128], joined)] = -1
        col = scores.argmax(axis=0)
        values = scores.max(axis=0)
        reverse[values > best] = start + col[values > best]
        best = np.maximum(best, values)
        for k, row in enumerate(scores):
            j = int(row.argmax())
            i, end, s = left[start+k]
            t, stop, _ = right[j]
            score = float(row[j])
            if score < (0.85 if name == "e5" else 0.68) or end-i == stop-t == 2:
                continue
            # Aynı satırı içeren alternatif bölünmeler ayrı rakip sayılmaz.
            row[max(0,j-4):j+5] = -1
            margin = score - float(row.max())
            if margin >= (0.018 if name == "e5" else 0.05):
                choices.append((start+k, j, (i, end, t, stop, score, margin)))
    return ordered([p for i, j, p in choices if reverse[j] == i])


def ordered(pairs):
    # En yüksek toplam puanlı zincir. Aynı satırı iki kere kullanma.
    totals, prev = [], []
    for k, (i, _, j, _, score, _) in enumerate(pairs):
        total, parent = max(((totals[h], h) for h in range(k)
                             if pairs[h][1] <= i and pairs[h][3] <= j), default=(0, -1))
        totals.append(total + score)
        prev.append(parent)
    chain = []
    k = int(np.argmax(totals)) if totals else -1
    while k >= 0:
        chain.append(pairs[k])
        k = prev[k]
    return chain[::-1]
