# Yerel yapay zekâ denemeleri

Bu klasör öğrenme ve prototip içindir. Deneysel motor menü 4 ve 5 için bağlanmıştır.

- `metin_deney.py`: İngilizce ve Türkçe cümlelerin vektörlerini karşılaştırır.
- `requirements.txt`: Python paketlerinin sürümleri.
- `.venv/`: Projeye özel Python ortamı; Git'e eklenmez.
- `models/huggingface/`: Hugging Face üzerinden indirilen metin modeli önbelleği.
- `models/torch/`: PyTorch üzerinden indirilen ses hizalama modeli önbelleği.

Model dosyaları ve ortam büyüktür; Git bunları takip etmez. Model ağırlıkları
ilk kullanımda internetten indirilir, sonrasında yerel olarak kullanılabilir.
Metin deneyi cümleleri modele yerel olarak verir; Ollama kullanmaz.

## Kurulum (macOS)

Proje kökünde, Python 3.10 kullanarak:

```bash
python3.10 -m venv ai_lab/.venv
ai_lab/.venv/bin/python -m pip install -r ai_lab/requirements.txt
```

## Metin deneyi

```bash
ai_lab/.venv/bin/python ai_lab/metin_deney.py
```

Dosyadaki `cumleler` listesini değiştirerek denemeler yapabilirsiniz.
Benzerlik kesinlik yüzdesi değildir; kısa veya tekrarlanan replikleri tek
başına eşleşme kanıtı kabul etmek güvenilir değildir.

`ses.py` ses örneğini hizalar. Ölçüm toleransı henüz elle doğrulanmamıştır.

## Filmle karşılaştırma deneyi

`python -m ai_lab.kabul_deneyi` komutunu `ai_lab/.venv/bin/python` ile proje kökünden çalıştırın. Bu deney `The Bucket List (2007).mkv` ile filmden çıkarılmış `bucket.en.srt` ve `bucket.tr.srt` dosyalarını okur. Sonuçları `kabul_sonuclari.json` dosyasına kaydeder. Bu dosya her model ve senaryonun sahne ölçümlerini, düzeltme kararını ve süreyi içerir.

Türkçe kopyalara bilinen kaymalar eklenir. Kopyaların temel aldığı altyazının sesle birebir doğru olduğu bu deneyle kanıtlanmış değildir. `uncertainty_ms` elle seçilmiş bir toleranstır, ölçüm güven aralığı olarak kalibre edilmemiştir. Bu nedenle rapor gerçek ses başlangıcının kesin hatası olarak yorumlanmamalıdır. `before_ms` ve `after_ms` bağımsız sahnelerde toleransı aşan medyan farkı gösterir. Deneysel motor menülerde kullanılmadan önce manuel dinleme ve bağımsız zaman etiketleriyle doğrulanmalıdır.

12 Aralık denemesinde MiniLM temiz kopyada yanlış bir replik eşleştirdi ve altı senaryoda da kararı reddetti. E5, temiz kopyayı değiştirmedi ve +1500 ms kopya için −1427 ms önerdi. E5 +300 ms kopyayı değiştirmedi, −300 ms kopyada ilk sürüm +373 ms önerdi. Bu bulgudan sonra 500 ms altındaki düzeltmeler için güvenli durma eklendi. JSON dosyasındaki `ilk_karar` o deneydeki karar, `result` ise aynı kayıtlı ölçümlerden güncel kuralla hesaplanan karardır. Bu ikinci hesaplamanın süresi film üzerinden yeniden çalıştırma süresi değildir. Aralık tahminleri elle dinlenmediği için ilk kopyanın gerçek temizliği ve 300 ms algılama doğruluğu kanıtlanmış değildir.
