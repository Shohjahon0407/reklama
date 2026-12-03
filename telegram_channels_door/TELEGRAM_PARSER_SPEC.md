# Telegram parser: texnik topshiriq

Bu hujjat loyihaning birinchi qismini qurish uchun to'liq topshiriq. Avval butun hujjatni o'qib chiq, keyin ishni boshla. Noaniq joy bo'lsa, taxmin qilma, so'ra.

---

## 1. Loyiha haqida (kontekst)

Biz "AI Competition & Consumer Protection Challenge 2026" xakatoni uchun **reklama qonunchiligi buzilishlarini aniqlovchi AI skaner** quryapmiz. Buyurtmachi: O'zbekiston Raqobatni rivojlantirish va iste'molchilar huquqlarini himoya qilish qo'mitasi (Raqobat qo'mitasi). Qo'mita hozir onlayn reklamalarni asosan qo'lda kuzatadi; biz bu jarayonni avtomatlashtiramiz.

Tizim arxitekturasi: **bitta yadro + 4 ta eshik**.

```
[1. Telegram kanallar]  ─┐
[2. Fuqaro boti]        ─┤
[3. Reklama beruvchi]   ─┼──► BAZA ──► YADRO (AI tahlil) ──► Admin panel
[4. Instagram]          ─┘
```

- **Eshiklar** turli manbalardan reklama materialini olib, bazaga **bitta umumiy formatda** yozadi.
- **Yadro** (keyingi bosqichda quriladi) bazadan materialni o'qiydi: rasmdan matn ajratadi, videodan nutqni matnga o'giradi, "Reklama to'g'risida"gi qonun va boshqa manbalar bilan solishtiradi, buzilishlarni dalil bilan belgilaydi.
- **Admin panel** inspektorga natijalarni ko'rsatadi.

**Hozirgi vazifa: faqat 1-eshik, Telegram parser.** U ochiq Telegram kanallaridan postlarni muntazam yig'ib, bazaga yozib boradi. Yadro va panel hozir qurilmaydi, lekin baza ular uchun tayyor bo'lishi shart.

### Papkalar tuzilishi (allaqachon yaratilgan, o'zgartirma)

```
solid_add/                      # loyiha ildizi
├── main_yadro/                 # YADRO: barcha eshiklarning ma'lumotlari shu yerda to'planadi
│   └── door1_data/             # 1-eshik (Telegram) ma'lumotlari: baza, media, dalillar
└── telegram_channels_door/     # 1-ESHIK: Telegram parser kodi (hozirgi vazifa)
```

Asosiy qoida: **kod eshik papkasida, ma'lumot yadro papkasida.**

- `telegram_channels_door/` faqat parser kodini saqlaydi. Bu papkada hech qanday baza yoki media fayl bo'lmasin.
- Parser barcha ma'lumotni `main_yadro/door1_data/` ga yozadi.
- Keyingi eshiklar ham xuddi shunday bo'ladi: `citizen_bot_door/` → `main_yadro/door2_data/`, va hokazo. Yadro hamma `doorN_data/` papkalardan o'qiydi.

---

## 2. Maqsad

Ochiq Telegram kanallari ro'yxatini muntazam aylanib chiqadigan, har bir yangi postni:

1. **to'liq mazmuni bilan** (matn, rasm, video, havolalar),
2. **manbasi bilan** (qaysi kanal, qaysi post, qachon, kim tarqatgan, ichida kim tilga olingan),
3. **dalil sifatida** (asl HTML nusxasi, hash, yig'ilgan vaqt)

saqlaydigan, va yadro o'qishi uchun **tayyor normallashtirilgan ko'rinish** beradigan servis.

Bu ma'lumotlar keyinchalik davlat organiga dalil sifatida ko'rsatiladi. Shuning uchun **manba va dalilning aniqligi tezlikdan muhimroq**: post o'chirilsa ham, biz nima, qachon, qayerda chiqqanini isbotlay olishimiz kerak.

---

## 3. Ma'lumot olish usuli

Har bir ochiq kanalning ommaviy veb-ko'rinishi bor:

```
https://t.me/s/<kanal_username>
https://t.me/s/<kanal_username>?before=<post_id>   # eskiroq postlar
```

U server tomonida tayyorlangan HTML qaytaradi, login va API kalit kerak emas. `?before=` bilan orqaga sahifalab, bo'sh javob kelguncha yuriladi.

**Telethon yoki boshqa foydalanuvchi akkauntiga asoslangan kutubxonalarni ishlatma.** Ular akkaunt bloklanishi xavfini tug'diradi va bizga kerak emas.

### HTML tuzilishi (taxminiy, albatta jonli sahifada tekshir)

Quyidagi selektorlar ma'lum holatga asoslangan, lekin Telegram ularni o'zgartirishi mumkin. **Kod yozishdan oldin 2–3 ta haqiqiy kanal sahifasini yuklab, tuzilishini o'zing tekshir**, va selektorlarni bitta joyda (masalan `selectors.py`) saqla, keyin oson yangilansin.

| Ma'lumot | Taxminiy selektor |
|---|---|
| Post bloki | `.tgme_widget_message` (atribut `data-post="kanal/123"`) |
| Post matni | `.tgme_widget_message_text` |
| Rasmlar | `.tgme_widget_message_photo_wrap` (`style` ichida `background-image:url('...')`) |
| Video | `.tgme_widget_message_video`, `video` tegi |
| Sana | `time[datetime]` |
| Ko'rishlar | `.tgme_widget_message_views` |
| Imzo (muallif) | `.tgme_widget_message_from_author` yoki shunga o'xshash |
| Forward manbasi | `.tgme_widget_message_forwarded_from_name` |
| Havola ko'rinishi | `.tgme_widget_message_link_preview` |
| Inline tugmalar | `.tgme_widget_message_inline_button` (bo'lsa) |
| Kanal nomi | `.tgme_channel_info_header_title` |
| Obunachilar | `.tgme_channel_info_counter` |

Agar biror kanalda veb-ko'rinish o'chirilgan bo'lsa, xatoni log qil, kanalni `preview_disabled` deb belgila va keyingisiga o't.

---

## 4. Texnologiyalar

- **Python 3.11+**
- **httpx** (HTTP so'rovlar, async bo'lsa yaxshi)
- **selectolax** yoki **BeautifulSoup4** (HTML parsing)
- **SQLAlchemy 2.0** (baza; hozir SQLite, keyin PostgreSQL'ga o'tkazish oson bo'lsin)
- **Alembic** (migratsiyalar)
- **pydantic** (umumiy format sxemasi va validatsiya)
- **APScheduler** yoki oddiy async tsikl (muntazam ishga tushirish)
- **pytest** (testlar)

Kanallar ro'yxati alohida konfiguratsiya faylida: `telegram_channels_door/config/channels.yaml`.

Ma'lumotlar papkasining yo'li qattiq yozilmasin: `settings.yaml` dagi `data_dir` yoki `DOOR1_DATA_DIR` muhit o'zgaruvchisi orqali berilsin. Default qiymat: `../main_yadro/door1_data` (`telegram_channels_door/` ga nisbatan). Yo'lni ishga tushirishda absolyut yo'lga aylantir, shunda parser qaysi papkadan ishga tushirilsa ham to'g'ri joyga yozadi.

---

## 5. Baza sxemasi

Baza fayli: `main_yadro/door1_data/door1.db` (SQLite). Quyidagi jadvallar minimal talab. Nomlar va turlarni yaxshilash mumkin, lekin mazmun saqlansin.

### `sources` — kuzatiladigan manbalar
| Maydon | Izoh |
|---|---|
| `id` | PK |
| `platform` | `telegram` (keyin `instagram` va boshqalar) |
| `username` | kanal username |
| `title` | kanal nomi (oxirgi ko'rilgan) |
| `subscribers` | obunachilar soni (oxirgi ko'rilgan) |
| `category` | ixtiyoriy teg: `news`, `finance`, `blogger`, ... |
| `is_active` | kuzatilsinmi |
| `status` | `ok`, `preview_disabled`, `not_found`, `error` |
| `last_fetched_at`, `last_post_id` | oxirgi yig'ish holati |
| `added_by`, `added_at` | kim, qachon qo'shgan (inspektor qo'shadigan kuzatuv ro'yxati uchun) |

### `items` — umumiy material (yadro aynan shu jadvaldan o'qiydi)
| Maydon | Izoh |
|---|---|
| `id` | PK (UUID) |
| `gate` | `telegram`, `citizen_bot`, `advertiser`, `instagram` |
| `source_id` | `sources` ga FK (fuqaro botidan kelganda bo'sh bo'lishi mumkin) |
| `external_ref` | manbadagi identifikator, masalan `kanal/123` |
| `url` | `https://t.me/kanal/123` |
| `text` | post matni (toza, HTML'siz) |
| `text_html` | post matni asl HTML ko'rinishida |
| `language_hint` | ixtiyoriy, oddiy aniqlash (`uz-latn`, `uz-cyrl`, `ru`, `mixed`) |
| `posted_at` | manbadagi sana (UTC) |
| `fetched_at` | biz yig'gan vaqt (UTC) |
| `views` | ko'rishlar |
| `author_signature` | post imzosi (bo'lsa) |
| `forwarded_from` | forward manbasi (bo'lsa) |
| `is_edited` | tahrirlanganmi |
| `content_hash` | matn + media hashlaridan olingan sha256 |
| `analysis_status` | `pending` (default), `processing`, `done`, `error`. Yadro shu maydon orqali navbat oladi |
| `raw_meta` | JSON, parser topgan qolgan hamma narsa |

`(gate, external_ref)` juftligi unikal bo'lsin.

### `media` — rasm va videolar
| Maydon | Izoh |
|---|---|
| `id` | PK |
| `item_id` | FK |
| `type` | `image`, `video`, `document` |
| `original_url` | Telegram'dagi havola |
| `local_path` | yuklab olingan fayl yo'li |
| `sha256` | fayl hashi |
| `mime`, `size_bytes`, `width`, `height`, `duration_sec` | bo'lsa |
| `position` | postdagi tartibi |

Fayllar `main_yadro/door1_data/media/<sha256[:2]>/<sha256>.<ext>` ko'rinishida saqlansin (takrorlar bir marta saqlanadi). Bazadagi `local_path` **`door1_data/` ga nisbatan** yozilsin (masalan `media/ab/abcd....jpg`), absolyut yo'l emas: shunda papka boshqa kompyuterga ko'chirilsa ham ishlaydi.

### `entities` — postdan ajratilgan "kim" ma'lumotlari
Bu jadval **"kim reklama qilgan"** degan savolga javob uchun xom material. Bu yerda faqat topilganini yoz, xulosa chiqarma: kim reklama beruvchi ekanini yadro hal qiladi.

| Maydon | Izoh |
|---|---|
| `id` | PK |
| `item_id` | FK |
| `type` | `url`, `domain`, `tg_username`, `tg_link`, `phone`, `email`, `hashtag`, `button_url`, `stir` (9 xonali raqam ehtimoli), `license_no` (topilsa) |
| `value` | normallashtirilgan qiymat (telefon `+998XXXXXXXXX`, domen kichik harfda) |
| `raw` | postdagi asl ko'rinishi |
| `context` | atrofidagi 50–100 belgi |

Muhim: **kanal o'zi "tarqatuvchi"** (qonunda reklama tarqatuvchi), postda tilga olingan kompaniya, havola, telefon esa **"reklama beruvchi"** bo'lishi ehtimoli. Ikkalasi ham saqlanadi, chunki qonun javobgarlikni ular o'rtasida taqsimlaydi.

### `snapshots` — dalil
| Maydon | Izoh |
|---|---|
| `id` | PK |
| `item_id` | FK |
| `html` | shu postning asl HTML bloki, yoki `main_yadro/door1_data/snapshots/` dagi faylga nisbiy yo'l |
| `html_sha256` | HTML hashi |
| `captured_at` | olingan vaqt (UTC) |
| `page_url` | qaysi sahifadan olingan |

Har bir yangi post uchun birinchi snapshot majburiy. Post keyin tahrirlansa (`content_hash` o'zgarsa), **eski yozuvni o'zgartirma**: yangi snapshot qo'sh, `items` ni yangila va `is_edited = true` qil. Tarix yo'qolmasin.

### `fetch_runs` — yig'ish jurnali
Har bir aylanish: boshlanish/tugash vaqti, kanal, nechta yangi/tahrirlangan post, xatolar. Bu ham dalil zanjirining bir qismi.

### Kelajak uchun (hozir qurma, faqat joy qoldir)
Yadro keyinroq `analyses` va `violations` jadvallarini qo'shadi (`item_id` ga bog'langan). `items.analysis_status` shu uchun kerak.

---

## 6. Umumiy format (yadroga beriladigan ko'rinish)

Har bir eshik oxir-oqibat yadroga quyidagi pydantic modelni beradi. `items` + `media` + `entities` dan yig'iladi.

Bu model **yadroga tegishli**, shuning uchun uni `main_yadro/core_contract.py` da e'lon qil. Bu hozirgi vazifada `main_yadro/` ga yoziladigan yagona kod fayli. Keyingi eshiklar ham shu shartnomaga moslashadi. Eshik kodi uni import qilishi kerak bo'lsa, `main_yadro/` ni o'rnatiladigan kichik paket qil (`pyproject.toml` bilan, `pip install -e ../main_yadro`), `sys.path` bilan o'ynama.

```python
class MediaRef(BaseModel):
    type: Literal["image", "video", "document"]
    local_path: str
    sha256: str
    mime: str | None = None

class EntityRef(BaseModel):
    type: str
    value: str
    context: str | None = None

class CoreInput(BaseModel):
    item_id: str
    gate: Literal["telegram", "citizen_bot", "advertiser", "instagram"]
    source: dict          # platform, username, title, subscribers
    url: str | None
    text: str
    media: list[MediaRef]
    entities: list[EntityRef]
    posted_at: datetime | None
    fetched_at: datetime
    evidence_snapshot_id: str
```

Bitta funksiya bo'lsin: `get_pending_items(limit) -> list[CoreInput]`, u `analysis_status = 'pending'` bo'lganlarni qaytaradi va media yo'llarini `door1_data/` ga nisbatan absolyut yo'lga aylantirib beradi. Uni `main_yadro/` ichida joylashtir (masalan `main_yadro/readers/door1.py`), chunki uni yadro chaqiradi va keyin har bir eshik uchun shunday o'quvchi qo'shiladi.

---

## 7. Parser ishlash tartibi

1. `config/channels.yaml` dan faol kanallarni o'qi, `sources` bilan sinxronla.
2. Har bir kanal uchun `t.me/s/<username>` ni yukla.
3. Kanal ma'lumotlarini (nom, obunachilar) yangila.
4. Har bir post blokini parse qil:
   - yangi bo'lsa: `items`, `media` (yuklab ol), `entities`, `snapshots` ga yoz;
   - mavjud, lekin `content_hash` boshqa bo'lsa: tahrir sifatida qayd qil (5-bo'limga qara);
   - o'zgarmagan bo'lsa: faqat `views` ni yangila.
5. **Birinchi ishga tushirishda** (`last_post_id` bo'sh): `?before=` bilan orqaga sahifala, chuqurlik konfiguratsiyada (masalan oxirgi 500 post yoki 30 kun).
6. **Keyingi ishga tushirishlarda**: faqat `last_post_id` dan yangilarini ol.
7. `fetch_runs` ga yoz.

Ishga tushirish rejimlari:
- `python -m parser run-once` — bir marta aylanib chiqadi
- `python -m parser daemon` — har N daqiqada (konfiguratsiyada, default 15)
- `python -m parser backfill <username>` — bitta kanalni chuqur yig'ish
- `python -m parser add-channel <username> [--category ...]` — kuzatuv ro'yxatiga qo'shish

---

## 8. Xulq qoidalari (majburiy)

- **Faqat ochiq kanallar.** Yopiq kanal, guruh yoki shaxsiy chatlarga kirishga urinma.
- **Odob bilan so'rov:** kanallar orasida 2–5 soniya tasodifiy kutish, bitta vaqtda ko'pi bilan 2–3 ta parallel so'rov, aniq `User-Agent`. 429 yoki 5xx da eksponensial kutish bilan qayta urinish.
- **Idempotentlik:** bir xil postni ikki marta yozma. Parser istalgan vaqtda to'xtatilib qayta ishga tushirilsa ham baza buzilmasin.
- **Vaqt:** hamma vaqtlar UTC'da saqlansin.
- **Xatoga chidamlilik:** bitta kanal yoki bitta post xatosi butun aylanishni to'xtatmasin. Xatoni log qil va davom et.
- **Media hajmi:** katta fayllar uchun limit (masalan 50 MB), oshsa faqat havola va metadata saqlansin.

---

## 9. Loyiha tuzilmasi (taklif)

```
solid_add/
├── main_yadro/
│   ├── pyproject.toml          # kichik paket, eshiklar import qilishi uchun
│   ├── core_contract.py        # CoreInput va boshqa umumiy modellar
│   ├── readers/
│   │   └── door1.py            # get_pending_items(): door1.db -> CoreInput
│   └── door1_data/             # .gitignore ga qo'sh (faqat ma'lumot)
│       ├── door1.db
│       ├── media/
│       └── snapshots/
│
└── telegram_channels_door/
    ├── pyproject.toml
    ├── README.md
    ├── config/
    │   ├── channels.yaml
    │   └── settings.yaml       # data_dir: ../main_yadro/door1_data
    ├── db/
    │   ├── models.py
    │   └── migrations/         # alembic, baza manzili settings'dan olinadi
    ├── parser/
    │   ├── __main__.py         # CLI
    │   ├── fetcher.py          # HTTP
    │   ├── selectors.py        # barcha CSS selektorlar bitta joyda
    │   ├── parse.py            # HTML -> ma'lumot
    │   ├── entities.py         # telefon, havola, @username va h.k. ajratish
    │   ├── media.py            # yuklab olish va hash
    │   └── store.py            # bazaga yozish, tahrirlarni aniqlash
    └── tests/
        ├── fixtures/           # haqiqiy t.me/s sahifalaridan saqlangan HTML
        └── ...
```

`main_yadro/door1_data/` ichidagi fayllar git'ga tushmasin (baza, media, snapshotlar). Papkaning o'zi qolishi uchun ichiga `.gitkeep` qo'y.

---

## 10. Testlar

- 2–3 ta haqiqiy kanal sahifasini `tests/fixtures/` ga saqla va parserni ular ustida test qil (tarmoqsiz).
- `entities.py` uchun alohida testlar: O'zbekiston telefon raqamlari turli yozilishda (`+998 90 123 45 67`, `90-123-45-67`, `(90) 1234567`), `t.me` havolalari, `@username`, domenlar.
- Tahrirni aniqlash testi: bir xil post ikki xil matn bilan kelganda ikkita snapshot bo'lishi va `is_edited = true`.
- Idempotentlik testi: bir sahifani ikki marta yozish natijasida dublikat bo'lmasligi.

---

## 11. Qabul qilish mezonlari

Ish tugagan hisoblanadi, agar:

- [ ] `channels.yaml` dagi 20+ kanaldan `run-once` xatosiz ishlaydi (veb-ko'rinishi o'chirilganlar bundan mustasno, ular log qilinadi).
- [ ] Har bir postda matn, sana, URL, media (yuklab olingan, hash bilan) va kamida bitta snapshot bor.
- [ ] Postdagi telefonlar, havolalar, `@username` va inline tugma havolalari `entities` ga ajratilgan.
- [ ] `get_pending_items()` to'g'ri `CoreInput` ro'yxatini qaytaradi.
- [ ] Ikkinchi `run-once` dublikat yaratmaydi.
- [ ] `daemon` rejimi soatlab barqaror ishlaydi.
- [ ] Baza, media va snapshotlar faqat `main_yadro/door1_data/` da; `telegram_channels_door/` da ma'lumot fayli yo'q.
- [ ] Parser `solid_add/` dan ham, `telegram_channels_door/` dan ham ishga tushirilganda bir xil joyga yozadi.
- [ ] README'da: o'rnatish, kanal qo'shish, ishga tushirish rejimlari.

---

## 12. Hozir qilinmaydigan ishlar

- AI tahlil, OCR, nutqni matnga o'girish (yadro vazifasi)
- Admin panel
- Telegram botlar (2 va 3-eshik)
- Instagram
- Qonun buzilishi haqida har qanday xulosa: parser faqat yig'adi va saqlaydi, baho bermaydi.

---

## 13. Ish uslubi bo'yicha talablar

- Git: commit va branch'lar loyiha egasi nomidan bo'lsin. Branch nomlarida yoki commit xabarlarida "claude" so'zi bo'lmasin, commit'larga co-author qatorlari qo'shilmasin.
- Kodga "nima qildim / qanday edi, qanday bo'ldi" degan izohlar yozma. Faqat haqiqatan foydali, ogohlantiruvchi izohlar qoldirilsin (masalan, selektor nima uchun shunday, yoki Telegram cheklovi haqida).
- Kichik, mantiqiy qadamlar bilan ishlab, har bir qadamdan keyin ishlashini tekshir.
- Selektorlarni jonli sahifada tekshirmay turib parser yozma.
