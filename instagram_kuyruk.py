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

Şifreli kayıt ("sifreli": true, 2026-12-21; ayrıntı ../video_sifre.py): video ve kapak depoda AES-256-GCM ile şifreli
durur, yayın anında VIDEO_SIFRE_ANAHTARI ile çözülür. Çözülmüş video ve kapak yalnız paylaşım sürerken (birkaç dakika)
rastgele adla açık durur; Meta adresten çeker, iş bitince ya da hata olunca hemen silinir. Adres vermeden yükleme
(resumable upload) bu Meta uygulamasında çalışmıyor: 2026-12-07 denemelerinin hepsi 400 döndü.
"""
import base64
import hashlib
import json
import os
import re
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
SIFRE = os.environ.get("VIDEO_SIFRE_ANAHTARI", "")
_COZULEN = {}   # bölüm → çözülmüş video baytları (onay denetimi indirir, paylaşım aynı baytları gönderir)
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


def yeni_bolum(ad):
    """Onaylı parmak izi gerektiren kayıt mı. Açıkça eski bölüm (bolum-N, N<81; uN, N<5) değilse EVET: adı boş ya da
    tanınmayan kayıt güvenli tarafta kalır (bakım denetimi, Codex). Kural yayın onayı kuralıyla aynı."""
    import re as _re
    ad = (ad or "").strip().lower()
    m = _re.fullmatch(r"bolum-(\d+)(?:-[\w-]+)?", ad)
    if m:
        return int(m.group(1)) >= 81
    m = _re.fullmatch(r"u(\d+)(?:-[\w-]+)?", ad)
    if m:
        return int(m.group(1)) >= 5
    return True


class OnayHatasi(Exception):
    pass


# Ed25519 onay imzası (2026-12-21, kullanıcı: "Özel anahtar bilgisayardan çıkmadan Ed25519 ile doğrulama çözümünü
# yerelde hazırla ve test et."). Kullanıcının onayı bilgisayarda özel anahtarla imzalanır (is_kaydi.py); kuyruk
# kaydı imzalı onayı "onay" alanında taşır. Bulut yalnız AÇIK anahtarı bilir (bu klasördeki onay_acik_anahtar.pem):
# depoya yazabilen biri sha'yı değiştirip sahte kayıt koyamaz, çünkü imzayı üretemez.
# Açık anahtar dosyası depoda yoksa imza denetimi atlanır (geçiş dönemi: bugünkü kuyruk aynen çalışır); dosya
# depoya konduğu andan sonra yeni bölümde imzasız kayıt paylaşılmaz.
ACIK_ANAHTAR = Path(__file__).resolve().parent / "onay_acik_anahtar.pem"
IMZA_SURUM = "izi-kaldi-onay-2"
GECERLI_KIM = {"kullanici-terminal", "kullanici-panel"}


def imza_denetle(k, beklenen_sha):
    if not ACIK_ANAHTAR.exists():
        return
    import base64
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    o = k.get("onay")
    if not isinstance(o, dict):
        raise OnayHatasi("yeni bölümde imzalı kullanıcı onayı (onay) yok")
    if o.get("ne") != "video" or o.get("kim") not in GECERLI_KIM or (o.get("sha256") or "").lower() != beklenen_sha:
        raise OnayHatasi("onay kaydı bu videoya ait değil")
    metin = json.dumps([IMZA_SURUM, k.get("bolum"), o["ne"], str(o.get("dosya", "")).replace("\\", "/"), o["sha256"],
                        o["kim"], o.get("zaman")], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        acik = serialization.load_pem_public_key(ACIK_ANAHTAR.read_bytes())
        acik.verify(base64.b64decode(o.get("imza") or "", validate=True), metin)
    except (InvalidSignature, ValueError, TypeError) as h:
        raise OnayHatasi(f"onay imzası geçersiz ({type(h).__name__})")


def onay_denetle(k):
    """Bakım 2026-12-21: paylaşmadan hemen önce. Kuyruğa yazılan onaylı parmak izi (video_sha256) indirilen videoyla
    karşılaştırılır. Yeni bölümde alan yoksa, video indirilemezse ya da tutmazsa paylaşılmaz. Eski bölüm (alan yok) eskisi gibi."""
    if not yeni_bolum(k.get("bolum")):
        return   # eski bölüm: eskisi gibi (B53, B62, B65, B67 bekleyenleri dahil)
    beklenen = (k.get("video_sha256") or "").lower()
    if not beklenen:
        raise OnayHatasi("yeni bölümde onaylı video parmak izi (video_sha256) yok")
    imza_denetle(k, beklenen)
    if k.get("sifreli"):
        veri = coz_indir(k["video"], k["bolum"])
        if hashlib.sha256(veri).hexdigest() != beklenen:
            raise OnayHatasi("kuyruktaki video onaylanan sürümle aynı değil (parmak izi tutmadı)")
        _COZULEN[k["bolum"]] = veri
        return
    h = hashlib.sha256()
    with requests.get(k["video"], stream=True, timeout=300) as y:
        if y.status_code != 200:
            raise OnayHatasi(f"video doğrulama için indirilemedi ({y.status_code})")
        for parca in y.iter_content(1 << 20):
            h.update(parca)
    if h.hexdigest() != beklenen:
        raise OnayHatasi("kuyruktaki video onaylanan sürümle aynı değil (parmak izi tutmadı)")


def coz_indir(adres, bolum):
    """Şifreli varlığı indirip çözer. Anahtar yoksa, dosya kurcalanmışsa ya da başka bölümünse OnayHatasi."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if not SIFRE:
        raise OnayHatasi("VIDEO_SIFRE_ANAHTARI tanımlı değil; şifreli video çözülemez")
    y = requests.get(adres, timeout=300)
    if y.status_code != 200:
        raise OnayHatasi(f"şifreli dosya indirilemedi ({y.status_code})")
    try:
        return AESGCM(base64.b64decode(SIFRE)).decrypt(y.content[:12], y.content[12:], bolum.encode("utf-8"))
    except (InvalidTag, ValueError) as h:
        raise OnayHatasi(f"şifreli dosya çözülemedi ({type(h).__name__})")


def gecici_ac(veri, uzanti, acilan):
    """Çözülmüş dosyayı yalnız paylaşım süresince açık varlık olarak koyar. Ad, yüklemeden ÖNCE `acilan`a yazılır ki
    yükleme yarıda kalsa da silinsin. Dönüş: herkese açık adres."""
    import secrets
    import tempfile
    ad = secrets.token_hex(8) + uzanti
    acilan.append(ad)
    with tempfile.TemporaryDirectory() as td:
        yol = Path(td) / ad
        yol.write_bytes(veri)
        r = subprocess.run(["gh", "release", "upload", "gecici", str(yol), "--repo", DEPO], capture_output=True, text=True)
    if r.returncode != 0:
        raise MetaHatasi("yukleme", f"geçici dosya yüklenemedi: {r.stderr.strip()[:200]}")
    return f"https://github.com/{DEPO}/releases/download/gecici/{ad}"


def paylas(k):
    """Paylaşır. Şifreli kayıtta açılan geçici dosyalar başarıda da hatada da hemen silinir."""
    acilan = []
    try:
        return _paylas(k, acilan)
    finally:
        kalan = varlik_sil(acilan)
        if kalan:   # silinemeyen, paylaşımdan sonraki temizlikte yeniden denenir
            k.setdefault("varliklar", []).extend(kalan)


def _paylas(k, acilan):
    var = zaten_paylasildi(k["aciklama"])
    if var:
        return var["id"], var.get("permalink", ""), "önceden paylaşılmış bulundu"
    video, kapak = k["video"], k.get("kapak")
    if k.get("sifreli"):
        cozulen = _COZULEN.get(k["bolum"])
        if cozulen is None:
            raise MetaHatasi("onay", "çözülmüş video yok (onay denetimi atlanmış)")
        try:
            kapak = gecici_ac(coz_indir(kapak, k["bolum"]), ".jpg", acilan) if kapak else kapak
        except OnayHatasi as h:
            raise MetaHatasi("kapak", str(h))
        video = gecici_ac(cozulen, ".mp4", acilan)
    veri = {"media_type": "REELS", "caption": k["aciklama"], "video_url": video,
            "share_to_feed": "true", "is_ai_generated": "true", "access_token": TOK}
    if kapak:
        veri["cover_url"] = kapak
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
            onay_denetle(k)
        except (OnayHatasi, requests.RequestException) as h:
            k["durum"] = "hata"
            k["son_hata"] = f"onay: {h}"[:300]
            print(f"{k['bolum']}: GİTMEDİ, ONAY DOĞRULANAMADI · {h}")
            yol.write_text(json.dumps(k, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            continue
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
