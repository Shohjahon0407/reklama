# Ichki monitoring paneli

Jamoa uchun veb-panel. Unda parser (1-eshik) va yadro holatini, kanallarni, yangi postlar oqimini va har bir postning
to'liq tahlilini ko'rish mumkin: ajratilgan mazmun, qoida signallari, dalil va narx. Xarajat, qoidalar va qonun
manbalari ham shu yerda.

Panel `main_yadro/door1_data/door1.db` va `main_yadro/core_data/core.db` ni **faqat o'qish rejimida** ochadi
(`mode=ro`, `query_only`). U parser daemon yoki yadro bilan bir vaqtda ishlaydi va ularni to'xtatmaydi. Yozish amallari (pastda) parser hamda Yadroning o'z funksiyalari orqali bajariladi.

## O'rnatish

Python 3.11+. `solid_add/` ichida, parser va yadro bilan bir xil muhitda:

```bash
cd solid_add
source .venv/bin/activate
pip install -e ./main_yadro -e ./telegram_channels_door -e "./admin_panel[dev]"
```

Agar `main_yadro` va `telegram_channels_door` allaqachon o'rnatilgan bo'lsa, `cd admin_panel && pip install -e .`
yetarli. Node.js yoki build bosqichi kerak emas: HTMX va Pico.css `panel/static/vendor/` da lokal fayl sifatida
turadi (htmx 2.0.4, Pico 2.0.6).

## Ishga tushirish

```bash
cd admin_panel
python -m panel                  # http://127.0.0.1:8080
python -m panel --port 8090
```

Buyruq istalgan papkadan bir xil ishlaydi: yo'llar `admin_panel/` ga nisbatan absolyut yo'lga aylantiriladi.

**Sandbox (mock tahlillar bilan sinash).** Real `core.db` hali bo'sh bo'lsa, yadroning sandbox nusxasida
ko'rish mumkin:

```bash
cd main_yadro
python -m yadro sandbox --fresh                                  # door1.db nusxasi (parser ishlab tursa ham xavfsiz)
python -m yadro run-once --sandbox --provider mock --limit 200   # faqat core_data/sandbox/ ga yozadi
cd ../admin_panel
PANEL_DOOR1_DATA_DIR=../main_yadro/core_data/sandbox/door1_data \
PANEL_CORE_DB=../main_yadro/core_data/sandbox/core.db python -m panel --port 8098
```

Sandbox rejimida har sahifa tepasida "SANDBOX" lentasi turadi. Kanal ro'yxatini o'zgartirish bu rejimda o'chiq,
chunki `channels.yaml` haqiqiy parserga tegishli.

**Demo nusxa (`DATA_ROOT`).** `python -m yadro demo-snapshot` yaratgan papkani panel faqat o'qib ko'rsatadi:

```bash
DATA_ROOT=/yo'l/demo_data/20261202-052739Z python -m panel      # yoki: python -m panel --data-root /yo'l/...
```

Yo'llar yadro bilan bir xil: `door1_data/`, `core_data/core.db`, `core_data/evidence/`, `core_data/digests/`,
`knowledge/`, `eval/`. `PANEL_DOOR1_DATA_DIR`, `PANEL_CORE_DB`, `PANEL_KNOWLEDGE_DIR` bu rejimda hisobga olinmaydi.
Bazalar `mode=ro&immutable=1` bilan ochiladi (fleshka yoki faqat o'qiladigan diskdan ham), papkaga hech narsa
yozilmaydi. Barcha harakatlar o'chiq (403), `actions.log` yozilmaydi, tarmoqqa chiqilmaydi. Sarlavhada
"DEMO (nusxa vaqti)" turadi, jarayon chiroqlari kulrang, "bugun" hisoblagichlari nusxa olingan vaqtga nisbatan
sanaladi. Nusxaga ko'chirilmagan media o'rnida "nusxada yo'q" yoziladi.

**Tarmoqqa ochish (parol bilan).** Default holatda panel faqat `127.0.0.1` da tinglaydi. Boshqa manzilda faqat
login/parol bilan ishga tushadi:

```bash
PANEL_USER=jamoa PANEL_PASSWORD='uzun-parol' python -m panel --host 0.0.0.0
```

Parol berilmasa, panel ishga tushmaydi va sababini aytadi. Tarmoq rejimida `/docs` (OpenAPI) o'chiriladi. Basic
auth parolni shifrlamaydi, shuning uchun ishonchsiz tarmoqda HTTPS beruvchi reverse proxy orqali oching.

## Sozlamalar

Muhit o'zgaruvchilari. Nisbiy yo'llar `admin_panel/` ga nisbatan.

| O'zgaruvchi | Default | Izoh |
|---|---|---|
| `PANEL_DOOR1_DATA_DIR` | `../main_yadro/door1_data` | `door1.db` va `media/` shu papkada |
| `PANEL_CORE_DB` | `../main_yadro/core_data/core.db` | yo'q bo'lsa ham panel ishlaydi ("Yadro hali natija yozmagan") |
| `PANEL_KNOWLEDGE_DIR` | `../main_yadro/knowledge` | qoidalar va manbalar |
| `PANEL_CHANNELS_YAML` | parserning `config/channels.yaml` | kanal harakatlari shu faylni o'zgartiradi |
| `PANEL_LOGS_DIR` | `logs` | `actions.log` (harakatlar jurnali) |
| `DATA_ROOT` | — | demo nusxa papkasi: faqat o'qish, harakatlar o'chiq (`--data-root` ham bo'ladi) |
| `PANEL_HOST`, `PANEL_PORT` | `127.0.0.1`, `8080` | `--host`, `--port` ham bo'ladi |
| `PANEL_USER`, `PANEL_PASSWORD` | — | ikkalasi berilsa HTTP Basic auth yoqiladi |

Parser intervali (tizim holatidagi "2 × interval" qoidasi uchun) ishlab turgan daemon buyrug'idagi `--interval` dan
olinadi, u bo'lmasa parserning `settings.yaml` faylidan.

## Kundalik kuzatuv

Bosh sahifadagi TV va ijtimoiy tarmoq kartalari joriy tahlillar sonini ko'rsatadi va dalili tasdiqlangan natijalarni ochadi.
**Sozlamalar → Monitoring holati** sahifasidagi **Hozir skan qilish** faol `high` va `control` kanallariga qo'lda yig'ish so'rovini beradi.
Joriy yig'ish tugagach parser navbatdagi so'rovni oladi. Parser o'chiq bo'lsa, panel bir martalik
yig'ishni boshlaydi. Yangi postlar **Manbalar**da, dalili tasdiqlangan yoki tekshiruv talab qiladigan
reklamalar **Buzilishlar**da ko'rinadi. Yadro o'chiq bo'lsa, postlar tahlil navbatida qoladi.

Tezkor skan va kanal rasmlari uchun parser bazasi `0004` yoki undan yangi reviziyada bo'lishi kerak.
Parser ishga tushganda migratsiyalar qo'llanadi. Uzoq vaqt ishlab turgan parser daemonini bu qism
yangilanganda qayta ishga tushiring. Eski DEMO nusxalari faqat o'qish uchun ochiladi.

## Sahifalar

- **Bosh sahifa** (har 15 soniyada yangilanadi): parser, yadro va diskning yashil, sariq yoki qizil holati; bugungi
  va jami raqamlar; xavf darajalari va toifalar; oxirgi 10 voqea. "Bugun" deganda Toshkent kuni (00:00 dan)
  tushuniladi.
  - **Parser**: `door1_data/.parser.lock` ni hech kim ushlab turmasa, holat darhol qizilga o'tadi (`/proc/locks`
    orqali tekshiriladi, panel lockni olishga urinmaydi). Jarayon bor-u, lekin 2 × intervaldan beri aylanish
    bo'lmasa ham qizil; 1,2 × intervaldan oshsa sariq.
  - **Yadro**: `.yadro.lock`, oxirgi tahlil vaqti, `processing` dagi elementlar soni (30 daqiqadan eskisi bo'lsa
    sariq) va oxirgi xato.
  - **Disk**: 10 GB dan kam bo'lsa qizil, 20 GB dan kam bo'lsa sariq.
- **Kanallar**: statistika, saralash, qidiruv; kanal qo'shish (daraja bilan), daraja (tier) o'zgartirish,
  faollashtirish va o'chirish. `skipped_by_policy` holatidagi postlar "kanal darajasi bo'yicha o'tkazildi" deb
  ko'rsatiladi (o'chirilmagan; qaytarish: `python -m yadro reprocess --channel <kanal>`).
- **Lenta**: 50 tadan, filtrlar URL'da saqlanadi (havolani jamoaga yuborsa bo'ladi). Yangi postlarni avtomatik
  yuklash ham bor.
- **Post sahifasi**: asl post, media (video o'ynaydi va oldinga suriladi), entities, snapshotlar va versiyalar
  orasidagi farq, barcha tahlillar.
  - Tahlil ichida: bosqichlar, modellar, narx, mazmun bo'laklari, prefilter, buzilishlar, reyestr va xom JSON.
  - Iqtibos o'zi topilgan bo'lak ichida sariq rang bilan belgilanadi. Yadro ofsetni `combined_text` ga emas, aynan
    shu bo'lakka nisbatan saqlaydi.
- **Buzilishlar**: barcha signallar va filtrlar. Tepada har qoida uchun "iqtibosi topilmagan" signallar ulushi
  ko'rsatiladi: shu orqali modelni "to'qib chiqarishga" undayotgan qoidani ko'rish mumkin.
- **Yadro 0002 ma'lumotlari** (core.db shu reviziyada bo'lsa):
  - post sahifasida triage (skip, cheap yoki full; ball, sabablar, nazorat namunasi), doira (kanal auditoriyasi) va
    **"⚑ ilgari jarimaga tortilgan"** belgisi. Belgi `knowledge/precedents/` dagi moslik bo'lib, hukm emas;
  - kanallar sahifasida "Doira" ustuni (`source_scope`);
  - xarajat sahifasida tahlil ishga tushishlari (`costs`);
  - qoidalar sahifasida pretsedentlar ro'yxati.

  0001 reviziyadagi core.db'da bu bo'limlar ko'rinmaydi, qolgani odatdagidek ishlaydi.
- **Doiradan tashqari tahlillar** (`scope = out_of_scope`) standart holatda hisobotlarga kirmaydi: bosh sahifa
  raqamlari (ular alohida "N ta doiradan tashqari" deb yoziladi), kanal statistikasi, buzilishlar va qoida
  statistikasi, lentadagi tahlil filtrlari. Ularni ham ko'rish uchun "doiradan tashqarilar ham" belgisini qo'ying (API'da
  `all_scopes=1`). Post sahifasi, xom lenta va xarajat filtrlanmaydi.
- **Yadro 0003 ma'lumotlari** (v3):
  - post sahifasida "inspektor tekshiruvi kerak" belgisi va sabablari (`review_reasons`), reklama beruvchi
    (nomi, turi, litsenziya haqida aytilgani, xizmat);
  - signal holati: tasdiqlangan / tekshirish kerak / "belgilanmagan (v3 dan oldingi)";
  - reyestr natijalari yadroning o'z so'zlari bilan: "rasmiy ro'yxatda topildi", "rasmiy ro'yxatda topilmadi",
    "bir nechta mos yozuv - aniqlashtirish kerak", "tekshirilmadi / reyestr mavjud emas", "litsenziya muddati
    o'tgan". "Topilmadi" hukm emas, "tekshirish kerak" sifatida ko'rsatiladi. Eski tahlillardagi model matnida
    "litsenziyasiz" bo'lsa, u dalil paketidagi kabi "litsenziyasi rasmiy ro'yxatda topilmagan" deb ko'rsatiladi
    (xom JSON o'zgarmaydi);
  - **dalil paketlari**: `/evidence/{id}.zip` faqat `core_data/evidence/` ichidagi, joriy (eng yangi) qatorning
    zip'ini yuklab beradi (attachment). Paket post bo'yicha nomlangani uchun qayta qurilganda eski qatorlar tarix
    bo'lib qoladi. Zip sha256 qayta hisoblanib (keshlanadi), bazadagisi bilan solishtiriladi;
  - lenta va buzilishlarda "faqat tekshirish kerak", "signal holati" filtrlari; bosh sahifada hisoblagichlar.
- **O'chirilgan postlar** (door1 0002, `python -m parser check-deleted`): "o'chirilgan deb aniqlangan <vaqt>
  (oxirgi tekshiruv <vaqt>)". `deleted_at` bir marta qo'yiladi va qoladi; snapshot va media saqlanadi.
- **Dalillar**: barcha dalil paketlari, sha256 va yuklab olish.
- **Voronka**: kuzatilayotgan kanallar olib boradigan nomlar. Ball va nomzod shartlari yadroniki
  (`python -m yadro suggest-channels` bilan bir xil: `yadro.funnel` risklari va `suggestion_problem`), natija 2 daqiqa
  keshlanadi. "Qo'shish" tugmasi oddiy kanal qo'shish harakati (tasdiq bilan); guruh, shaxs va botlar faqat
  "kontaktlar xaritasi"da, tavsiya qilinmaydi.
- **Reyestrlar**: `knowledge/registries/*.csv` + `*.meta.yaml`: yozuvlar soni, holatlar, olingan sana, manba, TODO,
  sha256 tekshiruvi; har reyestr ichida qidiruv. `licenses.csv` va `risky_domains.csv` boshqa format, ro'yxatga kirmaydi.
- **Baholash**: `eval/batch_*` partiyalari va yorliqlash jarayoni. Model natijasi (`report.md`) faqat alohida
  hisobot sahifasida; `view.html` panel orqali berilmaydi (ko'r-ko'rona yorliqlash).
- **Digest va hisobotlar**: `core_data/digests/` fayllari (`.md` matn sifatida, `.html` skriptsiz, alohida, CSP
  sandbox) va `core_data/reports/channel_report_*.md` kanal hisobotlari.
- **Jarayonlar**: parser aylanishlari, `fetch_runs`, kanal xatolari, video navbati, yadro xatolari.
- **Xarajat**: kun (Toshkent), model, bosqich va tahlil turi bo'yicha; bitta post va bitta reklama narxi.
- **Qoidalar va Manbalar**: qoidalar signallari va signal soni bilan; manbalar va tasdiqlash ekrani.

## Harakatlar

Ular panelning yagona yozadigan joylari. Har biri tasdiqlash oynasi bilan `POST` orqali yuboriladi va
`logs/actions.log` ga JSON qator sifatida yoziladi: vaqt, ism, Basic-auth login, IP, harakat, natija. Ism
yuqoridagi maydondan olinadi va cookie'da eslab qolinadi.

| Harakat | Qanday bajariladi |
|---|---|
| Daraja (tier) | `parser.manage.set_tier`: `channels.yaml` dagi `tier:` (high, control, off) matn sifatida o'zgaradi, `sources` sinxronlanadi; parser ham o'z `door1_data/logs/actions.log` iga `panel:<ism>` nomidan yozadi. Postlar o'chirilmaydi |
| Kanal qo'shish | Forma `high` darajasini taklif qiladi, `control` ham tanlanadi. `parser.manage.add_channel` kanalni t.me da tekshiradi va `channels.yaml` hamda `sources` ga yozadi. Parser keyingi aylanishda yig'ishni boshlaydi. Javobda kanal lentasiga havola bor. |
| Faollashtirish / o'chirish | `parser.manage.set_channel_active`: `channels.yaml` dagi yozuvni matn sifatida tahrirlaydi (izohlar saqlanadi), keyin `sources` ni fayldan sinxronlaydi. Fayl asosiy manba: daemon har aylanishda undan o'qiydi |
| Qayta tahlilga yuborish | `main_yadro.readers.door1.mark_status(..., "pending", expect=("done","error"))` — `python -m yadro reprocess` bilan bir xil |
| Manbani tasdiqlash | `yadro.knowledge.mark_source_verified`: YAML'da faqat `verified: true`, `verified_at`, `verified_by` o'zgaradi, qolgan baytlar o'zgarmaydi |

Yodda tuting:
- **Qayta tahlil keshdan bir xil natija berishi mumkin.** Qoidalar, promptlar va modellar o'zgarmagan bo'lsa, LLM
  keshi (`api_calls`) o'sha javobni $0 ga qaytaradi. `error` holatidagi post qaytarilganda urinishlar hisobi nolga
  tushmaydi, shuning uchun bitta qo'shimcha urinish beriladi.
- **Manbani tasdiqlash `rules_version` ni o'zgartirmaydi**: `knowledge_version` `verified*` maydonlarini hisobga
  olmaydi. Ishlab turgan yadro tasdiqni qayta ishga tushgandan keyin ko'radi. Eski tahlillarda `source_verified`
  tahlil paytidagi qiymat bo'lib qoladi; post sahifasi uning yonida manbaning joriy holatini ham ko'rsatadi.

Panel parser yoki yadroni ishga tushirmaydi va to'xtatmaydi.

## JSON API

Har sahifaning ma'lumoti JSON sifatida ham olinadi. Parametrlar sahifadagi bilan bir xil:

```
GET  /api/status            GET /api/items?risk=high&only_ads=1&page=2     GET /api/runs
GET  /api/channels          GET /api/items/{id}                           GET /api/costs
GET  /api/violations        GET /api/rules   GET /api/sources   GET /api/sources/{ref}
GET  /api/evidence          GET /api/funnel  GET /api/registries   GET /api/registries/{name}?q=
GET  /api/eval              GET /api/digests                        GET /evidence/{id}.zip
POST /api/actions/channels                     {"username", "category", "tier", "operator"}
POST /api/actions/channels/{username}/active   {"active", "operator"}
POST /api/actions/channels/{username}/tier     {"tier", "operator"}
POST /api/actions/items/{id}/requeue           {"operator"}
POST /api/actions/sources/{ref}/verify         {"operator"}
```

Vaqtlar API'da UTC'da (ISO), sahifalarda Toshkent vaqtida. Javob sxemalari `panel/schemas.py` da; lokal rejimda
hujjat `/docs` da. Harakatlarni skript `Content-Type: application/json` bilan yuboradi. Brauzer formalari faqat
panel sahifasidan qabul qilinadi (Origin tekshiruvi).

## Tuzilish

```
panel/
  settings.py     yo'llar, port, auth
  data/           BARCHA SQL shu yerda: db.py (faqat o'qish ulanishlari, core ATTACH), door1.py, core.py,
                  knowledge.py, system.py (lock va disk), status.py (bosh sahifa), compose.py
  actions.py      4 ta harakat va jurnal
  api/  pages/    JSON va HTML marshrutlari (ikkalasi ham data/ ni chaqiradi)
  templates/ static/
```

Yadro sxemasi o'zgarsa, faqat `panel/data/core.py` va `panel/data/db.py` o'zgaradi:
- `CORE_REQUIRED` — majburiy ustunlar. Biri yo'qolsa, panel yiqilmaydi va "sxema kutilganidan farq qiladi" deb
  ko'rsatadi.
- `CORE_OPTIONAL_COLUMNS` va `CORE_OPTIONAL_TABLES` — keyingi migratsiyalarda qo'shilganlari. Ular faqat bazada bor
  bo'lsa o'qiladi.
- `CORE_REVISIONS` — panel biladigan reviziyalar. Bundan yangisi bo'lsa ham panel ishlaydi, faqat ogohlantirish
  chiqaradi.

## Testlar

```bash
cd admin_panel
pytest
```

Testlar haqiqiy bazalarga tegmaydi. `door1.db` va `core.db` har gal parser va yadroning **o'z Alembic
migratsiyalari** bilan tmp papkada yaratiladi va kichik ma'lumot bilan to'ldiriladi (`tests/builder.py`). Shuning
uchun sxema o'zgarsa va panelning SQL'i buzilsa, testlar buni ushlaydi. `Fixture(core_revision="0001")` eski
core.db'ni quradi: panel ikkala reviziyada ham sinab ko'riladi (`tests/test_core_v2.py`).

## Ma'lum cheklovlar

- Jarayon holati Linux'dagi `/proc/locks` orqali aniqlanadi. Boshqa OS'da faqat vaqtga qarab baholanadi.
- Parser daemon emas, cron orqali `run-once` bilan ishga tushirilsa, aylanishlar orasida parser qizil ko'rinadi.
- `items.fetched_at` va `posted_at` da indeks yo'q. Lenta 100 000+ postda sekinlashadi: buni parser
  migratsiyasi bilan hal qilish kerak (panel sxemaga tegmaydi).
- Yozuvchi ulanmagan WAL bazani `mode=ro` da ochganda SQLite bo'sh `-wal` va `-shm` fayllarini yaratadi. Bu
  odatiy holat, bazadagi ma'lumotga ta'sir qilmaydi.
- Hozircha faqat 1-eshik (Telegram). Yangi eshik uchun `panel/data/` ga o'z o'quvchisi qo'shiladi.
