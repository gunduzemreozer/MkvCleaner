"""Ana uygulama ile ayrı Python ortamı arasında yalnızca JSON taşınır."""
import json
import sys
from dataclasses import asdict

from ai_lab.eslestir import match
from ai_lab.ses import Listener
from subtitle_sync import Cue, words
from sync_decision import Observation, decide


def observe(en, tr, duration, pairs, listener):
    rows = []
    for scene in range(24):
        lo, hi = duration*scene//24, duration*(scene+1)//24
        # Sınırın iki tarafındaki örnekler birbirine en az 60 saniye uzak.
        candidates = [p for p in pairs if lo+30000 < en[p[0]].start < hi-30000
                      and len(words(en[p[0]].text)) >= 4]
        def priority(p):
            i, end, j, stop, score, margin = p
            gap = en[i].start-en[i-1].end if i else 1000
            return (end-i == stop-j == 1, gap >= 450, score+min(.2, margin))
        for i, _, j, *_ in sorted(candidates, key=priority, reverse=True)[:4]:
            measured = listener.measure(en[i])
            if measured:
                rows.append(Observation(scene, tr[j].start, en[i].start, *measured))
                break
    return rows


def evaluate(movie, audio, duration, en, tr, name="e5", device="cpu"):
    pairs = match(en, tr, name, device)
    if not pairs:
        return [], [], decide([])
    rows = observe(en, tr, duration, pairs, Listener(movie, audio))
    return pairs, rows, decide(rows)


if __name__ == "__main__":
    data = json.load(sys.stdin)
    pairs, rows, result = evaluate(data["movie"], data["audio"], data["duration"],
                                   *[[Cue(**c) for c in data[key]] for key in ("en", "tr")])
    print(json.dumps(dict(count=len(pairs), rows=list(map(asdict, rows)), result=asdict(result))))
