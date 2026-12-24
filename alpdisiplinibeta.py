import asyncio
import websockets
import json
import math
import os
import time
import traceback
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

# --- Sunucu Ayarları ---
HOST = '0.0.0.0'
PORT = 8765
CONNECTED_CLIENTS = set()

# Bir parkurda en fazla 4 ara kapı (5 sektör) olabilir; bitiş her zaman son kapıdan sonra gelir.
MAKS_KAPI = 4
MAKS_DONUS = 200
MAKS_PARKUR = 30
KAPI_ETIKETLERI = tuple(f"Kapı {i}" for i in range(1, MAKS_KAPI + 1))
ETIKET_SIRASI = {**{ad: i for i, ad in enumerate(KAPI_ETIKETLERI, 1)}, "Bitiş": MAKS_KAPI + 1}

# İlk açılışta oluşturulan parkur profilleri (kumandadan düzenlenebilir)
VARSAYILAN_PARKURLAR = (
    {"id": "p1", "ad": "Büyük Slalom", "donus": 40, "kapilar": [10, 20]},
    {"id": "p2", "ad": "Slalom", "donus": 55, "kapilar": [14, 28, 42]},
)
# Profil özelliğinden önce koşulmuş kayıtlar için: 3 sektörlü, adı bilinmeyen parkur
ESKI_PARKUR = {"id": "", "ad": "", "donus": 40, "kapilar": [10, 20]}

# TV'de elle açılan grafikler. Tam ekran olanlar koşu sırasında açılamaz.
TV_GRAFIKLERI = ("baslik", "hava", "podyum", "sonuc")
TV_TAM_EKRAN = ("podyum", "sonuc")
TV_BILGI_ALANLARI = ("baslik", "yer", "hava", "sicaklik", "kar")

# Ceza durumları: DNF (bitiremedi), DSQ (diskalifiye), DNS (start almadı)
CEZA_DURUMLARI = ("DNF", "DSQ", "DNS")

# Güvenilir (onaylı) komutlar: istemci bunları onay (ack) gelene kadar yeniden gönderir.
# Bu komutlar yarış durumunu değiştirir; her birinden sonra durum diske kaydedilir.
GUVENILIR_KOMUTLAR = {'ekle', 'start_signal', 'start_signal_tur_2', 'lap_signal', 'finish_signal', 'reset_all',
                      'ceza', 'ceza_kaldir', 'kosu_iptal', 'reset_geri_al',
                      'parkur_kaydet', 'parkur_sil', 'parkur_sec', 'tv_bilgi'}

# Tekrar gönderilen mesajların ikinci kez işlenmemesi için: msg_id -> verilen cevap
ISLENEN_MESAJLAR = OrderedDict()
ISLENEN_MESAJ_LIMITI = 5000
ISLENEN_MESAJ_KAYIT_LIMITI = 500  # Diske yazılan son N mesaj kimliği (yeniden başlatmada tekrar koruması)

# --- Kalıcı Kayıt ---
KAYIT_DOSYASI = Path(__file__).resolve().with_name("yaris_kaydi.json")
PARKUR_DOSYASI = KAYIT_DOSYASI.with_name("parkur_profilleri.json")  # Profiller Reset'ten etkilenmez
YEDEK_KLASORU = KAYIT_DOSYASI.parent / "yedekler"
KAYIT_SURUMU = 1

ISIM_MAKS_UZUNLUK = 60
ACIKLAMA_MAKS_UZUNLUK = 120


def _santisaniyeye(saniye):
    """
    Saniyeyi tamsayı santisaniyeye çevirir. FIS kuralına uygun olarak YUVARLAMAZ, KESER
    (ör. 40.239 sn -> 40.23). Ekrandaki kronometre de keserek gösterdiği için iki değer aynı çıkar.
    Önce milisaniyeye çevrilir ve küçük bir pay eklenir: 16.56 * 1000 kayan noktada
    16559.999... çıkabildiği için doğrudan kesmek 16.55 verirdi.
    """
    if saniye <= 0:
        return 0
    milisaniye = math.floor(saniye * 1000 + 1e-6)
    return int(milisaniye // 10)


def _guvenli_float(deger):
    """Sayıya çevrilebiliyorsa float, değilse None döndürür (hatalı veri bağlantıyı koparmasın)."""
    if deger is None or isinstance(deger, bool):
        return None
    try:
        sonuc = float(deger)
    except (TypeError, ValueError):
        return None
    if sonuc != sonuc or sonuc in (float('inf'), float('-inf')):  # NaN / sonsuz
        return None
    return sonuc


def _tamsayi(deger):
    """Tam sayıya çevrilebiliyorsa int, değilse None (bool ve ondalık kabul edilmez)."""
    f = _guvenli_float(deger)
    return int(f) if f is not None and f == int(f) else None


def parkur_dogrula(d):
    """Parkur verisini denetler. (parkur, None) veya (None, hata metni) döndürür."""
    if not isinstance(d, dict):
        return None, "geçersiz parkur verisi"
    ad = " ".join(str(d.get("ad") or "").split())[:40]
    donus = _tamsayi(d.get("donus"))
    ham_kapilar = d.get("kapilar")
    if donus is None or not 2 <= donus <= MAKS_DONUS:
        return None, f"dönüş sayısı 2 ile {MAKS_DONUS} arasında olmalı"
    if not isinstance(ham_kapilar, (list, tuple)) or not 1 <= len(ham_kapilar) <= MAKS_KAPI:
        return None, f"sektör sayısı 2 ile {MAKS_KAPI + 1} arasında olmalı"
    kapilar = [_tamsayi(k) for k in ham_kapilar]
    if any(k is None for k in kapilar):
        return None, "kapı dönüşleri tam sayı olmalı"
    if any(a >= b for a, b in zip([0] + kapilar, kapilar + [donus])):
        return None, "kapılar artan sırada ve bitişten önce olmalı"
    return {"id": str(d.get("id") or "")[:40], "ad": ad, "donus": donus, "kapilar": kapilar}, None


# --- Yarışçı Veri Yapısı ---
class Yarismaci:
    """Tek bir yarışçının zaman verilerini tutar. Tüm süreler artık TAMSAYI SANTİSANİYE (0.01s) olarak saklanır."""

    def __init__(self, yarismaci_id, isim, numara, aciklama=""):
        self.id = yarismaci_id
        self.isim = isim
        self.numara = numara
        self.aciklama = aciklama
        self.baslangic_zamani = None
        # ara_zamanlar formatı: (Kümülatif, Etiket, ToplamFark, Tur, SektörSüresi, SektörFarkı) - hepsi santisaniye
        self.ara_zamanlar = []
        self.durum = "HAZIR"  # HAZIR, AKTIF, BEKLEMEDE, TAMAMLANDI, DISKALIFIYE

        self.tur_1_suresi = 0  # Tamsayı Santisaniye
        self.aktif_tur = 1
        self.tur_2_suresi = 0  # Tamsayı Santisaniye
        self.toplam_sure = 0  # Tamsayı Santisaniye
        self.tur_2_baslangic_zamani = None

        # Ceza (DNF/DSQ/DNS) bilgisi: hangi turda verildi ve geri alınabilmesi için önceki durum
        self.ceza_turu = None
        self.ceza_oncesi = None

    # Kalıcı kayıt / geri alma için tüm durum alanları
    ALANLAR = ("durum", "aktif_tur", "baslangic_zamani", "tur_2_baslangic_zamani",
               "tur_1_suresi", "tur_2_suresi", "toplam_sure", "ceza_turu")

    def durum_kopyasi(self):
        d = {alan: getattr(self, alan) for alan in self.ALANLAR}
        d["ara_zamanlar"] = [list(t) for t in self.ara_zamanlar]
        return d

    def durumu_geri_yukle(self, d):
        for alan in self.ALANLAR:
            if alan in d:
                setattr(self, alan, d[alan])
        self.ara_zamanlar = [tuple(t) for t in d.get("ara_zamanlar", [])]

    def sozluge(self):
        d = self.durum_kopyasi()
        d.update({"id": self.id, "isim": self.isim, "numara": self.numara, "aciklama": self.aciklama,
                  "ceza_oncesi": self.ceza_oncesi})
        return d

    @classmethod
    def sozlukten(cls, d):
        y = cls(str(d["id"]), d["isim"], int(d["numara"]), d.get("aciklama", ""))
        y.durumu_geri_yukle(d)
        y.ceza_oncesi = d.get("ceza_oncesi")
        return y

    def guncel_toplam_suresi(self):
        """
        Anlık geçen süreyi Tamsayı Santisaniye cinsinden döndürür.
        """
        if self.durum == "AKTIF":
            if self.aktif_tur == 1 and self.baslangic_zamani:
                anlik_santisaniye = _santisaniyeye(time.time() - self.baslangic_zamani)
                return anlik_santisaniye
            elif self.aktif_tur == 2 and self.tur_2_baslangic_zamani:
                tur_2_anlik_santisine = _santisaniyeye(time.time() - self.tur_2_baslangic_zamani)
                return self.tur_1_suresi + tur_2_anlik_santisine

        if self.durum == "TAMAMLANDI" and self.toplam_sure > 0:
            return self.toplam_sure

        if self.tur_1_suresi > 0:
            return self.tur_1_suresi

        return 0


# --- Yarış Yöneticisi Sınıfı ---
class YarisYoneticisi:
    """Yarışçıları ve yarış durumunu yönetir."""

    def __init__(self):
        self.yarismacilar = {}
        self.siradaki_numara = 1
        # Parkur profilleri (kütüphane) ve bu yarışın turlarında kullanılan parkurların KOPYALARI.
        # tur_parkurlari[2] None ise 2. tur, 1. turun parkurunu kullanır.
        self.parkurlar = {p["id"]: dict(p) for p in VARSAYILAN_PARKURLAR}
        self.tur_parkurlari = {1: self._ilk_parkur(), 2: None}
        # TV başlık / hava bilgisi (tüm ekranlarda ortak). Hiç girilmediyse None.
        self.tv_bilgi = None

    # --- Parkur profilleri ---

    def _ilk_parkur(self):
        return dict(next(iter(self.parkurlar.values())))

    def tur_parkuru(self, tur):
        """Turda kullanılan parkur (2. tur için ayrıca seçilmediyse 1. turunki)."""
        return (self.tur_parkurlari[2] if tur == 2 else None) or self.tur_parkurlari[1]

    def tur_kapilari(self, tur):
        return KAPI_ETIKETLERI[:len(self.tur_parkuru(tur)["kapilar"])]

    def tur_basladi(self, tur):
        """Bu turda en az bir koşu başladı mı? (Başladıysa o turun parkuru kilitlidir.)"""
        def kostu(d):
            return bool(d) and ((d["durum"] == "AKTIF" and d["aktif_tur"] == tur)
                                or any(r[3] == tur for r in d["ara_zamanlar"]))
        return any(kostu({"durum": y.durum, "aktif_tur": y.aktif_tur, "ara_zamanlar": y.ara_zamanlar})
                   or kostu(y.ceza_oncesi) for y in self.yarismacilar.values())

    def parkur_sec(self, tur, parkur_id):
        """Tura parkur atar. 2. turda parkur_id boşsa 1. turla aynı parkur kullanılır."""
        tur = _tamsayi(tur)
        if tur not in (1, 2):
            return "Hata: Geçersiz tur."
        if self.tur_basladi(tur):
            return f"Hata: {tur}. tur başladığı için parkuru değiştirilemez."
        if not parkur_id and tur == 2:
            self.tur_parkurlari[2] = None
            return "Parkur seçildi: 2. tur, 1. turla aynı."
        parkur = self.parkurlar.get(str(parkur_id))
        if not parkur:
            return "Hata: Parkur profili bulunamadı."
        self.tur_parkurlari[tur] = dict(parkur)
        return f"Parkur seçildi: {tur}. tur {parkur['ad']}."

    def _parkur_turlari(self, parkur_id):
        """Bu profili kullanan turlar."""
        return [t for t in (1, 2) if self.tur_parkuru(t)["id"] == parkur_id]

    def parkur_kaydet(self, veri):
        """Yeni profil ekler veya (id verilmişse) var olanı günceller."""
        parkur, hata = parkur_dogrula(veri)
        if hata:
            return f"Hata: Parkur kaydedilmedi, {hata}."
        if not parkur["ad"]:
            return "Hata: Parkur adı boş olamaz."
        pid = parkur["id"]
        if any(p["ad"].casefold() == parkur["ad"].casefold() and p["id"] != pid for p in self.parkurlar.values()):
            return f"Hata: '{parkur['ad']}' adında bir parkur zaten var."
        if pid:
            if pid not in self.parkurlar:
                return "Hata: Parkur profili bulunamadı."
            if any(self.tur_basladi(t) for t in self._parkur_turlari(pid)):
                return f"Hata: '{self.parkurlar[pid]['ad']}' bu yarışta koşulduğu için düzenlenemez (önce Reset)."
        else:
            if len(self.parkurlar) >= MAKS_PARKUR:
                return f"Hata: En fazla {MAKS_PARKUR} parkur profili olabilir."
            no = 1
            while f"p{no}" in self.parkurlar:
                no += 1
            pid = parkur["id"] = f"p{no}"

        yeni = {**self.parkurlar, pid: parkur}
        hata = parkurlari_yaz(yeni)
        if hata:
            return hata
        self.parkurlar = yeni
        self._acik_turlari_tazele()
        return f"Parkur kaydedildi: {parkur['ad']}."

    def parkur_sil(self, parkur_id):
        parkur = self.parkurlar.get(str(parkur_id))
        if not parkur:
            return "Hata: Parkur profili bulunamadı."
        if len(self.parkurlar) == 1:
            return "Hata: Son kalan parkur profili silinemez."
        if self._parkur_turlari(parkur["id"]):
            return f"Hata: '{parkur['ad']}' bu yarışta seçili, önce başka bir parkur seçin."
        yeni = {k: v for k, v in self.parkurlar.items() if k != parkur["id"]}
        hata = parkurlari_yaz(yeni)
        if hata:
            return hata
        self.parkurlar = yeni
        return f"Parkur silindi: {parkur['ad']}."

    def _acik_turlari_tazele(self):
        """Henüz başlamamış turların parkur kopyasını kütüphanedeki güncel haliyle yeniler."""
        for tur in (1, 2):
            kopya = self.tur_parkurlari[tur]
            if kopya is None or self.tur_basladi(tur):
                continue
            guncel = self.parkurlar.get(kopya["id"])
            if guncel:
                self.tur_parkurlari[tur] = dict(guncel)
            elif tur == 1:
                self.tur_parkurlari[1] = self._ilk_parkur()
            else:
                self.tur_parkurlari[2] = None

    def parkur_bilgisi(self):
        """İstemcilere gönderilen parkur durumu."""
        return {
            "profiller": list(self.parkurlar.values()),
            "turlar": {"1": self.tur_parkuru(1), "2": self.tur_parkuru(2)},
            "tur_2_ayni": self.tur_parkurlari[2] is None,
            "kilitli": {"1": self.tur_basladi(1), "2": self.tur_basladi(2)},
        }

    def tv_bilgi_guncelle(self, veri):
        """TV bilgilerinden yalnızca gönderilen alanları günceller."""
        if not isinstance(veri, dict):
            return "Hata: Geçersiz TV bilgisi."
        bilgi = dict(self.tv_bilgi or {a: "" for a in TV_BILGI_ALANLARI})
        for alan in TV_BILGI_ALANLARI:
            if alan in veri:
                bilgi[alan] = str(veri[alan] or "").strip()[:80]
        self.tv_bilgi = bilgi
        return "TV bilgisi kaydedildi."

    def formatla(self, santisaniye):
        """Tamsayı Santisaniyeyi MM:SS.ss formatına dönüştürür."""
        if santisaniye is None or santisaniye == 0:
            return "00:00.00"

        abs_santisaniye = abs(santisaniye)
        salise = int(abs_santisaniye % 100)
        s = int((abs_santisaniye // 100) % 60)
        m = int((abs_santisaniye // 100) // 60)

        return f"{m:02d}:{s:02d}.{salise:02d}"

    def formatla_fark(self, fark_santisaniye):
        """Tamsayı Santisaniyeyi +S.ss veya -S.ss formatına dönüştürür."""

        if abs(fark_santisaniye) == 0:
            return "0.00"

        isaret = "+" if fark_santisaniye >= 0 else "-"
        abs_santisaniye = abs(fark_santisaniye)

        tam_saniye = abs_santisaniye // 100
        salise = abs_santisaniye % 100

        return f"{isaret}{tam_saniye:d}.{salise:02d}"

    def yarisci_ekle(self, isim, aciklama=""):
        """Yeni bir yarışçı ekler."""
        y_id = str(self.siradaki_numara)
        y = Yarismaci(y_id, isim, self.siradaki_numara, aciklama)
        self.yarismacilar[y_id] = y
        self.siradaki_numara += 1
        return y_id

    def _mevcut_lideri_bul(self, tur=1):
        """
        Belirtilen tur için referans lideri bulur. (HTML'deki TV 'HEDEF' hesabıyla aynı tanım.)
        - 1. tur: 1. turu bitirmiş herkes arasında en hızlı 1. tur süresi.
        - 2. tur: iki turu da bitirmiş (TAMAMLANDI) yarışçılar arasında en iyi toplam süre.
        Uygun lider yoksa None döner.
        """
        if tur == 2:
            adaylar = [y for y in self.yarismacilar.values() if y.durum == "TAMAMLANDI" and y.toplam_sure > 0]
            return min(adaylar, key=lambda y: y.toplam_sure) if adaylar else None

        adaylar = [y for y in self.yarismacilar.values() if y.tur_1_suresi > 0]
        return min(adaylar, key=lambda y: y.tur_1_suresi) if adaylar else None

    def _lider_farki_hesapla_anlik(self, yarismaci_id):
        """
        Aktif yarışmacının anlık toplam FARKINI, son kaydettiği fark + mevcut sektör performansı
        temelinde hesaplar. Referans olarak o turun liderinin sektör süresi kullanılır.
        """
        y = self.yarismacilar.get(yarismaci_id)
        if not y or y.durum != "AKTIF":
            return 0, None

        aktif_tur = y.aktif_tur
        guncel_anlik_santisaniye = y.guncel_toplam_suresi()

        # Son Kapı kaydını bul. Bitişi referans almayız.
        son_kapı_kaydı = next(
            (r for r in reversed(y.ara_zamanlar) if r[3] == aktif_tur and r[1] in KAPI_ETIKETLERI), None)

        # Eğer hiç kapıdan geçilmemişse (Başlangıç veya 2. Tur Başlangıç)
        if not son_kapı_kaydı:
            if aktif_tur == 1 and y.baslangic_zamani:
                return 0, "BAŞLANGIÇ"
            elif aktif_tur == 2 and y.tur_2_baslangic_zamani:
                # 2. turda Kapı 1'den önceyiz. Fark = 1. tur farkı (2. tur liderine göre).
                lider = self._mevcut_lideri_bul(2)
                if lider:
                    return y.tur_1_suresi - lider.tur_1_suresi, "2. Tur Başlangıç"
                return 0, "2. Tur Başlangıç"
            return 0, None

        # ----------------------------------------------------
        # --- Son Kapıdan Geçilmişse Canlı Fark Hesaplaması ---
        # ----------------------------------------------------

        son_kayıt_toplam_süre = son_kapı_kaydı[0]
        son_kayıt_fark = son_kapı_kaydı[2]
        referans_etiket = son_kapı_kaydı[1]

        # 1. Aktif Yarışmacının Geçen Sektör Süresi (SektörDelta)
        aktif_sektor_delta = guncel_anlik_santisaniye - son_kayıt_toplam_süre

        # 2. Bu turun liderini bul
        lider_yarismaci = self._mevcut_lideri_bul(aktif_tur)

        # Eğer lider yoksa, farkı hesaplamadan son kaydedilen farkı döndür.
        if lider_yarismaci is None:
            return son_kayıt_fark, referans_etiket

        # Sıradaki nokta: parkurdaki bir sonraki kapı, son kapıdan sonra bitiş
        kapilar = self.tur_kapilari(aktif_tur)
        sira = ETIKET_SIRASI[referans_etiket]
        hedef_etiket = kapilar[sira] if sira < len(kapilar) else "Bitiş"
        baslangic_etiket = referans_etiket

        lider_referans_sektor_suresi = float('inf')

        # Liderin ilgili turundaki (aktif yarışmacının turu) hedef ve başlangıç kapısı kayıtlarını al.
        hedef_süre = next((r[0] for r in lider_yarismaci.ara_zamanlar if r[1] == hedef_etiket and r[3] == aktif_tur),
                          None)
        baslangic_süre = next(
            (r[0] for r in lider_yarismaci.ara_zamanlar if r[1] == baslangic_etiket and r[3] == aktif_tur), None)

        if hedef_süre is not None and baslangic_süre is not None:
            # Sektör süresi = Hedef Kümülatif Süre - Başlangıç Kümülatif Süre
            sektor_suresi = hedef_süre - baslangic_süre
            if sektor_suresi > 0:
                lider_referans_sektor_suresi = sektor_suresi

        # Liderin sektör süresi bulunamazsa en son kaydedilen farkı döndür.
        if lider_referans_sektor_suresi == float('inf'):
            return son_kayıt_fark, referans_etiket

        # 3. Hesaplama
        anlik_sektor_farki = aktif_sektor_delta - lider_referans_sektor_suresi
        anlik_fark = son_kayıt_fark + anlik_sektor_farki

        return anlik_fark, referans_etiket

    def sinyal_baslat(self, yarismaci_id, client_time=None):
        """Yarışçı için 1. tur başlangıç sinyali kaydeder."""
        y = self.yarismacilar.get(yarismaci_id)
        if y and y.durum == "HAZIR":
            # client_time: (opsiyonel) başlangıç anının epoch saniyesi
            baslangic = _guvenli_float(client_time)
            y.baslangic_zamani = baslangic if baslangic else time.time()
            y.durum = "AKTIF"
            y.aktif_tur = 1
            y.ara_zamanlar = []
            y.toplam_sure = 0
            y.tur_1_suresi = 0
            y.tur_2_suresi = 0
            y.tur_2_baslangic_zamani = None
            return f"Yarışçı {y.numara} 1. Tur BAŞLATILDI."
        return f"Hata: Yarışçı ID'si {yarismaci_id} bulunamadı veya 1. tura uygun değil."

    def sinyal_baslat_tur_2(self, yarismaci_id, client_time=None):
        """Belirtilen yarışçı için 2. tur başlangıç sinyali kaydeder."""
        y = self.yarismacilar.get(yarismaci_id)
        if y and y.tur_1_suresi > 0 and y.durum == "BEKLEMEDE":
            y.durum = "AKTIF"
            y.aktif_tur = 2
            # client_time: (opsiyonel) başlangıç anının epoch saniyesi
            baslangic = _guvenli_float(client_time)
            y.tur_2_baslangic_zamani = baslangic if baslangic else time.time()
            y.tur_2_suresi = 0
            y.toplam_sure = 0
            y.ara_zamanlar = [t for t in y.ara_zamanlar if t[3] == 1]
            return f"Yarışçı {y.numara} 2. Tur BAŞLATILDI. 1. Tur Süresi: {self.formatla(y.tur_1_suresi)}"
        return f"Hata: Yarışçı ID'si {yarismaci_id} 2. tura uygun değil."

    def saat_senkronize(self, yarismaci_id, tur, gecen_saniye):
        """
        Telefonun (zaman ustası) ölçtüğü NET tur süresiyle sunucu saatini hizalar.
        Her mesaj ağ gecikmesi kadar geç ulaşır; en erken tahmini tutarak sunucu saati
        gerçek başlangıca yakınsar.
        """
        y = self.yarismacilar.get(yarismaci_id)
        if not y or y.durum != "AKTIF":
            return
        try:
            tur = int(tur)
        except (TypeError, ValueError):
            return
        gecen = _guvenli_float(gecen_saniye)
        if gecen is None or tur != y.aktif_tur or gecen < 0:
            return

        tahmini_baslangic = time.time() - gecen
        if tur == 1 and y.baslangic_zamani:
            y.baslangic_zamani = min(y.baslangic_zamani, tahmini_baslangic)
        elif tur == 2 and y.tur_2_baslangic_zamani:
            y.tur_2_baslangic_zamani = min(y.tur_2_baslangic_zamani, tahmini_baslangic)

    def sinyal_kaydet(self, yarismaci_id, etiket, client_time=None):
        """
        Ara zaman veya bitiş sinyalini kaydeder.
        client_time: telefonun ölçtüğü NET tur süresi (saniye).
        """
        y = self.yarismacilar.get(yarismaci_id)
        if not y or y.durum != "AKTIF":
            return "Hata: Yarışçı aktif değil."

        if etiket not in ETIKET_SIRASI:
            return f"Hata: Geçersiz kapı adı: {etiket!r}"

        tur_etiketi = y.aktif_tur
        if etiket != "Bitiş" and etiket not in self.tur_kapilari(tur_etiketi):
            return f"Hata: {tur_etiketi}. turun parkurunda {etiket} yok."
        bu_tur_kayitlari = [r for r in y.ara_zamanlar if r[3] == tur_etiketi]

        # Aynı kapının bu turda ikinci kez kaydedilmesini engelle
        if any(r[1] == etiket for r in bu_tur_kayitlari):
            return f"Uyarı: {etiket} bu turda zaten kaydedildi, tekrar sinyal yok sayıldı."
        # Sıra dışı kapı (ör. Kapı 2'den sonra Kapı 1) kaydını engelle
        if any(ETIKET_SIRASI[r[1]] > ETIKET_SIRASI[etiket] for r in bu_tur_kayitlari):
            return f"Uyarı: {etiket} sıra dışı (daha ileri bir kapı zaten kayıtlı), yok sayıldı."

        gecen_saniye = _guvenli_float(client_time)
        if gecen_saniye is None or gecen_saniye < 0:
            # Yedek: telefondan süre gelmezse sunucu saatiyle hesapla
            baslangic_zamani = y.baslangic_zamani if tur_etiketi == 1 else y.tur_2_baslangic_zamani
            if baslangic_zamani is None:
                return f"Hata: Yarışçı {y.numara} aktif, ancak başlangıç zamanı yok."
            gecen_saniye = time.time() - baslangic_zamani

        gecen_santisaniye = _santisaniyeye(gecen_saniye)

        # --- 1. Sektör Süresini Hesapla ---
        onceki_santisaniye = 0
        if bu_tur_kayitlari:
            onceki_santisaniye = bu_tur_kayitlari[-1][0]  # Son kaydın kümülatif süresi
        elif tur_etiketi == 2:
            # 2. Turun ilk kapısıysa, önceki süre Tur 1 bitiş süresidir (kümülatif hesap için)
            onceki_santisaniye = y.tur_1_suresi

        if tur_etiketi == 1:
            kaydedilecek_santisaniye = gecen_santisaniye
        else:
            kaydedilecek_santisaniye = y.tur_1_suresi + gecen_santisaniye

        yarismaci_sektor_suresi = kaydedilecek_santisaniye - onceki_santisaniye

        # --- 2. Lider Referanslarını Bul ---
        lider_yarismaci = self._mevcut_lideri_bul(tur_etiketi)

        toplam_fark = 0
        sektor_farki = 0

        if lider_yarismaci:
            # A) TOPLAM FARK
            lider_kümülatif = next(
                (r[0] for r in lider_yarismaci.ara_zamanlar if r[1] == etiket and r[3] == tur_etiketi), None)
            if lider_kümülatif is not None:
                toplam_fark = kaydedilecek_santisaniye - lider_kümülatif

            # B) SEKTÖR FARKI
            lider_bu_tur_kayitlari = [r for r in lider_yarismaci.ara_zamanlar if r[3] == tur_etiketi]
            lider_onceki_kümülatif = lider_yarismaci.tur_1_suresi if tur_etiketi == 2 else 0
            lider_su_anki_bulundu = False
            for r in lider_bu_tur_kayitlari:
                if r[1] == etiket:
                    lider_su_anki_bulundu = True
                    break
                lider_onceki_kümülatif = r[0]

            if lider_su_anki_bulundu and lider_kümülatif is not None:
                lider_sektor_suresi = lider_kümülatif - lider_onceki_kümülatif
                sektor_farki = yarismaci_sektor_suresi - lider_sektor_suresi

        # --- 3. Kayıt ---
        y.ara_zamanlar.append(
            (kaydedilecek_santisaniye, etiket, toplam_fark, tur_etiketi, yarismaci_sektor_suresi, sektor_farki))

        if etiket == "Bitiş":
            if tur_etiketi == 1:
                y.tur_1_suresi = kaydedilecek_santisaniye
                y.durum = "BEKLEMEDE"
                y.aktif_tur = 1
                y.baslangic_zamani = None
                return f"Yarışçı {y.numara} 1. Tur BİTİRDİ."
            else:
                y.durum = "TAMAMLANDI"
                y.tur_2_suresi = gecen_santisaniye
                y.toplam_sure = kaydedilecek_santisaniye
                y.aktif_tur = 2
                y.tur_2_baslangic_zamani = None
                return f"Yarışçı {y.numara} 2. Tur BİTİRDİ."

        return f"Kayıt Başarılı: {etiket}"

    def sifirla_hepsi(self):
        """Tüm yarışçıları siler ve numaralandırmayı baştan başlatır."""
        self.siradaki_numara = 1
        self.yarismacilar = {}
        # 1. turun parkur seçimi korunur, 2. tur yeniden "1. turla aynı" olur
        self.tur_parkurlari[2] = None
        self._acik_turlari_tazele()
        return "Tüm yarışçılar sıfırlandı ve HAZIR konuma çekildi."

    # --- Ceza (DNF / DSQ / DNS) ve koşu iptali ---

    def ceza_uygula(self, yarismaci_id, ceza):
        """
        DNF: yalnızca koşudaki (AKTIF) yarışmacıya, o anki tur için.
        DSQ: koşudaki yarışmacıya (o tur), 1. turu bitirmiş olana (BEKLEMEDE -> 1. tur)
             veya iki turu bitirmiş olana (TAMAMLANDI -> 2. tur).
        DNS: HAZIR (1. tur) veya BEKLEMEDE (2. tur) yarışmacıya.
        1. turda ceza -> 1. tur süresi geçersiz, 2. tura kalmaz.
        2. turda ceza -> 1. tur sonucu geçerli kalır, toplam süre oluşmaz.
        """
        y = self.yarismacilar.get(yarismaci_id)
        if not y:
            return f"Hata: Yarışçı ID'si {yarismaci_id} bulunamadı."
        if ceza not in CEZA_DURUMLARI:
            return f"Hata: Geçersiz ceza: {ceza!r}"

        d = y.durum
        tur = None
        if ceza == "DNF":
            if d == "AKTIF":
                tur = y.aktif_tur
        elif ceza == "DSQ":
            tur = {"AKTIF": y.aktif_tur, "BEKLEMEDE": 1, "TAMAMLANDI": 2}.get(d)
        elif ceza == "DNS":
            tur = {"HAZIR": 1, "BEKLEMEDE": 2}.get(d)

        if tur is None:
            return f"Hata: Yarışçı {y.numara} için {ceza} verilemez (durum: {d})."

        y.ceza_oncesi = y.durum_kopyasi()
        y.durum = ceza
        y.ceza_turu = tur
        y.baslangic_zamani = None
        y.tur_2_baslangic_zamani = None
        y.tur_2_suresi = 0
        y.toplam_sure = 0
        if tur == 1:
            y.tur_1_suresi = 0
            y.aktif_tur = 1
        else:
            y.aktif_tur = 2
        return f"Yarışçı {y.numara}: {tur}. tur {ceza} olarak işaretlendi."

    def ceza_kaldir(self, yarismaci_id):
        """Verilen cezayı geri alır; yarışmacı cezadan önceki durumuna döner (koşudaysa koşu devam eder)."""
        y = self.yarismacilar.get(yarismaci_id)
        if not y:
            return f"Hata: Yarışçı ID'si {yarismaci_id} bulunamadı."
        if y.durum not in CEZA_DURUMLARI or not y.ceza_oncesi:
            return f"Hata: Yarışçı {y.numara} için kaldırılacak ceza yok."
        eski_ceza = y.durum
        y.durumu_geri_yukle(y.ceza_oncesi)
        y.ceza_oncesi = None
        return f"Yarışçı {y.numara}: {eski_ceza} kaldırıldı, durum {y.durum}."

    def kosu_iptal(self, yarismaci_id):
        """
        Koşudaki yarışmacının bu koşusunu siler (ör. hatalı start, tekrar koşu).
        1. turda -> HAZIR, 2. turda -> BEKLEMEDE (1. tur sonucu korunur).
        """
        y = self.yarismacilar.get(yarismaci_id)
        if not y or y.durum != "AKTIF":
            return "Hata: Yalnızca koşudaki (AKTIF) yarışmacının koşusu iptal edilebilir."
        tur = y.aktif_tur
        if tur == 1:
            y.durum = "HAZIR"
            y.ara_zamanlar = []
            y.baslangic_zamani = None
            y.tur_1_suresi = 0
        else:
            y.durum = "BEKLEMEDE"
            y.aktif_tur = 1
            y.ara_zamanlar = [t for t in y.ara_zamanlar if t[3] == 1]
            y.tur_2_baslangic_zamani = None
        y.tur_2_suresi = 0
        y.toplam_sure = 0
        return f"Yarışçı {y.numara}: {tur}. tur koşusu iptal edildi, yeniden başlatılabilir."

    # --- Kalıcı kayıt için veri dönüşümü ---

    def veri_al(self):
        return {
            "surum": KAYIT_SURUMU,
            "kayit_zamani": datetime.now().isoformat(timespec="seconds"),
            "siradaki_numara": self.siradaki_numara,
            "tur_parkurlari": {"1": self.tur_parkurlari[1], "2": self.tur_parkurlari[2]},
            "tv_bilgi": self.tv_bilgi,
            "yarismacilar": [y.sozluge() for y in self.yarismacilar.values()],
        }

    def veri_yukle(self, veri):
        yarismacilar = {}
        for d in veri.get("yarismacilar", []):
            y = Yarismaci.sozlukten(d)
            yarismacilar[y.id] = y
        turlar = veri.get("tur_parkurlari") or {}
        tur_parkurlari = {1: parkur_dogrula(turlar.get("1"))[0] or dict(ESKI_PARKUR),
                          2: parkur_dogrula(turlar.get("2"))[0]}
        en_buyuk = max((y.numara for y in yarismacilar.values()), default=0)
        self.yarismacilar = yarismacilar
        self.siradaki_numara = max(int(veri.get("siradaki_numara", 1)), en_buyuk + 1)
        self.tur_parkurlari = tur_parkurlari
        self._acik_turlari_tazele()
        if isinstance(veri.get("tv_bilgi"), dict):
            self.tv_bilgi_guncelle(veri["tv_bilgi"])

    @staticmethod
    def _esitlige_duyarli_siralar(liste, sure):
        """
        Süreye göre sıralı listeye sıra verir; eşit süreler aynı sırayı paylaşır (1, 1, 3 ...).
        Liste önceden (süre, numara) ile sıralanmış olmalıdır.
        """
        siralar = {}
        onceki_sure, onceki_sira = None, 0
        for i, y in enumerate(liste, 1):
            s = sure(y)
            sira = onceki_sira if s == onceki_sure else i
            siralar[y.id] = sira
            onceki_sure, onceki_sira = s, sira
        return siralar

    def _ikinci_turu_bekliyor(self, y):
        """1. turu geçerli bitirmiş, 2. turu henüz bitirmemiş ve 2. turda ceza almamış (koşuda veya beklemede)."""
        return y.tur_1_suresi > 0 and y.durum in ("BEKLEMEDE", "AKTIF")

    def liderlik_tablosu_hazirla(self):
        """
        1. ve 2. Tur için liderlik tablolarını hazırlar (En hızlıdan En yavaşa).
        Eşit süreler aynı sırayı paylaşır; eşitler kendi aralarında sıra numarasına göre dizilir.
        2. tur tablosunda "degisim": 1. tur sırasına göre kazanılan (+) / kaybedilen (-) sıra.
        """
        tablo_1 = {}
        tablo_2 = {}

        tur_1_bitirenler = [y for y in self.yarismacilar.values() if y.tur_1_suresi > 0]
        tur_1_bitirenler.sort(key=lambda y: (y.tur_1_suresi, y.numara))
        tur_1_siralari = self._esitlige_duyarli_siralar(tur_1_bitirenler, lambda y: y.tur_1_suresi)

        for y in tur_1_bitirenler:
            tablo_1[y.id] = {
                "sira": tur_1_siralari[y.id],
                "sure": self.formatla(y.tur_1_suresi)
            }

        tur_2_bitirenler = [y for y in self.yarismacilar.values() if y.toplam_sure > 0]
        tur_2_bitirenler.sort(key=lambda y: (y.toplam_sure, y.numara))
        tur_2_siralari = self._esitlige_duyarli_siralar(tur_2_bitirenler, lambda y: y.toplam_sure)

        lider_santisaniye = tur_2_bitirenler[0].toplam_sure if tur_2_bitirenler else 0

        for y in tur_2_bitirenler:
            fark_santisaniye = y.toplam_sure - lider_santisaniye
            tablo_2[y.id] = {
                "sira": tur_2_siralari[y.id],
                "sure": self.formatla(y.toplam_sure),
                "fark": self.formatla_fark(fark_santisaniye),
                "degisim": self._sira_degisimi(y, tur_1_siralari.get(y.id), tur_1_bitirenler, tur_2_bitirenler),
            }

        return tablo_1, tablo_2

    def _sira_degisimi(self, x, tur_1_sirasi, tur_1_bitirenler, tur_2_bitirenler):
        """
        2. turu bitiren sporcunun 1. tura göre sıra değişimi = 1. tur sırası - anlık yer.
        Anlık yer = 1 + önündeki sporcu sayısı. Önünde sayılanlar:
          - 2. turu bitirmiş ve toplam süresi daha iyi olanlar (eşit süre önde sayılmaz, sıra paylaşılır),
          - 2. turu henüz koşmamış ve 1. tur süresi daha iyi olanlar (şimdilik 1. turdaki yerlerini korurlar).
        2. turda DNF/DSQ/DNS olanlar sayılmaz; böylece öndekilerin düşmesi de sıra kazancı olarak görünür.
        """
        if not tur_1_sirasi:
            return None
        onde = sum(1 for y in tur_2_bitirenler if y is not x and y.toplam_sure < x.toplam_sure)
        onde += sum(1 for y in tur_1_bitirenler
                    if y is not x and self._ikinci_turu_bekliyor(y) and y.tur_1_suresi < x.tur_1_suresi)
        return tur_1_sirasi - (onde + 1)

    def ikinci_tur_siralamasi(self):
        """1. turu BEKLEMEDE olanları 1. tur sürelerine göre tersten sıralar."""
        sira_bekleyenler = [
            y for y in self.yarismacilar.values()
            if y.tur_1_suresi > 0 and y.durum == "BEKLEMEDE"
        ]

        sira_bekleyenler.sort(key=lambda y: y.tur_1_suresi, reverse=True)

        return [{
            "id": y.id,
            "numara": y.numara,
            "isim": y.isim,
            "tur_1_suresi_str": self.formatla(y.tur_1_suresi)
        } for y in sira_bekleyenler]


# --- Global Yarış Yöneticisi ve WebSocket İşleyicileri ---
YARIS_YONETICISI = YarisYoneticisi()

# TV'de elle açılmış grafik (TV_GRAFIKLERI'nden biri) veya None. Diske yazılmaz.
TV_GRAFIK = None


# --- Kalıcı Kayıt (JSON) ---

def _zaman_damgasi():
    return datetime.now().strftime("%Y%m%d_%H%M%S_%f")


def _json_yaz(yol, veri):
    """Önce geçici dosyaya yazar, sonra yerine taşır: yazma sırasında elektrik kesilse bile eski kayıt bozulmaz."""
    yol.parent.mkdir(parents=True, exist_ok=True)
    gecici = yol.with_name(yol.name + ".tmp")
    with open(gecici, "w", encoding="utf-8") as f:
        json.dump(veri, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    for deneme in range(5):
        try:
            os.replace(gecici, yol)
            return
        except PermissionError:
            # Windows'ta dosya başka bir programda kısa süre açıksa tekrar dene
            time.sleep(0.05 * (deneme + 1))
    os.replace(gecici, yol)


def parkurlari_yaz(parkurlar):
    """Profil kütüphanesini diske yazar. Başarılıysa None, değilse hata metni döndürür."""
    try:
        _json_yaz(PARKUR_DOSYASI, {"parkurlar": list(parkurlar.values())})
        return None
    except Exception as e:
        print(f"!!! UYARI: Parkur profilleri diske yazılamadı: {e!r}")
        return f"Hata: Parkur profilleri diske yazılamadı ({e!r})."


def parkurlari_yukle():
    """Profil kütüphanesini okur. Dosya yoksa varsayılanlar kullanılır, bozuksa dosya kenara alınır."""
    if not PARKUR_DOSYASI.exists():
        return
    try:
        with open(PARKUR_DOSYASI, "r", encoding="utf-8") as f:
            liste = json.load(f)["parkurlar"]
        parkurlar = {}
        for d in liste:
            parkur, hata = parkur_dogrula(d)
            if hata or not parkur["id"] or not parkur["ad"]:
                print(f"!!! UYARI: Geçersiz parkur profili atlandı: {d!r}")
                continue
            parkurlar[parkur["id"]] = parkur
        if not parkurlar:
            raise ValueError("geçerli profil yok")
    except Exception as e:
        bozuk = PARKUR_DOSYASI.with_name(f"parkur_profilleri_BOZUK_{_zaman_damgasi()}.json")
        try:
            os.replace(PARKUR_DOSYASI, bozuk)
        except OSError:
            pass
        print(f"!!! UYARI: Parkur profilleri okunamadı ({e!r}), varsayılanlar kullanılıyor. Eski dosya: '{bozuk.name}'")
        return
    YARIS_YONETICISI.parkurlar = parkurlar
    YARIS_YONETICISI.tur_parkurlari = {1: YARIS_YONETICISI._ilk_parkur(), 2: None}


def tam_veri():
    veri = YARIS_YONETICISI.veri_al()
    veri["islenen_mesajlar"] = list(ISLENEN_MESAJLAR.items())[-ISLENEN_MESAJ_KAYIT_LIMITI:]
    return veri


def kaydet():
    """Yarış durumunu diske yazar. Hata olursa yarış devam eder ama konsola uyarı basılır."""
    try:
        _json_yaz(KAYIT_DOSYASI, tam_veri())
        return True
    except Exception as e:
        print(f"!!! UYARI: Yarış kaydı diske yazılamadı: {e!r}")
        return False


def veriyi_uygula(veri):
    YARIS_YONETICISI.veri_yukle(veri)
    for msg_id, cevap in veri.get("islenen_mesajlar", []):
        _islenen_mesaji_kaydet(str(msg_id), cevap)


def yukle():
    """Sunucu açılırken profilleri ve son kaydı yükler. Bozuk dosya kenara alınır, sunucu boş başlar."""
    parkurlari_yukle()
    if not KAYIT_DOSYASI.exists():
        print(f"Kayıt dosyası yok, yeni yarış: {KAYIT_DOSYASI}")
        return
    try:
        with open(KAYIT_DOSYASI, "r", encoding="utf-8") as f:
            veri = json.load(f)
        veriyi_uygula(veri)
        aktif = sum(1 for y in YARIS_YONETICISI.yarismacilar.values() if y.durum == "AKTIF")
        print(f"Kayıt yüklendi: {len(YARIS_YONETICISI.yarismacilar)} yarışmacı "
              f"({aktif} koşuda), son kayıt {veri.get('kayit_zamani', '?')}")
    except Exception as e:
        bozuk = KAYIT_DOSYASI.with_name(f"yaris_kaydi_BOZUK_{_zaman_damgasi()}.json")
        try:
            os.replace(KAYIT_DOSYASI, bozuk)
        except OSError:
            pass
        YARIS_YONETICISI.sifirla_hepsi()
        print(f"!!! UYARI: Kayıt dosyası okunamadı ({e!r}). Dosya '{bozuk.name}' olarak kenara alındı, boş başlatılıyor.")


def yedek_al(onek):
    """Mevcut yarışın yedeğini 'yedekler' klasörüne alır. Yarışmacı yoksa yedek almaz."""
    if not YARIS_YONETICISI.yarismacilar:
        return None
    yol = YEDEK_KLASORU / f"{onek}_{_zaman_damgasi()}.json"
    _json_yaz(yol, tam_veri())
    return yol.name


def reset_yedekli():
    """Reset'ten önce yarışın yedeğini alır; böylece yanlışlıkla yapılan Reset geri alınabilir."""
    try:
        yedek = yedek_al("reset")
    except Exception as e:
        return f"Hata: Yedek alınamadığı için Reset yapılmadı ({e!r})."
    cevap = YARIS_YONETICISI.sifirla_hepsi()
    if yedek:
        cevap += f" Yedek: yedekler/{yedek}"
    return cevap


def reset_geri_al():
    """En son Reset yedeğini geri yükler. Mevcut durum da önce yedeklenir."""
    if not YEDEK_KLASORU.exists():
        return "Hata: Geri alınacak Reset yedeği yok."
    yedekler = sorted(YEDEK_KLASORU.glob("reset_*.json"))
    if not yedekler:
        return "Hata: Geri alınacak Reset yedeği yok."
    son = yedekler[-1]
    try:
        with open(son, "r", encoding="utf-8") as f:
            veri = json.load(f)
        yedek_al("geri_alma_oncesi")
        veriyi_uygula(veri)
        os.replace(son, son.with_name("kullanildi_" + son.name))
    except Exception as e:
        return f"Hata: Yedek geri yüklenemedi ({e!r})."
    return f"Reset geri alındı: {len(YARIS_YONETICISI.yarismacilar)} yarışmacı geri yüklendi ({son.name})."


def yarismaci_listesi_mesaji():
    """Tüm yarışçıların durumunu ve tur verilerini içeren JSON mesajını hazırlar."""
    tablo_1, tablo_2 = YARIS_YONETICISI.liderlik_tablosu_hazirla()
    ikinci_tur_sirasi = YARIS_YONETICISI.ikinci_tur_siralamasi()

    tum_yarismacilar = []
    for y_id, yarismaci in YARIS_YONETICISI.yarismacilar.items():
        son_fark_santisaniye = 0
        son_etiket = ""
        if yarismaci.ara_zamanlar:
            son_fark_santisaniye = yarismaci.ara_zamanlar[-1][2]
            son_etiket = yarismaci.ara_zamanlar[-1][1]

        tum_yarismacilar.append({
            "id": y_id,
            "numara": yarismaci.numara,
            "isim": yarismaci.isim,
            "aciklama": yarismaci.aciklama,
            "durum": yarismaci.durum,
            "aktif_tur": yarismaci.aktif_tur,
            "ceza_turu": yarismaci.ceza_turu,
            "ceza_geri_alinabilir": bool(yarismaci.ceza_oncesi),
            "kayitlar": [
                {
                    "sure": YARIS_YONETICISI.formatla(t[0]),
                    "etiket": t[1],
                    "fark": YARIS_YONETICISI.formatla_fark(t[2]),
                    "tur": t[3],
                    "sektor_sure": YARIS_YONETICISI.formatla(t[4]) if len(t) > 4 else "00:00.00",
                    "sektor_fark": YARIS_YONETICISI.formatla_fark(t[5]) if len(t) > 5 else "0.00"
                }
                for t in yarismaci.ara_zamanlar
            ],
            "son_fark_str": YARIS_YONETICISI.formatla_fark(son_fark_santisaniye),
            "son_etiket": son_etiket,
            "tablo_1_bilgi": tablo_1.get(y_id, {}),
            "tablo_2_bilgi": tablo_2.get(y_id, {})
        })

    return json.dumps({
        "tip": "yarismaci_listesi_guncelleme",
        "yarismacilar": tum_yarismacilar,
        "ikinci_tur_sirasi": ikinci_tur_sirasi,
        "parkur": YARIS_YONETICISI.parkur_bilgisi(),
        "tv_bilgi": YARIS_YONETICISI.tv_bilgi,
        "tv_grafik": TV_GRAFIK
    })


async def herkese_gonder(mesaj):
    if CONNECTED_CLIENTS:
        await asyncio.gather(*[client.send(mesaj) for client in list(CONNECTED_CLIENTS)], return_exceptions=True)


async def guncel_yarismaci_listesini_yayinla():
    """Tüm yarışçıların durumunu ve tur verilerini yayınlar."""
    await herkese_gonder(yarismaci_listesi_mesaji())


async def aktif_zamanlari_yayinla():
    """Aktif yarışçıların anlık süre ve farklarını 10 FPS ile yayınlar."""
    while True:
        try:
            aktif_yarismacilar = []
            for y_id, yarismaci in list(YARIS_YONETICISI.yarismacilar.items()):
                if yarismaci.durum == "AKTIF":
                    aktif_santisaniye = yarismaci.guncel_toplam_suresi()
                    ham_gecen_saniye = aktif_santisaniye / 100.0
                    fark_santisaniye, referans_etiket = YARIS_YONETICISI._lider_farki_hesapla_anlik(y_id)

                    aktif_yarismacilar.append({
                        "id": y_id,
                        "zaman": YARIS_YONETICISI.formatla(aktif_santisaniye),
                        "ham_saniye": ham_gecen_saniye,
                        "anlik_fark_str": YARIS_YONETICISI.formatla_fark(fark_santisaniye),
                        "referans_etiket": referans_etiket
                    })

            if aktif_yarismacilar:
                await herkese_gonder(json.dumps({
                    "tip": "coklu_zaman_guncelleme",
                    "aktif_yarismacilar": aktif_yarismacilar
                }))
        except Exception:
            # Yayın döngüsündeki bir hata tüm sunucuyu durdurmasın
            traceback.print_exc()

        await asyncio.sleep(0.1)


def _cevap_json(mesaj, msg_id=None):
    hata = isinstance(mesaj, str) and mesaj.startswith(("Hata", "Uyarı"))
    d = {"tip": "cevap", "mesaj": mesaj, "hata": hata}
    if msg_id is not None:
        d["msg_id"] = msg_id
    return json.dumps(d)


def _islenen_mesaji_kaydet(msg_id, cevap):
    ISLENEN_MESAJLAR[msg_id] = cevap
    while len(ISLENEN_MESAJLAR) > ISLENEN_MESAJ_LIMITI:
        ISLENEN_MESAJLAR.popitem(last=False)


async def komut_calistir(websocket, data, msg_id):
    """Tek bir istemci komutunu işler."""
    global TV_GRAFIK
    action = data.get('action')

    # Tekrar gönderilmiş (zaten işlenmiş) güvenilir mesaj: yeniden işleme, aynı cevabı ver.
    if action in GUVENILIR_KOMUTLAR and msg_id and msg_id in ISLENEN_MESAJLAR:
        await websocket.send(_cevap_json(ISLENEN_MESAJLAR[msg_id], msg_id))
        await websocket.send(yarismaci_listesi_mesaji())
        return

    y_id = data.get('yarismaci_id')
    y_id = str(y_id) if y_id is not None else None
    client_t = data.get('client_time')

    # --- Yanıt / yayın gerektirmeyen senkronizasyon komutları ---
    if action == 'clock_sync':
        YARIS_YONETICISI.saat_senkronize(y_id, data.get('tur'), data.get('elapsed'))
        return
    if action == 'sync_racer':
        await herkese_gonder(json.dumps({"action": "sync_racer", "id": data.get("id")}))
        return
    if action == 'sync_bar':
        # p: konum %, c: renk, t: dönüş no, r: yarışmacı, u: tur, s: koşu kimliği
        mesaj = {"tip": "sync_bar"}
        mesaj.update({k: data.get(k) for k in ("p", "c", "t", "r", "u", "s")})
        await herkese_gonder(json.dumps(mesaj))
        return
    if action == 'sync_streak':
        # t: gain/loss, val: serinin toplam farkı, a/b: serinin ilk/son dönüşü, sP/eP: konum %
        mesaj = {"tip": "sync_streak"}
        mesaj.update({k: data.get(k) for k in ("t", "val", "a", "b", "sP", "eP", "r", "u", "s")})
        await herkese_gonder(json.dumps(mesaj))
        return

    if action == 'tv_grafik':
        # Aynı grafik ikinci kez istenirse kapanır. Tam ekran grafikler koşuyu örtmesin.
        g = data.get('g')
        kosuda = any(y.durum == "AKTIF" for y in YARIS_YONETICISI.yarismacilar.values())
        if g not in TV_GRAFIKLERI or g == TV_GRAFIK:
            TV_GRAFIK = None
        elif not (kosuda and g in TV_TAM_EKRAN):
            TV_GRAFIK = g
        await guncel_yarismaci_listesini_yayinla()
        return

    # --- Durum değiştiren komutlar ---
    if action == 'ekle':
        isim = str(data.get('isim') or '').strip()[:ISIM_MAKS_UZUNLUK]
        aciklama = str(data.get('aciklama') or '').strip()[:ACIKLAMA_MAKS_UZUNLUK]
        if not isim:
            cevap = "Hata: İsim boş olamaz."
        else:
            yeni_id = YARIS_YONETICISI.yarisci_ekle(isim, aciklama)
            cevap = f"Yarışçı {isim} ({yeni_id}) eklendi."
    elif action == 'start_signal':
        cevap = YARIS_YONETICISI.sinyal_baslat(y_id, client_t)
    elif action == 'start_signal_tur_2':
        cevap = YARIS_YONETICISI.sinyal_baslat_tur_2(y_id, client_t)
    elif action == 'lap_signal':
        gate_name = data.get('gate')
        if gate_name not in KAPI_ETIKETLERI:
            cevap = f"Hata: Geçersiz kapı adı: {gate_name!r}"
        else:
            cevap = YARIS_YONETICISI.sinyal_kaydet(y_id, gate_name, client_t)
    elif action == 'finish_signal':
        cevap = YARIS_YONETICISI.sinyal_kaydet(y_id, "Bitiş", client_t)
    elif action == 'reset_all':
        cevap = reset_yedekli()
    elif action == 'reset_geri_al':
        cevap = reset_geri_al()
    elif action == 'ceza':
        cevap = YARIS_YONETICISI.ceza_uygula(y_id, data.get('ceza'))
    elif action == 'ceza_kaldir':
        cevap = YARIS_YONETICISI.ceza_kaldir(y_id)
    elif action == 'kosu_iptal':
        cevap = YARIS_YONETICISI.kosu_iptal(y_id)
    elif action == 'parkur_kaydet':
        cevap = YARIS_YONETICISI.parkur_kaydet(data.get('parkur'))
    elif action == 'parkur_sil':
        cevap = YARIS_YONETICISI.parkur_sil(data.get('parkur_id'))
    elif action == 'parkur_sec':
        cevap = YARIS_YONETICISI.parkur_sec(data.get('hedef_tur'), data.get('parkur_id'))
    elif action == 'tv_bilgi':
        cevap = YARIS_YONETICISI.tv_bilgi_guncelle(data.get('bilgi'))
    else:
        cevap = f"Hata: Bilinmeyen komut: {action!r}"

    # Start verilince (veya yarış sıfırlanınca) TV'de açık kalan grafik kapanır
    if action in ('start_signal', 'start_signal_tur_2', 'reset_all') and not cevap.startswith("Hata"):
        TV_GRAFIK = None

    if msg_id:
        _islenen_mesaji_kaydet(msg_id, cevap)

    # Onaydan ÖNCE diske yaz: istemci onayı aldığında kayıt kalıcıdır.
    if action in GUVENILIR_KOMUTLAR and not kaydet():
        cevap = f"Uyarı: {cevap} (DİKKAT: kayıt diske yazılamadı, sunucu konsoluna bakın!)"

    # Önce onay (ack), sonra yayın: istemci listeyi aldığında mesajı artık "bekleyen" saymaz.
    await websocket.send(_cevap_json(cevap, msg_id))
    if action in GUVENILIR_KOMUTLAR:
        await guncel_yarismaci_listesini_yayinla()


async def komut_isleyici(websocket):
    """İstemci bağlantısını yönetir. Hatalı bir mesaj bağlantıyı koparmaz."""
    CONNECTED_CLIENTS.add(websocket)
    print(f"Yeni İstemci Bağlandı: {len(CONNECTED_CLIENTS)} toplam.")

    try:
        await websocket.send(yarismaci_listesi_mesaji())

        async for message in websocket:
            # 1) JSON çözümleme
            try:
                data = json.loads(message)
                if not isinstance(data, dict):
                    raise ValueError("JSON nesnesi bekleniyordu")
            except (ValueError, TypeError) as e:
                print(f"Geçersiz mesaj yok sayıldı: {e} | {str(message)[:200]}")
                await websocket.send(_cevap_json(f"Hata: Geçersiz mesaj ({e})"))
                continue

            msg_id = data.get('msg_id')
            msg_id = str(msg_id)[:64] if msg_id is not None else None

            # 2) Komutu işle; beklenmeyen hata sadece bu mesajı etkiler
            try:
                await komut_calistir(websocket, data, msg_id)
            except websockets.exceptions.ConnectionClosed:
                raise
            except Exception as e:
                print(f"Komut işlenirken hata: {e!r} | {str(message)[:200]}")
                traceback.print_exc()
                cevap = f"Hata: Sunucu komutu işleyemedi ({e})"
                if msg_id:
                    _islenen_mesaji_kaydet(msg_id, cevap)
                await websocket.send(_cevap_json(cevap, msg_id))

    except websockets.exceptions.ConnectionClosedOK:
        print("İstemci bağlantıyı kapattı.")
    except websockets.exceptions.ConnectionClosed as e:
        print(f"İstemci bağlantısı beklenmedik şekilde koptu: {e}")
    except Exception as e:
        print(f"Hata oluştu: {e!r}")
        traceback.print_exc()
    finally:
        CONNECTED_CLIENTS.discard(websocket)
        print(f"İstemci bağlantısı kesildi. Kalan istemci: {len(CONNECTED_CLIENTS)}")


# --- Sunucu Başlatma ---

async def main():
    """Ana sunucu görevlerini başlatır."""
    yukle()
    print(f"WebSockets Sunucusu başlatılıyor: ws://{HOST}:{PORT}")

    async with websockets.serve(komut_isleyici, HOST, PORT):
        await aktif_zamanlari_yayinla()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nSunucu kapatılıyor...")
    except OSError as e:
        if e.errno in (98, 48, 10048):
            print(f"HATA: Port {PORT} zaten kullanılıyor.")
        else:
            raise
