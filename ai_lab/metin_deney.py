"""Çok dilli bir modelle basit cümle benzerliği deneyi."""

import os
from pathlib import Path

# Model dosyalarını projenin içindeki klasörden kullan. İlk çalıştırmada
# dosyalar yoksa Sentence Transformers bunları Hugging Face üzerinden indirir.
LAB = Path(__file__).resolve().parent
os.environ["HF_HOME"] = str(LAB / "models" / "huggingface")

from sentence_transformers import SentenceTransformer

MODEL_ADI = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"


def main():
    model = SentenceTransformer(MODEL_ADI, device="cpu")
    cumleler = [
        "The train leaves in twenty minutes.",
        "Tren yirmi dakika içinde kalkıyor.",
        "The weather is beautiful today.",
        "Evet.",
        "Yes.",
        "Kapıyı aç",
        "Kapıyı açmaa",
        "Don't open the door",
        "Close the door",
        "Kapıyı açma",
    ]

    # Her cümleyi sayılardan oluşan bir vektöre dönüştürür.
    vektorler = model.encode(cumleler, normalize_embeddings=True)
    print(f"Her cümlenin vektör boyutu: {len(vektorler[0])}")

    # Normalize edilmiş vektörlerin nokta çarpımı kosinüs benzerliğidir.
    for aciklama, ilk, ikinci in [
        ("Çeviri", 0, 1),
        ("İlgisiz cümle", 0, 2),
        ("Evet / Yes", 3, 4),
        ("Negatif", 5, 6),
        ("Negatif İngilizce", 6, 7),
        ("Negatif İngilizce Alternatif", 6, 8),
        ("Negatif Düzgün yazım", 5, 9)
    ]:
        benzerlik = float(vektorler[ilk] @ vektorler[ikinci])
        print(f"\n{aciklama}: {benzerlik:.3f}")
        print(f"  {cumleler[ilk]}\n  {cumleler[ikinci]}")


if __name__ == "__main__":
    main()
