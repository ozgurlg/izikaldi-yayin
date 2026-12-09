"""İzi Kaldı · Instagram bulut paylaşımı (GitHub Actions, ozgurlg/izikaldi-yayin).

Her 10 dakikada bir çalışır. kuyruk/*.json içinde saati gelmiş, durumu "bekliyor" olan bölümü
Instagram'a Reels olarak paylaşır (AI etiketi açık, kapak kapak.jpg), sonra dosyayı günceller ve
GitHub'daki geçici video/kapak dosyalarını siler. Bilgisayar kapalı olsa da çalışır.

Kuyruk dosyası (yayin.py yazar):
  {"bolum": "...", "zaman": "2026-12-10T17:00:00Z", "aciklama": "...", "video": "<adres>",
   "kapak": "<adres>", "varliklar": ["ad.mp4", "ad.jpg"], "durum": "bekliyor", "deneme": 0}

Çift paylaşım koruması: paylaşmadan önce hesabın son gönderilerinde aynı açıklama aranır.
Hesap/izin/anahtar hatasında yeniden denenmez (TEKNIK.md hata kuralı): durum "hata" olur.
Gizli değerler ortam değişkeninden gelir (META_SAYFA_ANAHTARI, IG_ID); hiçbir yere yazılmaz.
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

GRAPH = "https://graph.facebook.com/v24.0"
KUYRUK = Path(__file__).resolve().parent / "kuyruk"
DEPO = os.environ.get("GITHUB_REPOSITORY", "ozgurlg/izikaldi-yayin")
TOK = os.environ.get("META_SAYFA_ANAHTARI", "")
IG = os.environ.get("IG_ID", "")
KALICI_KODLAR = {190, 200, 10, 102, 104, 4, 17, 32, 613, 368}   # anahtar, izin, kilit, sınır: yeniden deneme yok
EN_COK_DENEME = 3


class MetaHatasi(Exception):
    def __init__(self, kod, mesaj):
        super().__init__(f"Meta hatası {kod}: {mesaj}")
        self.kod = kod


def api(yontem, adres, **kw):
    y = requests.request(yontem, adres, timeout=120, **kw)
    try:
        v = y.json()
    except ValueError:
        raise MetaHatasi(y.status_code, "beklenmeyen yanıt")
    if "error" in v:
        h = v["error"]
        raise MetaHatasi(h.get("code"), f"{h.get('error_subcode')}: {h.get('message')}"[:300])
    return v


def zaten_paylasildi(aciklama):
    """Son 10 gönderide aynı açıklamanın ilk 80 karakteri var mı (yarıda kalan çalıştırmaya karşı)."""
    son = api("GET", f"{GRAPH}/{IG}/media", params={"fields": "id,caption,permalink,timestamp",
                                                     "limit": 10, "access_token": TOK}).get("data", [])
    bas = aciklama.strip()[:80]
    return next((m for m in son if (m.get("caption") or "").strip()[:80] == bas), None)


def paylas(k):
    var = zaten_paylasildi(k["aciklama"])
    if var:
        return var["id"], var.get("permalink", ""), "önceden paylaşılmış bulundu"
    veri = {"media_type": "REELS", "video_url": k["video"], "caption": k["aciklama"],
            "share_to_feed": "true", "is_ai_generated": "true", "access_token": TOK}
    if k.get("kapak"):
        veri["cover_url"] = k["kapak"]
    elif k.get("kapak_ani") is not None:
        veri["thumb_offset"] = str(int(float(k["kapak_ani"]) * 1000))
    kap = api("POST", f"{GRAPH}/{IG}/media", data=veri)["id"]
    for _ in range(60):
        d = api("GET", f"{GRAPH}/{kap}", params={"fields": "status_code,status", "access_token": TOK})
        if d.get("status_code") == "FINISHED":
            break
        if d.get("status_code") in ("ERROR", "EXPIRED"):
            raise MetaHatasi("islenemedi", str(d.get("status"))[:200])
        time.sleep(10)
    else:
        raise MetaHatasi("zaman", "Meta videoyu 10 dakikada işlemedi")
    yayin = api("POST", f"{GRAPH}/{IG}/media_publish", data={"creation_id": kap, "access_token": TOK})["id"]
    try:
        bag = api("GET", f"{GRAPH}/{yayin}", params={"fields": "permalink", "access_token": TOK}).get("permalink", "")
    except Exception:
        bag = ""
    return yayin, bag, "paylaşıldı"


def varlik_sil(adlar):
    kalan = []
    for ad in adlar:
        r = subprocess.run(["gh", "release", "delete-asset", "gecici", ad, "--repo", DEPO, "-y"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            kalan.append(ad)
    return kalan


def main():
    if not TOK or not IG:
        sys.exit("META_SAYFA_ANAHTARI ya da IG_ID tanımlı değil (depo ayarları → Secrets).")
    simdi = datetime.now(timezone.utc)
    for yol in sorted(KUYRUK.glob("*.json")):
        k = json.loads(yol.read_text(encoding="utf-8"))
        if k.get("durum") != "bekliyor":
            continue
        saat = datetime.fromisoformat(k["zaman"].replace("Z", "+00:00"))
        if saat > simdi:
            print(f"{k['bolum']}: bekliyor ({k['zaman']})")
            continue
        print(f"{k['bolum']}: saati geldi, paylaşılıyor")
        k["deneme"] = k.get("deneme", 0) + 1
        try:
            kimlik, bag, not_ = paylas(k)
            k.update({"durum": "paylasildi", "kimlik": kimlik, "baglanti": bag, "not": not_,
                      "paylasim": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})
            kalan = varlik_sil(k.get("varliklar", []))
            if kalan:
                k["silinemeyen"] = kalan
            print(f"{k['bolum']}: {not_} {bag}")
        except MetaHatasi as h:
            kalici = h.kod in KALICI_KODLAR or k["deneme"] >= EN_COK_DENEME
            k["son_hata"] = str(h)
            if kalici:
                k["durum"] = "hata"
            print(f"{k['bolum']}: {'GİTMEDİ, BEKLEMEDE' if kalici else 'olmadı, sonraki turda yeniden'} · {h}")
        except requests.RequestException as h:
            k["son_hata"] = f"ağ: {type(h).__name__}"
            if k["deneme"] >= EN_COK_DENEME:
                k["durum"] = "hata"
            print(f"{k['bolum']}: ağ hatası · {type(h).__name__}")
        yol.write_text(json.dumps(k, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
