"""İndirim Takip: Steam ve Wraith Esports indirimlerini indirimler.json'a kaydeder."""

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

CIKTI = Path(__file__).with_name("indirimler.json")

# Steam'de on binlerce indirim olabiliyor; telefon zorlanmasın diye sınır var.
STEAM_LIMIT = int(os.getenv("STEAM_LIMIT", "2000"))
STEAM_URL = "https://store.steampowered.com/search/results/"
WRAITH_SITE = "https://wraithesports.com"


def oturum_olustur():
    """Geçici hatalarda otomatik tekrar deneyen HTTP oturumu."""
    oturum = requests.Session()
    tekrar = Retry(total=4, backoff_factor=3,
                   status_forcelist=[429, 500, 502, 503, 504])
    oturum.mount("https://", HTTPAdapter(max_retries=tekrar))
    oturum.headers.update({
        "User-Agent": "Mozilla/5.0 (compatible; IndirimTakip/1.0)",
        "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
    })
    return oturum


def fiyat_coz(metin):
    """'$59.99 USD', '1.199,00 TL' gibi metinleri sayıya çevirir."""
    eslesme = re.search(r"\d[\d.,]*", metin or "")
    if not eslesme:
        return None
    sayi = eslesme.group().rstrip(".,")
    ondalik = re.search(r"[.,](\d{1,2})$", sayi)
    if ondalik:
        tam = re.sub(r"[.,]", "", sayi[:ondalik.start()])
        return float(f"{tam}.{ondalik.group(1)}")
    return float(re.sub(r"[.,]", "", sayi))


# ---------------------------------------------------------------- STEAM

def steam_sayfa_coz(html):
    urunler = []
    for satir in BeautifulSoup(html, "html.parser").select("a.search_result_row"):
        baslik = satir.select_one("span.title")
        blok = satir.select_one("[data-price-final]")
        eski = satir.select_one(".discount_original_price")
        if not (baslik and blok and eski):
            continue

        oran = int(blok.get("data-discount") or 0)
        yeni_fiyat = int(blok["data-price-final"]) / 100
        eski_fiyat = fiyat_coz(eski.get_text())
        if oran <= 0 or eski_fiyat is None:
            continue

        kimlik = (satir.get("data-ds-bundleid")
                  or satir.get("data-ds-packageid")
                  or satir.get("data-ds-appid"))
        link = satir.get("href", "").split("?")[0]
        if not kimlik or not link:
            continue
        tur = link.split("/")[3] if link.count("/") > 3 else "app"

        gorsel = ""
        img = satir.select_one("img")
        if img:
            # srcset varsa daha net olan 2x görseli al
            secenekler = [p.split()[0] for p in img.get("srcset", "").split(",") if p.strip()]
            gorsel = secenekler[-1] if secenekler else img.get("src", "")

        urunler.append({
            "id": f"steam-{tur}-{kimlik}",
            "kaynak": "Steam",
            "baslik": baslik.get_text(strip=True),
            "kategori": "Oyun" if tur == "app" else "Oyun Paketi",
            "eski_fiyat": eski_fiyat,
            "yeni_fiyat": yeni_fiyat,
            "indirim_orani": oran,
            "para_birimi": "USD",  # Steam Türkiye mağazası USD kullanıyor
            "link": link,
            "gorsel": gorsel,
        })
    return urunler


def steam_cek(oturum):
    urunler = {}
    baslangic = 0
    while len(urunler) < STEAM_LIMIT:
        yanit = oturum.get(STEAM_URL, timeout=30, params={
            "query": "", "start": baslangic, "count": 100,
            "specials": 1, "infinite": 1, "cc": "tr", "l": "turkish",
            "sort_by": "Reviews_DESC",  # önce iyi değerlendirilen oyunlar
        })
        yanit.raise_for_status()
        veri = yanit.json()
        html = veri.get("results_html", "")
        if "search_result_row" not in html:
            break
        for urun in steam_sayfa_coz(html):
            urunler[urun["id"]] = urun
        baslangic += 100
        if baslangic >= veri.get("total_count", 0):
            break
        time.sleep(1.5)  # Steam'i yormayalım
    return list(urunler.values())[:STEAM_LIMIT]


# ---------------------------------------------------------------- WRAITH

# Sıra önemli: ilk eşleşen kategori kazanır.
KATEGORILER = [
    ("Mouse Aksesuarı", ["skate", "grip tape", "dongle"]),
    ("Mousepad", ["mousepad", "mouse pad"]),
    ("Klavye Aksesuarı", ["keycap", "tuş takimi", "bilek desteği", "wrist rest"]),
    ("Klavye", ["klavye", "keyboard", "keypad"]),
    ("Mouse", ["mouse"]),
    ("Kulaklık ve Ses", ["kulaklik", "iem", "headset", "mikrofon", "dac", "hoparlör"]),
    ("Monitör", ["monitör", "monitor"]),
    ("Oyun Kolu", ["oyun kolu", "gamepad", "controller"]),
    ("Klavye Aksesuarı", ["switch"]),
    ("Masa ve Koltuk", ["masa", "koltuk", "stand"]),
]


def sadelestir(metin):
    return metin.replace("İ", "i").replace("I", "i").lower().replace("ı", "i")


def kategori_bul(baslik, urun_turu=""):
    for metin in (sadelestir(baslik), sadelestir(urun_turu)):
        for kategori, kelimeler in KATEGORILER:
            # \b: kelime başından eşleşsin ("iem" başka kelimenin içinde sayılmasın)
            if any(re.search(r"\b" + re.escape(k), metin) for k in kelimeler):
                return kategori
    return "Diğer"


def wraith_urun_coz(urun):
    """Stoktaki en yüksek indirimli seçeneği döndürür; indirim yoksa None."""
    en_iyi = None
    for secenek in urun.get("variants", []):
        if not secenek.get("available"):
            continue
        yeni = float(secenek.get("price") or 0)
        eski = float(secenek.get("compare_at_price") or 0)
        if yeni <= 0 or eski <= yeni:
            continue
        oran = round((eski - yeni) / eski * 100)
        if en_iyi is None or oran > en_iyi[0]:
            en_iyi = (oran, eski, yeni)

    if en_iyi is None or en_iyi[0] < 1:
        return None

    oran, eski, yeni = en_iyi
    gorseller = urun.get("images") or []
    return {
        "id": f"wraith-{urun['id']}",
        "kaynak": "Wraith Esports",
        "baslik": urun["title"].strip(),
        "kategori": kategori_bul(urun["title"], urun.get("product_type") or ""),
        "eski_fiyat": eski,
        "yeni_fiyat": yeni,
        "indirim_orani": oran,
        "para_birimi": "TRY",
        "link": f"{WRAITH_SITE}/products/{urun['handle']}",
        "gorsel": gorseller[0]["src"] if gorseller else "",
    }


def wraith_cek(oturum):
    urunler = {}
    for sayfa in range(1, 41):  # en fazla 10.000 ürün
        yanit = oturum.get(f"{WRAITH_SITE}/products.json", timeout=30,
                           params={"limit": 250, "page": sayfa})
        yanit.raise_for_status()
        liste = yanit.json()["products"]
        if not liste:
            break
        for ham in liste:
            urun = wraith_urun_coz(ham)
            if urun:
                urunler[urun["id"]] = urun
        time.sleep(1)
    return list(urunler.values())


# ---------------------------------------------------------------- ANA AKIŞ

# 2. adımda yeni siteler buraya eklenecek.
KAYNAKLAR = {"Steam": steam_cek, "Wraith Esports": wraith_cek}


def eski_veriyi_oku():
    try:
        return json.loads(CIKTI.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def main():
    oturum = oturum_olustur()
    onceki = eski_veriyi_oku()
    tum_urunler, durumlar, basarili = [], {}, 0

    for ad, fonksiyon in KAYNAKLAR.items():
        try:
            urunler = fonksiyon(oturum)
            if not urunler:
                raise RuntimeError("Hiç indirimli ürün bulunamadı (site yapısı değişmiş olabilir)")
            durumlar[ad] = {"durum": "basarili", "urun_sayisi": len(urunler)}
            basarili += 1
            print(f"{ad}: {len(urunler)} indirim bulundu")
        except Exception as hata:
            # Bir site bozulursa diğeri etkilenmesin; eski verisi korunsun.
            urunler = [u for u in onceki.get("urunler", []) if u.get("kaynak") == ad]
            durumlar[ad] = {"durum": "hata", "urun_sayisi": len(urunler)}
            print(f"::warning::{ad} çekilemedi: {hata}")
        tum_urunler.extend(urunler)

    if basarili == 0:
        print("::error::Hiçbir kaynaktan veri alınamadı; dosya değiştirilmedi.")
        sys.exit(1)

    tum_urunler.sort(key=lambda u: (-u["indirim_orani"], u["baslik"].lower(), u["id"]))

    if onceki.get("urunler") == tum_urunler and onceki.get("kaynaklar") == durumlar:
        print("Değişiklik yok.")
        return

    sonuc = {
        "guncellenme": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "toplam": len(tum_urunler),
        "kaynaklar": durumlar,
        "urunler": tum_urunler,
    }
    CIKTI.write_text(json.dumps(sonuc, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"Toplam {len(tum_urunler)} ürün kaydedildi.")


if __name__ == "__main__":
    main()
