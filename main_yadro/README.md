# Yadro: reklama muvofiqligi tahlili

Eshiklar (hozircha 1-eshik: Telegram kanallar) yig'gan materialni o'qiydi, reklamami-yo'qmi aniqlaydi,
"Reklama to'g'risida"gi Qonun va boshqa manbalar bo'yicha qoidabuzarlik belgilarini qidiradi, dalilini
(materialdagi aniq iqtibos) tekshiradi va xavf darajasini deterministik hisoblaydi. Natijalar `core.db` da.

Qoidalar:
- `door1.db` faqat o'qiladi (`mode=ro`); yadro u yerga yozadigan yagona narsa — `items.analysis_status`
  (`readers/door1.py: mark_status`, compare-and-set). Admin panel shu statuslarga tayanadi.
- Qonun matni, reyestrlar va pretsedentlar xotiradan yozilmaydi: har yozuvda `source_url` va `verified`.
- Eval yorliqlari va pretsedentlar hech qachon promptga few-shot sifatida qo'shilmaydi.

## O'rnatish

```bash
cd solid_add && source .venv/bin/activate      # eshik bilan bitta .venv
pip install -e "./main_yadro[dev]" -e "./telegram_channels_door[dev]"   # ffmpeg ham kerak (video)
cp main_yadro/.env.example main_yadro/.env    # GEMINI_API_KEY=..., ixtiyoriy AISHA_API_KEY=...
chmod 600 main_yadro/.env
python -m yadro check            # sozlamalar, kalitlar, modellar
python -m yadro check --ping     # + ikki kichik pullik chaqiruv (~$0.005)
```

Model va narxlar: `settings.yaml` (`llm.stages`, `prices`). Hozir: OCR va klassifikatsiya —
`gemini-3.5-flash-lite`, huquqiy tekshiruv va xulosa — `gemini-4-hydrogen`, nutq — avval Aisha (kalit
bo'lsa), keyin `gemini-3.5-flash-lite` (verbatim transkript; `gemini-3.5-transcribe` bu kalit uchun 404).

## Buyruqlar

```bash
python -m yadro run-once [--limit 20] [--dry-run]       # navbatdagi elementlar
python -m yadro run-once --limit 50 --stratified        # har toifadan >=5 ta (prefilter signallari), qolgani tasodifiy
python -m yadro daemon [--interval 60]                  # to'xtovsiz; navbat bo'sh bo'lsa kutadi
python -m yadro analyze <item_id> [--show]              # bitta element, door statusiga tegmaydi, triage'siz
python -m yadro reprocess --rules-changed | --media-arrived | --since 2026-12-01
python -m yadro reprocess --channel <username> [--include-done] [--yes]  # siyosat o'tkazganlarini qaytarish
python -m yadro channel-report [--posts 500]            # kanallar hisoboti (modelsiz, bepul): tavsiya darajasi
python -m yadro policy apply [--dry-run]                # kanal darajasi bo'yicha navbatni qisqartirish
python -m yadro stats [--include-out-of-scope]          # statuslar, xavf, triage, xarajat
python -m yadro stats --costs [--days 14]               # kunlik/oylik xarajat model bo'yicha, bitta post narxi
python -m yadro costs [--last 20] [-v]                  # har ishga tushirish narxi (costs jadvali)
python -m yadro rules check [--strict]                  # bilim bazasi tekshiruvi
python -m yadro sources fetch                           # lex.uz dan modda matnlari (manifest.yaml)
python -m yadro scope                                   # manbalar yurisdiksiyasi: uz / out_of_scope / unknown
python -m yadro funnel rebuild                          # kanal grafi (tarmoqsiz, door1 entities'dan)
python -m yadro funnel probe [--limit 30] [--force]     # noma'lum nomlar turini aniqlash (t.me, 3 s oraliq)
python -m yadro probe <username> [--force]              # bitta nom: channel / group / user / bot / not_found
python -m yadro suggest-channels [--limit 30] [--probe] # kuzatuvga nomzod kanallar + kontaktlar xaritasi
python -m yadro sandbox [--fresh]                       # door1.db nusxasi bilan xavfsiz sinov (--sandbox)
python -m yadro check [--ping]                          # sozlamalar, kalitlar, modellar (DATA_ROOT da tarmoqsiz)
python -m yadro digest [--since 24h] [--format md|html] [--out PATH|-] [--send/--no-send]  # kundalik digest

python -m yadro registry fetch <nom> | --all [--force]  # rasmiy reyestrlar -> knowledge/registries/<nom>.csv + .meta.yaml
python -m yadro registry list                           # yuklangan reyestrlar: qatorlar, manba, sana, TODO
python -m yadro registry check --service umra [--name N] [--stir S] [--license L] [--phone P] [--domain D]

python -m yadro evidence <analysis_id>                  # dalil paketi: core_data/evidence/<YYYYMMDD>_<kanal>_<post>/ + .zip
python -m yadro evidence --risk high [--risk medium] [--since 7d] [--limit N]  # joriy tahlillardan
python -m yadro evidence verify <paket.zip>             # manifest'dagi barcha sha256'larni tekshirish (0/1)

python -m yadro eval-export [--n 150] [--stratify] [--seed S]  # ko'r-ko'rona yorliqlash: eval/batch_NNN/
python -m yadro eval --batch 001 [--run-missing --max-cost 1]  # report.md: precision/recall, narx, xato misollari

python -m yadro demo-snapshot [--top 200] [--max-size-gb 2] [--out DIR]  # internetsiz demo: solid_add/demo_data/<vaqt>/
```

`--sandbox` va `--provider mock` real navbatga tegmaydi. Mock provayder real door ma'lumotida
`--allow-mock` siz ishlamaydi.

### Kundalik digest

`digest` (`--since`: `24h`, `7d`, `90m`, `2w` yoki ISO sana) oynadagi holatni bazalardan yig'adi:
yangi high/medium holatlar kategoriya bo'yicha (har biridan 5 ta misol: kanal, post havolasi, asosiy
qoida, "ko'rib chiqish kerak" belgisi), eng ko'p buzgan kanallar, kanal o'chirgan postlar
(`items.deleted_at`), voronka taklif qilgan kanallar (oynada birinchi marta bog'langanlari avval;
**taklif, odam tasdiqlaydi**, avtomatik qo'shilmaydi), xarajat (`api_calls` model bo'yicha va `costs`
qatorlari) va navbat holati. `out_of_scope` manbalar hisobga olinmaydi (`stats` dagidek).
Fayl: `core_data/digests/digest_<YYYYMMDD-HHMM>.md|html` (`--out -` — stdout). `.env` da
`DIGEST_BOT_TOKEN` va `DIGEST_CHAT_ID` ikkalasi bo'lsa digest shu Telegram chatga ham yuboriladi
(HTML, 4000 belgilik bo'laklar; token hech qayerda chiqmaydi), `--no-send` — yubormaslik. `DATA_ROOT`
rejimida hech narsa yozilmaydi va yuborilmaydi: digest stdout'ga chiqadi (yoki nusxadan tashqaridagi `--out`).

### Baholash (eval)

`eval-export` keyingi bo'sh `eval/batch_NNN/` ni yaratadi (mavjud partiya hech qachon qayta yozilmaydi):
`labels.csv` (`item_id, channel, post_url, text_excerpt, gold_is_ad, gold_category, gold_violation,
gold_rule_ids, labeler, notes`; `gold_*` bo'sh), `view.html` (har post matni, tugmalari, media'si va yorliq
formasi; internetsiz ochiladi), `media/`, `README.md` (yorliqlash yo'riqnomasi), `selection.json` (faqat
qatlamlar bo'yicha sonlar). Tanlov modelsiz signallar bilan: kanal, triage darajasi, prefilter toifasi;
toza kanallar (news, business_news, sport, retail_control) negativ sifatida ham kiradi; core.db o'qilmaydi.
**Ko'r-ko'rona**: model bashorati (reklama, xavf, toifa, triage, prefilter) fayllarga chiqmaydi. Qoida
misoliga o'xshash postlar tanlanmaydi; `rules check` barcha `eval/batch_*/labels.csv` ni misollar bilan solishtiradi.
`eval --batch 001` yorliqlarni har postning joriy tahlili bilan solishtirib `report.md` yozadi (`eval_runs`
ga ham): is_ad va toifalar bo'yicha buzilish precision/recall, verify'dan o'tgan iqtiboslar ulushi, triage
xatosi, bitta post narxi va kechikishi, har xato turidan 3 ta misol. Yorliq bo'lmasa faqat sonlar chiqadi.
`--run-missing --max-cost USD` tahlili yo'q yorliqli postlarni `trigger=eval` bilan tahlil qiladi (pullik).

### Demo (DATA_ROOT)

`demo-snapshot` `solid_add/demo_data/<YYYYMMDD-HHMMSSZ>/` ga internetsiz demo nusxasini yozadi: `door1.db` va
`core.db` (SQLite backup API, `journal_mode=DELETE`, `integrity_check` ok, faqat o'qish), eng muhim `--top`
tahlil (avval high, keyin medium, keyin har toifadan) media'si, sahifa nusxalari va dalil paketlari
(`--max-size-gb` chegarasigacha), `knowledge/`, `eval/`, `README.md` (ishga tushirish) va `snapshot.json`.
`DATA_ROOT=<papka>` bo'lsa yadro faqat shu papkadan o'qiydi: migratsiya, yozish (log fayli ham) va tarmoq
yo'q, `core.db` `mode=ro` bilan ochiladi. Ishlaydigan buyruqlar: `stats`, `costs`, `rules check`, `check`
(onlayn qismisiz), `suggest-channels` (`--probe` siz), `digest`, `registry list|check`, `evidence verify`;
qolganlari 2-kod bilan rad etiladi. Panelni ishga tushirish nusxadagi `README.md` da.

```bash
python -m yadro demo-snapshot --top 200 --max-size-gb 2
DATA_ROOT=/abs/solid_add/demo_data/<vaqt> python -m yadro stats
```

## Kanal darajalari (tier) va navbat siyosati

Token faqat noqonuniy reklama tarqatadigan kanallarga sarflanishi uchun har kanalga daraja beriladi. Daraja
eshikda belgilanadi (`channels.yaml` `tier:` -> `door1.db` `sources.tier`); yadro uni faqat o'qiydi.

| daraja | nima tahlil qilinadi |
|---|---|
| `high` | hamma post (avvalgidek) |
| `control` | deterministik ~10% namuna (`sha256(item_id) % 100 < policy.control_sample_pct`, standart 10) + kuchli triage signalli postlar (`triage(...).score >= 100`) |
| `off` | faqat reklama belgili postlar: "Reklama", "(реклама)", "#reklama", homiylik ("Homiy", "#homiy", "homiylik asosida"; `prefilter.policy_ad_marker`, tahlilning o'ziga ta'sir qilmaydi) |

- `tier` bo'sh (NULL) yoki noma'lum qiymat — `off`. `door1.db` da `sources.tier` ustuni umuman bo'lmasa (eski
  eshik bazasi) — barcha kanallar `high`, xatti-harakat o'zgarmaydi.
- Chiqarib tashlangan postlar o'chirilmaydi: `items.analysis_status = skipped_by_policy` (pending'dan
  compare-and-set). Navbat (`run-once`, `daemon`) yangi kelgan postlarga ham shu siyosatni o'zi qo'llaydi
  (`policy.enforce_on_claim: true`); `--dry-run` / stratified tanlov hech narsa yozmaydi, faqat o'tkazib yuboradi.
- `policy apply --dry-run` — navbat hajmi oldin/keyin, daraja bo'yicha sonlar, taxminiy narx oldin/keyin;
  `--dry-run` siz — o'zgartiradi. Daraja o'rnatilgach ishga tushiriladi.
- Qaytarish: `reprocess --channel <username>` kanalning `skipped_by_policy` postlarini pending'ga qaytaradi
  (`--include-done` — done/error'larini ham) va `queue_state.policy_override` yozadi: siyosat ularni boshqa
  o'tkazmaydi, ular tahlil qilinadi. Narx `budget.reprocess_confirm_usd` dan oshsa `--yes` kerak.
- `channel-report` (modelsiz, bepul, faqat o'qiydi): har kanal uchun username, nomi, obunachi, daraja, postlar,
  oxirgi 14 kundagi postlar, reklama belgili postlar ulushi, toifa bo'yicha prefilter signalli postlar ulushi
  (`sampling.categories_hit`), pending soni, pending'larni tahlil qilish taxminiy narxi (triage darajasi bo'yicha
  o'lchangan o'rtacha narx `analyses`/`api_calls` dan; o'lchov yo'q bo'lsa umumiy o'rtacha — usul hisobotda) va
  tavsiya etilgan daraja sababi bilan. `off` nomzodda kuchli qimor / FRAUD_INVEST / BAD signali bo'lsa —
  "o'chirmang — foydalanuvchi qarori kerak". 5-bo'lim — takliflar (avtomatik o'zgarmaydi): `high` kanalning
  oxirgi 50 ta joriy tahlilida medium/high yo'q -> control/off; `control` kanalda high tahlil -> high.
  Fayl: `core_data/reports/channel_report_<YYYYMMDD-HHMM>.md` (UTC), oxirida siyosatning dry-run xulosasi.
- `stats` `skipped_by_policy` sonini alohida ko'rsatadi.

## Tahlil yo'li

Yig'ilgan postlar uchun `settings.yaml` dagi `analysis.mode: minimal` mahalliy matn va metadata saralashini
yoqadi. `analysis.minimal_min_severity` (`high` yoki `medium`) Gemini'ga yuboriladigan qoida signallarini
belgilaydi. Model faqat huquqiy tekshiruvda ishlatiladi, xulosa tekshirilgan iqtiboslardan lokal tuziladi.
Rasm va audio ekstraksiyasi `analysis.mode: full` yoki qo'lda `analyze` buyrug'i orqali bajariladi.
`budget.max_cost_usd_per_day` — lokal, taxminiy kunlik xarajat chegarasi. Kvota yoki xarajat chegarasi
tugasa, Gemini tekshiruvlari navbatda keyingi urinishni kutadi, mahalliy saralash davom etadi.

0. **Triage** (`yadro/triage.py`, modelsiz): `skip` / `cheap` / `full`.
   - Darhol `full`: `promo_code`, `ref_link`, `affiliate_id`, o'rnatish fayli (`.apk` ...), `$`/dollar +
     daromad so'zi, "kafolat", "100%", "nasiya", "chegirma ... gacha", "davola...", "umra", qoidalarning
     `strong_signals`, reklama belgisi ("Reklama"), pretsedentga moslik.
   - Aks holda 0-100 ball (tijorat so'zlari, narx, telefon/@username/havola/tugma, kanal toifasi, media;
     sof repost va uzun yangilik matni minus). `>=60` → full; `25-59` yoki media bor → cheap; qolgani skip.
     Rasm/video + qisqa matn (<120 belgi) → full (banner). Media bor post hech qachon skip bo'lmaydi.
   - `cheap`: faqat post matni klassifikatsiya qilinadi (OCR/STT yo'q); reklama (>=0.5), reklama belgisi yoki
     kuchli qoida signali chiqsa → full ga ko'tariladi.
   - `skip`: model chaqirilmaydi, tahlil yozuvi `risk=none`, xulosa "triage: o'tkazildi (...)".
     Skip'larning 5% i (`sha256(item_id) % 100 < triage.control_pct`) nazorat sifatida full'dan o'tadi;
     `stats` nazoratda reklama/xavf topilgan ulushni ("triage error") ko'rsatadi.
   - `analyze` (manual) va eval doim full; triage qarori baribir yoziladi.
1. Ekstraksiya: post matni, tugmalar/link preview/forward, rasmlar OCR, video kadrlari OCR va nutq.
2. Deterministik xususiyatlar (`prefilter.py`): valyuta, til ulushlari, reklama belgisi, qoida signallari,
   `ref_link`, `promo_code`, `income_promise`, `risky_domain`, `installer_file`.
3. Klassifikatsiya (reklamami, toifalar), qoida tanlash, reyestr faktlari, huquqiy tekshiruv.
4. Iqtibos tekshiruvi (aniq yoki fuzzy >= 90): tasdiqlanmagan iqtibos hisobga olinmaydi.
5. Xavf darajasi (`scoring.py`): og'irlik x ishonch. Istisno: tasdiqlangan FRAUD_INVEST buzilishi +
   referal havola + daromad va'dasi → `high` (sabab `stages.scoring` da).
6. Xulosa; moddasi hali `verified: true` bo'lmagan buzilishlarda "tasdiqlanmagan" eslatmasi.

## Bilim bazasi (`knowledge/`)

- `sources/` — lex.uz dan aynan yuklangan moddalar (`manifest.yaml`; hozir 19 ta, 35-modda — BAD).
  Odam lex.uz bilan solishtirgach `verified: true` qiladi (panel orqali ham).
- `rules/**/*.yaml` — toifalar va qoidalar. Bir toifa bir nechta faylda bo'lishi mumkin (bir xil `category`
  bloki bilan): `rules/fraud_invest/*.yaml`. Toifalar: GAMBLING, FINANCE, LANGUAGE_CURRENCY,
  PROHIBITED_GOODS (alkogol, tamaki, BAD), LICENSE_REGISTRY, FRAUD_INVEST. Signallar kanonik matn ustida
  (lotin, kichik harf, apostrofsiz); har qoidada `signal_tests`, `rules check` ularni ishlatadi.
- `registries/` — litsenziya reyestrlari (`registry fetch`: `<nom>.csv` + `<nom>.meta.yaml` — manba URL,
  sana, sha256, `verified: false`; eski formatdagi `licenses.csv`, `developers.csv`) va `risky_domains.csv`
  (kripto faucet/HYIP domenlari, har biri kuzatilgan post havolasi bilan, `verified: false`).
- `precedents/raqobat_fines.yaml` — Raqobat qo'mitasi jarimaga tortgan kompaniya va sahifalar (manba
  maqolasi bilan). Kanal, forward manbasi, @username, domen (kompaniya uchun matn ham) mos kelsa: triage
  `full` va `analyses.precedent_hits` ("ilgari jarimaga tortilgan"). Hukm emas, faqat ustuvorlik.
  `active: false` yozuvlar (manbasi o'qilmagan) ishlatilmaydi. `rules check` har yozuvni tekshiradi: `name`
  (matn), `kind` (company | page), `source_url` (https), `verified` (true/false), ixtiyoriy `active`
  (true/false), `decision_date` (qo'shtirnoq ichidagi sana yoki null).
- `watchlist_groups.yaml` — guruhlar va shaxsiy akkauntlar (door1 yig'maydi), keyingi bosqich uchun.

## Yurisdiksiya

`python -m yadro scope` har manbaning oxirgi 200 postidan: o'zbek so'zlari ulushi, so'm narxlar, `+998`,
O'zbekiston shaharlari, `.uz` domenlar — va xorijiy belgilar (+91/+92/+880..., rupiya, "India time",
devanagari/bengal yozuvi, faqat inglizcha matn). Natija `source_scope` da va har tahlilning `scope`
ustunida. `out_of_scope` manbalar tahlil qilinadi, lekin `stats` va hisobotlarga kirmaydi.

## Voronka

- `funnel rebuild`: kuzatilayotgan kanallardan boshqa nomlarga qirralar — `forward`, `mention` (@name),
  `tg_link` (t.me havola), `button`; kuzatilayotgan kanallar orasida umumiy `affiliate_id` / `promo_code` /
  telefon — `shared_*`. Har safar noldan, bitta tranzaksiyada; probe natijalari saqlanadi.
- `funnel probe` / `probe`: `t.me/s/<u>` (post lentasi bo'lsa — kanal), aks holda `t.me/<u>`:
  "N subscribers" → kanal (preview o'chiq), "N members" → guruh, "Send Message" → user, "Start Bot" → bot,
  sarlavha yo'q → not_found. Bir ishga tushirishda <= 30 ta, so'rovlar orasida 3 s, natija 7 kun keshlanadi.
- `/s/` preview postlari matni ham saqlanadi (bazaga emas): ular bo'yicha `scope` va `signal_posts` (qoida regex
  signali bor postlar soni; "davlat tili yo'q" kabi belgilar hisobga olinmaydi) hisoblanadi.
- `suggest-channels`: asosiy ro'yxatga faqat probe'da `channel`, `scope = uz` va kamida bitta signalli posti
  bor kanal kiradi; qolganlari sababi bilan "Shartlarga mos emas" ro'yxatida (eski probe'larda
  `signal_posts` yo'q: `funnel probe --force`).
- `suggest-channels` tartibi: kuzatilmayotgan kanallar `ball = Σ(edge.count × manba xavfi)` bo'yicha; manba xavfi —
  oxirgi 30 kundagi joriy tahlillarida high+medium ulushi (tahlil yo'q bo'lsa triage kuchli signallari
  ulushi, "≈" bilan). Tayyor `add-channel` buyruqlari chiqadi, **avtomatik qo'shilmaydi**. Guruh, user va
  botlar alohida "kontaktlar xaritasi"da.

## core.db

Alembic migratsiyalari (`yadro/db/migrations`), har buyruq boshida avtomatik `upgrade head`.
`0002`: `analyses` ga nullable `triage_tier`, `triage_score`, `triage_reasons`, `triage_control`, `scope`,
`precedent_hits`; yangi jadvallar `source_scope`, `funnel_edges`, `funnel_nodes`, `costs`.
`0004`: `queue_state.policy_override` (reprocess --channel), `funnel_nodes.signal_posts` (ikkalasi nullable).
`current_analyses` view — har element uchun oxirgi tugallangan tahlil (eval va dry'siz).

## Testlar

```bash
cd main_yadro && python -m pytest      # tarmoqsiz, mock provayder; real Gemini chaqirilmaydi
```
