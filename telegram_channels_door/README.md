# 1-eshik: Telegram kanallar parseri

Ochiq Telegram kanallarining veb-ko'rinishidan (`https://t.me/s/<username>`) postlarni muntazam yig'ib,
matn, media, "kim" ma'lumotlari va dalil (asl HTML, hash, vaqt) bilan `main_yadro/door1_data/` ga yozadi.
Login, API kalit yoki foydalanuvchi akkaunti ishlatilmaydi.

Asosiy qoida: **kod shu papkada, ma'lumot `main_yadro/door1_data/` da.** Bu papkaga baza, media yoki log yozilmaydi.

## O'rnatish

Python 3.11+ kerak. `solid_add/` ichida:

```bash
cd solid_add
python3 -m venv .venv            # yoki: uv venv .venv
source .venv/bin/activate
pip install -e ./main_yadro -e "./telegram_channels_door[dev]"
```

`main_yadro` — yadro shartnomasi (`core_contract.py`) va o'quvchilar (`readers/door1.py`) bo'lgan kichik paket;
eshik uni oddiy paket sifatida import qiladi.

Baza birinchi ishga tushirishda o'zi yaratiladi va migratsiyalar (Alembic) avtomatik qo'llanadi.
Qo'lda ham mumkin: `cd telegram_channels_door && alembic upgrade head`.

## Ishga tushirish

Buyruqlar istalgan papkadan bir xil ishlaydi (`solid_add/` dan ham, `telegram_channels_door/` dan ham) —
ma'lumot doim bitta joyga yoziladi.

```bash
python -m parser run-once                     # navbati kelgan kanallarni bir marta aylanib chiqadi (tier bo'yicha)
python -m parser daemon                       # har 15 daqiqada (settings.yaml: daemon.interval_minutes)
python -m parser daemon --interval 5          # boshqa interval bilan
python -m parser backfill kunuz               # bitta kanalni chuqur yig'ish (deep_backfill chegaralari)
python -m parser backfill kunuz --max-posts 2000 --days 90
python -m parser add-channel uzumbank --tier control --category finance   # --tier majburiy
python -m parser set-tier kunuz high          # tier'ni o'zgartirish (channels.yaml + baza + actions.log)
python -m parser purge-media --tier off --videos-only --dry-run   # qancha joy bo'shashi mumkin (o'chirmaydi)
python -m parser fetch-media                  # navbatdagi videolarni hozir, vaqt cheklovisiz yuklash
python -m parser fetch-media --deferred       # deferred videolarni ham (media.max_mb gacha) qayta urinish
python -m parser status                       # kanallar (tier ustuni bilan) va jadvallardagi yozuvlar soni
python -m parser reparse-entities             # saqlangan postlarning entities'ini snapshotlardan qayta chiqarish
python -m parser reparse-entities --channel algotredinguzb --limit 100
python -m parser check-deleted                # yadro high/medium deb baholagan postlar hali kanaldami
python -m parser check-deleted --risk high --limit 50 --force
```

`reparse-entities` tarmoqqa chiqmaydi: har postning oxirgi snapshot HTML'i qayta o'qiladi, entities
almashtiriladi (yangi turlar paydo bo'ladi), hujjat metadata'si yangilanadi. Idempotent, daemon ishlab
turganda ham ishlatsa bo'ladi (qisqa tranzaksiyalar, lock olmaydi).

- Birinchi marta kanal yig'ilganda (`last_post_id` bo'sh) `?before=` bilan orqaga yuriladi:
  `backfill.max_posts` (150) yoki `backfill.max_days` (14) — qaysi biri oldin kelsa.
- Keyingi safar faqat oxirgi ko'rilgan postdan yangilari olinadi. Eng yangi sahifadagi eski postlar ham
  qayta tekshiriladi: ko'rishlar soni yangilanadi, matn yoki media o'zgargan bo'lsa tahrir sifatida yoziladi.
- Har aylanish ikki bosqichli: avval barcha kanallarning postlari, matni, rasmlari, video muqovalari
  va snapshotlari yoziladi; keyin videolar alohida navbatda yuklanadi (`videos.budget_minutes`,
  default 10 daqiqa). Ulgurmagan videolar `queued` holatida keyingi aylanishni kutadi — sekin video
  aylanishni to'xtatmaydi.
- Bir vaqtda faqat bitta yig'uvchi jarayon ishlaydi (`door1_data/.parser.lock`). Ikkinchisi xato bilan chiqadi.
- `daemon` `Ctrl+C`/`SIGTERM` da joriy aylanishni to'xtatib, toza chiqadi. Doimiy ishlatish uchun masalan
  systemd yoki `tmux` ichida: `python -m parser daemon`.

Chiqish kodlari: `0` — hammasi joyida (veb-ko'rinishi o'chirilgan kanallar ham shu jumladan),
`1` — kamida bitta kanalda xato, `2` — noto'g'ri argument, `3` — boshqa parser ishlab turibdi.

## Kanal tier'lari

Har kanalning `channels.yaml` dagi `tier:` qiymati uni qanchalik tez-tez va nima bilan yig'ishni belgilaydi:

| tier | parser | yadro |
|---|---|---|
| `high` | har aylanishda; matn, rasmlar va videolar (`videos.max_mb`, 20 MB gacha) | barcha postlar triage'dan o'tadi |
| `control` | `tiers.control_interval_hours` (6 soat) da bir marta: `last_fetched_at` shundan eski bo'lsa; matn va rasmlar (video muqovalari, stikerlar ham), **video yuklanmaydi** | faqat 10% tanlanma va kuchli signalli postlar |
| `off` | yig'ilmaydi: kanalga **hech qanday so'rov** ketmaydi | yangi tahlil yo'q |

- `tier` berilmagan kanal `off` hisoblanadi. Boshqa qiymat (`medium` va h.k.) — xato, kanal nomi bilan
  (`ChannelConfigError`); fayl o'qilmaydi va aylanish boshlanmaydi. YAML'dagi qo'shtirnoqsiz `off` ham to'g'ri o'qiladi.
- `active: false` avvalgidek ishlaydi: tier qanday bo'lmasin, kanal daemon aylanishida yig'ilmaydi.
- Baza: `sources.tier` (migratsiya `0003`) fayldagidek yoziladi (`high`/`control`/`off`; `NULL` — `off`);
  `is_active` — fayldagi `active`. Har aylanish boshida fayldan sinxronlanadi; yadro `sources.tier` ni faqat o'qiydi.
- `off` kanalga so'rov yo'q: daemon/run-once aylanishi, video navbati, `fetch-media`, `check-deleted` uni
  o'tkazib yuboradi; `backfill <off kanal>` rad etiladi ("avval tier bering"), ro'yxatda yo'q kanal uchun ham
  (`add-channel --tier ...` taklif qilinadi). `add-channel ... --tier off` kanalni onlayn tekshirmaydi ham.
  Har aylanish log'ida: `tiers: high=N control due=N (not due ...); off, no requests: N (kanallar)`.
- `control` kanal videolari `media` ga `status = skipped`, `meta.reason = "policy: control tier"` bilan
  yoziladi (`meta.downloadable` saqlanadi), video navbatiga tushmaydi. Video navbati (`fetch-media` ham) faqat
  `high` kanallarning videolarini yuklaydi: kanal `control`/`off` ga o'tishidan oldin navbatga tushgan videolar
  `queued` bo'lib kutadi va kanal yana `high` bo'lsa yuklanadi.
- **Hech narsa o'chirilmaydi**: tier o'zgarganda postlar, snapshotlar va media joyida qoladi, faqat holat
  o'zgaradi; har qaror qaytariladi (`set-tier` bilan orqaga).

`python -m parser set-tier <username> <high|control|off>`:

- faqat ro'yxatdagi kanal uchun (yo'q bo'lsa — xato, `add-channel --tier ...` taklif qilinadi);
- `channels.yaml` dagi shu yozuvning `tier:` qatorini almashtiradi yoki qo'shadi (izohlar va tartib saqlanadi);
- `sources.tier` darhol yangilanadi (qisqa tranzaksiya; collector lock'i kerak emas), daemon keyingi aylanishda qo'llaydi;
- har urinish (xatolilari ham) `door1_data/logs/actions.log` ga bitta JSON qator bo'lib yoziladi:
  `{"at": "...+00:00", "actor": "cli:<user>", "action": "set_tier", "username": "kunuz", "old_tier": "off",
  "new_tier": "high", "changed": true, "ok": true, "error": null}`.
- Admin panel uchun xuddi shu funksiya: `parser.manage.set_tier(settings, store, username, tier, actor=...)`
  (`journal=False` — panel o'z jurnaliga yozsa).

`python -m parser purge-media --tier off [--videos-only] --dry-run` — shu tier kanallarining saqlangan media
fayllari (`--videos-only`: faqat videolar) soni va hajmi, kanal bo'yicha. Fayllar kontent bo'yicha bitta
saqlanadi, shuning uchun jami har faylni bir marta sanaydi va boshqa tier kanali ham ishlatadigan fayllarni
alohida ko'rsatadi. **Hech narsa o'chirmaydi**: `--dry-run` siz chaqirilsa "deletion is not enabled" deb rad etadi.

## O'chirilgan postlar (`check-deleted`)

Yadro joriy tahlilida `high`/`medium` deb baholagan postlar (`core.db` faqat o'qiladi,
`main_yadro/readers/core.py: risky_items`) `https://t.me/<kanal>/<post_id>?embed=1` orqali tekshiriladi.
Sutkada bir marta ishga tushirish uchun (masalan cron): `python -m parser check-deleted`.

- `--risk high|medium` (takrorlanadi; default ikkalasi), `--limit N` (N >= 1), `--force`.
- Odob (`settings.yaml: deleted`): so'rovlar orasida 3 s, bir ishga tushirishda <= 100 ta so'rov; oxirgi
  24 soatda tekshirilgan post o'tkazib yuboriladi (`--force` bundan mustasno). Avval hech tekshirilmaganlar,
  keyin eng uzoq tekshirilmaganlar. Ketma-ket 3 ta HTTP/tarmoq xatosidan keyin ish to'xtaydi (Telegram
  javob bermayapti), qolganlari keyingi ishga tushirishga qoladi (`max_consecutive_errors`).
- Qaror (2026-12-02 da jonli sahifalardan aniqlangan, `tests/fixtures/embed_*.html`; selektorlar
  `parser/deleted.py` da): `.tgme_widget_message[data-post]` bor — post joyida; `.tgme_widget_message_error`
  "Post not found" — o'chirilgan: `items.deleted_at` (bir marta) va `deleted_checked_at` yoziladi,
  snapshot, media va entities **saqlanib qoladi**; "Channel with username @x not found" — kanal nomi
  o'zgargan yoki kanal yo'q, hech narsa belgilanmaydi (shu kanalning boshqa postlari shu ishga tushirishda
  qayta so'ralmaydi); HTTP/tarmoq xatosi yoki boshqa sahifa — noma'lum, hech narsa o'zgarmaydi (chiqish
  kodi `1`).
- Post qaytib chiqsa `deleted_at` saqlanadi, log'da ogohlantirish bo'ladi.
- `off` (yoki tier'siz) kanallarning postlari so'ralmaydi (`off_tier=N` deb ko'rsatiladi).
- Yig'uvchi lock'ini olmaydi (qisqa UPDATE'lar), daemon ishlab turganda ham ishlatsa bo'ladi.
- Yadro dalil paketi va xulosada buni "post kanal tomonidan o'chirilgan, nusxa saqlangan" deb ko'rsatadi.

## Kanal qo'shish

Kuzatuv ro'yxati: [config/channels.yaml](config/channels.yaml).

```yaml
channels:
  - username: kunuz
    category: news
    tier: high           # high | control | off; yo'q bo'lsa off
  - username: uzumbank
    category: finance
    tier: control
    active: false        # yig'ishni to'xtatish (tarix saqlanadi)
```

- Qo'lda yozish yoki `python -m parser add-channel <username> --tier <high|control|off> [--category ...]` —
  yangi kanal faqat aniq tier bilan qo'shiladi (`--tier` majburiy). U kanalni avval onlayn tekshiradi
  (`off` bo'lsa tekshirmaydi), keyin fayl oxiriga qo'shadi (izohlar saqlanadi) va bazaga yozadi.
- `@kunuz`, `https://t.me/kunuz`, `t.me/s/kunuz` — hammasi qabul qilinadi. Yopiq taklif havolalari
  (`t.me/+...`, `joinchat`) rad etiladi: faqat ochiq kanallar.
- Fayldan olib tashlangan kanal bazada `is_active = false` bo'ladi, ma'lumotlari o'chmaydi.
- Veb-ko'rinishi o'chirilgan kanal `preview_disabled`, mavjud bo'lmagani (yoki kanal emas — guruh,
  foydalanuvchi) `not_found` deb belgilanadi va log qilinadi; aylanish davom etadi.

## Sozlamalar

[config/settings.yaml](config/settings.yaml). Muhim maydonlar:

| Maydon | Default | Izoh |
|---|---|---|
| `data_dir` | `../main_yadro/door1_data` | `telegram_channels_door/` ga nisbatan; ishga tushishda absolyut yo'lga aylanadi |
| `database_url` | bo'sh | bo'sh bo'lsa `sqlite:///<data_dir>/door1.db`; PostgreSQL uchun SQLAlchemy URL |
| `http.max_concurrency` | 3 | bir vaqtdagi so'rovlar (sahifa + media) |
| `delays.between_channels_sec` | 2–5 | kanallar orasida tasodifiy kutish |
| `http.max_retries`, `backoff_*` | 5, 2s..120s | 429/5xx/tarmoq xatosida eksponensial kutish (`Retry-After` hisobga olinadi) |
| `backfill`, `deep_backfill` | 150/14 kun, 3000/365 kun | birinchi yig'ish va `backfill` buyrug'i chuqurligi |
| `media.max_mb` | 50 | rasm va boshqa fayllar; kattasi yuklanmaydi (`too_large`) |
| `media.timeout_sec` | 60 | bitta fayl uchun umumiy vaqt (qayta urinishlar bilan) |
| `media.min_free_gb` | 10 | bo'sh joy shundan kam bo'lsa media yuklash to'xtaydi (log'da ogohlantirish), postlar va snapshotlar yig'ilaveradi |
| `videos.max_mb` | 20 | kattaroq video yuklanmaydi: havola + muqova, holat `deferred` |
| `videos.timeout_sec` | 300 | bitta video uchun umumiy vaqt |
| `videos.max_attempts` | 2 | shuncha muvaffaqiyatsiz/taymaut urinishdan keyin video `deferred` bo'ladi |
| `videos.budget_minutes` | 10 | har aylanishda video navbatiga ajratilgan vaqt |
| `daemon.interval_minutes` | 15 | |
| `tiers.control_interval_hours` | 6 | `control` kanal shundan tez-tez yig'ilmaydi (`last_fetched_at` bo'yicha) |
| `deleted.interval_sec`, `max_per_run`, `recheck_hours`, `max_consecutive_errors` | 3, 100, 24, 3 | `check-deleted` odobi |

Muhit o'zgaruvchilari: `DOOR1_DATA_DIR` (data_dir o'rniga), `DOOR1_DATABASE_URL`, `DOOR1_SETTINGS`
(boshqa settings fayli, masalan sinov uchun).

## Ma'lumotlar qayerda

```
main_yadro/door1_data/
├── door1.db                        # SQLite
├── media/ab/abcd...jpg             # media/<sha256[:2]>/<sha256>.<ext>, har fayl bir marta
├── snapshots/pages/YYYY/MM/DD/...html.gz   # post olingan to'liq sahifa (dalil)
├── logs/parser.log                 # aylanma log, vaqtlar UTC
└── logs/actions.log                # set-tier: har urinish bitta JSON qator
```

Bazadagi barcha yo'llar `door1_data/` ga nisbatan, barcha vaqtlar UTC.

Jadvallar:

- `sources` — kanallar: nom, obunachilar, `tier` (`high`/`control`/`off`, `NULL` = `off`), holat (`pending`, `ok`,
  `preview_disabled`, `not_found`, `error`), `last_post_id`, kim/qachon qo'shgan.
- `items` — yadro o'qiydigan umumiy material. `(gate, external_ref)` unikal (`telegram`, `kunuz/101758`).
  `analysis_status` (`pending` → yadro navbati), `content_hash`, `is_edited`, `raw_meta` (inline tugmalar,
  link preview, reply, poll, albom id'lari, Telegram'ning "edited" belgisi va h.k.).
- `media` — rasm/video/hujjat. Har videoning muqovasi (`meta.kind = video_thumb`) alohida `image` qatori
  sifatida darhol yuklanadi. `status`:
  - `stored` — fayl `media/` da, `sha256` va `local_path` bor (videolar uchun `meta.downloaded_at`);
  - `queued` — video navbatda;
  - `deferred` — video faqat havola + muqova bilan: 20 MB dan katta, taymaut bo'ldi yoki veb-ko'rinish
    uni umuman bermaydi ("Media is too big"). Sababi `meta.reason` da. `meta.downloadable = true` bo'lsa
    keyin `fetch-media --deferred` bilan yuklash mumkin (CDN havolasi eskirgan bo'lsa post sahifasidan
    yangisi olinadi); `false` bo'lsa faqat Telegram ilovasi orqali (`meta.page_url`);
  - `too_large` — video bo'lmagan fayl `media.max_mb` dan katta;
  - `unavailable` — veb-ko'rinish faylni bermaydi (masalan PDF hujjatlar);
  - `skipped_unsafe` — o'rnatish fayli yoki arxiv (APK, EXE, ZIP, RAR, JAR, ...): **hech qachon yuklanmaydi**,
    faqat metadata (`meta.file_name`, `meta.size_text`, `size_bytes`, `mime`) yoziladi. Boshqa yuklashlar ham
    diskka yozilishidan oldin tekshiriladi: URL kengaytmasi, `Content-Type` va birinchi baytlar (PK, MZ, Rar!,
    7z, gzip, ELF ...); "rasm" bo'lib ko'ringan arxiv yoki kutilgan turga mos kelmaydigan binary ham
    `skipped_unsafe` bo'ladi va `media/` ga ham, `.tmp/` ga ham tushmaydi (`parser/safety.py`);
  - `skipped` — ataylab yuklanmadi (diskda joy kam, yuklash o'chirilgan yoki `control` kanal videosi:
    `meta.reason = "policy: control tier"`);
  - `failed` — yuklash xatosi (`meta.reason`).
- `entities` — postdan topilgan "kim" signallari: `url`, `domain`, `tg_link`, `tg_username`, `phone`
  (`+998XXXXXXXXX`), `email`, `hashtag`, `button_url`, `stir`, `license_no`, shuningdek:
  - `forward_source` — forward manbasi: havoladagi `t.me/<name>/<id>` dan username (yozilishi saqlanadi,
    masalan `PICKSAYTPULISHLASH`), havola bo'lmasa ko'rinadigan nom; `raw` — ko'rinadigan nom ("TRONPICK UZB");
  - `ref_link` — query'da `ref`, `rid`, `tag`, `aff`, `promo`, `invite`, `referral` ... bo'lgan havola;
  - `affiliate_id` — `dastur:id`, domen raqami tashlab yuboriladi: `refpa749456.pro`, `refpa27918.com`,
    `refpa-78460.com` dagi `tag=s_1342963m_355c_` → bitta `refpa:s_1342963`; `bchpick.io/?ref=feruz77` →
    `bchpick:feruz77`. Telegram havolalaridagi `&amp;amp;` qayta unescape qilinadi;
  - `promo_code` — "promokod", "pramokod", "промокод", "promo code", "kupon kodi", "kod:" dan keyingi token
    (katta harf yoki raqamli bo'lsa), katta harfda: `KUPON100`;
  - `file_name` — hujjat nomi (`KUPON100.   .apk`), bo'shliqlari bir xillashtirilgan.

  Har biri asl ko'rinishi (`raw`) va atrofidagi matn (`context`) bilan. Bu yerda xulosa yo'q: kanal — tarqatuvchi, postdagi kompaniya/havola/
  telefon — ehtimoliy reklama beruvchi; kimligini yadro hal qiladi.
- `snapshots` — dalil: post blokining asl HTML'i, uning sha256, olingan vaqt, sahifa URL'i, to'liq sahifa
  nusxasi (`page_path`, `page_sha256`), shu versiyaning `content_hash` va holati (`state`: matn + media hashlari).
- `fetch_runs` — har aylanishda har kanal uchun: vaqtlar, rejim, holat, nechta yangi/tahrirlangan/o'zgarmagan,
  xatolar. Video navbati ham alohida qator yozadi (`mode = videos`, `username` bo'sh).

### Tahrirlar

Post qayta ko'rilganda avval arzon tekshiruv (matn, tugmalar, media havolalari); farq bo'lsa media yuklanib,
`content_hash` (normallashtirilgan matn + tugmalar/poll/link preview + rasm sha256 + video davomiyligi/o'lchami)
solishtiriladi. Video fayli keyinroq yuklangani uchun uning hashi `content_hash` ga kirmaydi — video kech
yuklanishi tahrir deb hisoblanmaydi.
O'zgargan bo'lsa: eski snapshot **o'zgartirilmaydi**, yangi versiya qo'shiladi, `items` yangilanadi,
`is_edited = true`, `analysis_status = pending` (yadro qayta tahlil qilsin). Faqat CDN havolasi o'zgarib,
fayl o'sha bo'lsa — tahrir hisoblanmaydi.

## Yadro uchun o'quvchi

```python
from main_yadro.readers.door1 import get_pending_items

for item in get_pending_items(limit=50):     # list[CoreInput]
    item.text, item.media[0].local_path      # media yo'llari absolyut
    item.evidence_snapshot_id                # shu versiyaning snapshot id'si
```

`get_pending_items` faqat o'qiydi; `analysis_status` ni `processing`/`done` ga o'tkazish yadroning ishi.

## Testlar

```bash
cd telegram_channels_door
pytest
```

Testlar tarmoqsiz: `tests/fixtures/` dagi haqiqiy `t.me/s` sahifalari (2026-12-01 da saqlangan) va
soxta HTTP transport ishlatiladi.

## Telegram HTML o'zgarsa

Barcha CSS selektorlar [parser/selectors.py](parser/selectors.py) da. Telegram belgilashni o'zgartirsa:
yangi sahifalarni `tests/fixtures/` ga saqlang (`curl -A "door1-telegram-parser" https://t.me/s/kunuz`),
selektorlarni yangilang va `pytest` ni ishga tushiring.

Ma'lum cheklovlar: veb-ko'rinish hujjat va katta videolarni bermaydi (faqat havola/muqova saqlanadi);
o'chirilgan postlar faqat `check-deleted` tekshirgan (yadro xavfli deb baholagan) postlar uchun belgilanadi
(bazadagi nusxa va snapshotlar baribir qoladi); bir xil
davomiylik va o'lchamdagi boshqa videoga almashtirish tahrir sifatida aniqlanmaydi (muqova o'zgarsa
aniqlanadi); diskda joy kam paytda o'tkazib yuborilgan rasmlar keyin avtomatik yuklanmaydi.
