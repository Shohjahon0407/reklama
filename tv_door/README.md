# door2 — TV reklama (itv.uz)

Telekanallar efiridagi reklamani yig'adi: faqat reklama bo'ladigan vaqt oynalari arxivdan yoziladi, reklama
bloklari va roliklar **lokal** (LLM'siz) topiladi, har bir noyob rolik yadroga bitta element (`items`, `gate=tv`)
bo'lib tushadi. Reklama bo'lmagan xom yozuv qayta ishlangach o'chiriladi.

```
EPG ──► ad_windows ──► capture (arxiv HLS, eng past sifat) ──► process ──► blocks / creatives / airings ──► items
                         │                                       │
                         └ DRM belgisi bo'lsa to'xtaydi          └ xom yozuv o'chiriladi; hour-load (27-modda)
```

## O'rnatish

```bash
uv pip install --python .venv/bin/python -e tv_door      # repo ildizidan
```

Kalitlar faqat `main_yadro/.env` da: `ITV_ACCESS_TOKEN`, `ITV_REFRESH_TOKEN` va web-klient qiymatlari
(`docs/ITV_CONTRACT.md`). Yangilangan token `door2_data/.itv_session` (0600) ga yoziladi, `.env` o'zgarmaydi.
ffmpeg ≥ 6 (`chromaprint` muxer, `blackdetect`, `silencedetect`) kerak.

## Buyruqlar (`cd tv_door && ../.venv/bin/python -m tv ...`)

| Buyruq | Nima qiladi |
|---|---|
| `check [--channel zortv] [--record-test]` | tarif, feed, arxiv manifest, DRM tekshiruvi; `--record-test` ikki 100 s yozuvda arxiv siljishini va halqa yo'qligini isbotlaydi |
| `channels` | itv.uz kanal ro'yxati (ID'lar) |
| `epg-sync` | yoqilgan kanallar EPG'si (`epg.days_back` kun) |
| `windows [--date]` | EPG ko'rsatuv chegaralari ±4 daq + `config/ad_windows.yaml` (qo'lda / `full_hour`) |
| `capture --channel --date [--kind epg\|manual\|full_hour] [--limit] [--live --minutes N]` | oynalarni yozadi (`capture.parallel` tasi bir vaqtda; arxiv real vaqtda suriladi) |
| `process` | kesish nuqtalari (qora kadr ∩ jimlik), audio fingerprint takrorlari → bloklar, roliklar, efirlar, kliplar; xom yozuvni o'chiradi |
| `hour-load` | `full_hour` oynalar uchun soatlik reklama ulushi (`hour_load`), Gemini'siz |
| `run` / `daemon` | epg-sync → windows → capture → process → hour-load |
| `status` | jadval sanoqlari |

Yadroda: `python -m yadro run-once --gate tv --max-cost <USD>` (har noyob rolik bir marta, to'liq tahlil) va
`python -m yadro tv-report [--date YYYY-MM-DD]` → `core_data/reports/tv_*.md` (bloklar vaqt chizig'i, roliklar
"N kanalda M marta", tahlil, soatlik ulush va 27-modda bo'yicha "tekshiruv kerak").

## Konfiguratsiya

- `config/channels.yaml` — 1-bosqich `zortv` (74) yoqilgan; 2-bosqich `sevimli` (73); 3-bosqich `my5` (15),
  `milliy` (16), `futboltv` (10), `sportuz` (5). Kanal qo'shish = `enabled: true`.
- `config/ad_windows.yaml` — qo'lda tanaffuslar va `kind: full_hour` (27-modda o'lchovi uchun to'liq soat).
- `config/settings.yaml` — oyna chegaralari, sifat (`max_height: 480`), disk chegarasi, fingerprint
  chegaralari (o'lchangan BER qiymatlari izohda).

Production'da `ad_windows` o'rniga 24/7 yozuv va takrorlanish usuli ishlaydi: kod bir xil, faqat oynalar manbai
o'zgaradi.

## Ma'lumotlar (`main_yadro/door2_data/`)

- `door2.db` (SQLite WAL, Alembic) — yadro kontrakti jadvallari door1 shaklida (`sources`, `items`, `media`,
  `entities`, `snapshots`) va TV jadvallari: `programmes`, `ad_windows`, `captures`, `blocks`, `creatives`,
  `airings`, `hour_load`. Yadro faqat `items.analysis_status` ga yozadi.
- `blocks/<kanal>/<sana>/` — har reklama blokining past sifatli klipi (dalil).
- `clips/` — har noyob rolik klipi va kadri (yadro shuni tahlil qiladi).
- `capture/` — xom yozuvlar, qayta ishlangach o'chiriladi (`capture.keep_raw: false`).

## Cheklovlar

- Faqat eng past sifat; DRM/himoya belgisi topilsa yozish to'xtaydi (`drm_blocked`), aylanib o'tilmaydi.
- ffmpeg'ning HLS o'quvchisi iTV playlistlarida ishlatilmaydi (sabab: `docs/ITV_CONTRACT.md` 6.1).
- 27-modda natijasi hukm emas: blok ichida kanalning o'z anonslari (qonunda istisno) bo'lishi mumkin.
- Testlar tarmoqsiz: `cd tv_door && ../.venv/bin/python -m pytest`.
