"""Sahne bazında sıfır, sabit fark ve doğrusal kayma arasında seçim."""
from dataclasses import dataclass
from statistics import median


@dataclass(frozen=True)
class Observation:
    scene: int
    time_ms: int         # Türkçe satır
    reference_ms: int    # İngilizce satır
    onset_ms: int        # MMS ilk harf
    uncertainty_ms: int

    @property
    def delta(self):
        return self.reference_ms - self.time_ms

    def error(self, correction):
        # Yazının konuşmadan biraz erken görünmesine izin ver.
        return max(0, abs(self.onset_ms - self.time_ms - correction) - self.uncertainty_ms)


@dataclass(frozen=True)
class Decision:
    status: str
    scale: float = 1.0
    delay_ms: int = 0
    conflict_scenes: tuple[int, ...] = ()
    before_ms: float | None = None
    after_ms: float | None = None


def decide(rows):
    # 24 sabit zaman dilimi. Her dilimden tek ölçüm, tek sayılar doğrulama.
    train = [r for r in rows if r.scene % 2 == 0]
    test = [r for r in rows if r.scene % 2]
    if any(len(group) < 5 or {r.scene//8 for r in group} != {0, 1, 2}
           for group in (train, test)):
        return Decision("insufficient")
    before = median(r.error(0) for r in test)
    def reject(bad):
        return Decision("conflict", conflict_scenes=tuple(r.scene for r in bad),
                        before_ms=before, after_ms=before)

    # Sesle uyuşmayan referans üzerinden yeni dosya üretme.
    bad = [r for r in rows if r.error(r.delta) > 500]
    if bad:
        return reject(bad)
    if all(abs(r.delta) <= 400 and r.error(0) <= 550 for r in rows):
        return Decision("unchanged", before_ms=before, after_ms=before)

    # İngilizce gösterim zamanını hedefle. Sesin ilk harfine zorla yaslama.
    delay = median(r.delta for r in train)
    slopes = [(b.delta-a.delta)/(b.time_ms-a.time_ms) for a in train for b in train
              if b.time_ms-a.time_ms > 60000]
    slope = median(slopes) if slopes else 0
    intercept = median(r.delta-slope*r.time_ms for r in train)
    fixed = median(abs(r.delta-delay) for r in train)
    drift = median(abs(r.delta-intercept-slope*r.time_ms) for r in train)
    if fixed <= drift + 120:
        slope, intercept = 0, delay
    delay = round(intercept)

    def shift(r):
        return round(slope*r.time_ms + delay)

    # Bir kesme veya basamak, film geneline yayılan düzeltmeyle gizlenmesin.
    bad = [r for r in rows if abs(r.delta-shift(r)) > 400
           or r.error(shift(r)) > r.error(0) + 100]
    if bad or abs(slope) > .05 or abs(delay) > 45000:
        return reject([r for r in rows if abs(r.delta) > 400] or bad)
    # 300 ms düzeyi bağımsız olarak kalibre edilmedi.
    if max(abs(delay), abs(slope * max(r.time_ms for r in rows) + delay)) < 500:
        return Decision("insufficient", before_ms=before, after_ms=before)
    gains = [r.error(0)-r.error(shift(r)) for r in test]
    if median(gains) < 250 or sum(g > 100 for g in gains) < len(test)*.6:
        return reject([r for r in rows if abs(r.delta) > 400])
    return Decision("correct", 1+slope, delay, (), before,
                    median(r.error(shift(r)) for r in test))
