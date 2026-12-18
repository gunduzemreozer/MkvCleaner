"""Gerçek filmde deney. Sonuçları JSON olarak kaydeder; kullanıcı medyasını değiştirmez."""
import json
import time
from dataclasses import asdict
from pathlib import Path
from statistics import median
from ai_lab.motor import evaluate
from subtitle_sync import Cue, read_srt

MOVIE = Path('ai_lab/The Bucket List (2007).mkv')
DURATION = 5824192

def shifted(cues, kind):
    def delta(t):
        return {'clean': 0, 'plus300': 300, 'minus300': -300, 'plus1500': 1500,
                'drift': round(2000*t/DURATION), 'second_half': 2000 if t >= DURATION/2 else 0}[kind]
    return [Cue(max(0,c.start+delta(c.start)), max(1,c.end+delta(c.end)), c.text) for c in cues]

def main():
    en, original = (read_srt(Path('ai_lab/bucket.'+lang+'.srt')) for lang in ('en','tr'))
    report=[]
    for model in ('mini', 'e5'):
        for case in ('clean','plus300','minus300','plus1500','drift','second_half'):
            start=time.monotonic()
            pairs,rows,decision=evaluate(MOVIE,0,DURATION,en,shifted(original,case),model)
            record=dict(model=model,case=case,seconds=round(time.monotonic()-start,2),matches=len(pairs),
                        result=asdict(decision), observations=[asdict(row) for row in rows])
            report.append(record)
            Path('ai_lab/kabul_sonuclari.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
            print(model,case,record['seconds'],decision,flush=True)
if __name__=='__main__': main()
