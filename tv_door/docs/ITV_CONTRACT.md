# iTV.uz API kontrakti (door2)

Holat: 2026-12-03. Manbalar: (1) auth'siz GET so'rovlar natijasi; (2) itv.uz web-ilovasining ochiq JS
bundle'i (`/_next/static/chunks/pages/_app-*.js`, `2475-*.js`, ilova versiyasi `1.52.1`). Maxfiy qiymatlar
`<TOKEN>`, `<IP>`, `<ACCOUNT_ID>` bilan almashtirilgan. Shaxsiy ma'lumot (ism, email, telefon) saqlanmaydi.

Belgilar: **[jonli]** — so'rov yuborib javob ko'rildi; **[bundle]** — web-ilova kodidan o'qildi, hali so'rov
bilan tasdiqlanmagan; **[ochiq]** — hali noma'lum.

## 1. Umumiy

- Base URL: `https://gw.itv.uz/api/v1/` **[jonli]**
- Javob qobig'i: `{code, message, language, network, data, meta}`; muvaffaqiyat `code == 200`.
  Xato HTTP 200 bilan ham kelishi mumkin: `{"code":0,"message":"Unauthorized action","subscription_status":"buy"}`
  **[jonli]** — shuning uchun HTTP status emas, `code` tekshiriladi.

## 2. So'rov header'lari (web-klient) [bundle]

Web-ilova har bir so'rovga (axios request interceptor) quyidagilarni qo'shadi:

| Header | Qiymat |
|---|---|
| `x-itv-dev-type` | `web` |
| `x-itv-dev-os`, `x-itv-dev-os-version`, `x-itv-dev-brand`, `x-itv-dev-model` | User-Agent'dan (ua-parser) |
| `x-itv-app-version` | `1.52.1` |
| `x-itv-dev-uid` | sahifa yuklanganda yaratiladigan 21 belgili tasodifiy ID (nanoid) |
| `x-itv-request-time` | `Date.now()` (millisekund, satr) |
| `x-itv-secure-token` | `md5(<APP_CONST> + <to'liq URL query bilan> + <x-itv-request-time>)` |
| `Authorization` | `Bearer <TOKEN>` (faqat login bo'lganda) |
| `x-itv-id` | `<ACCOUNT_ID>` (localStorage `itv:account-id`; login bo'lganda) |

- `<APP_CONST>` — bundle'dagi ochiq konstanta; `tv/itv.py` da. Hash'ga kiradigan URL — `baseURL + path +
  serializatsiya qilingan query` (interceptor URL'ni hash'dan oldin yig'adi).
- Auth'siz so'rovlarda (EPG, kanal ro'yxati) bu header'lar majburiy emas **[jonli]**.
- `channels/show` faqat `Authorization` bilan (header'larsiz) → `Unauthorized action` **[jonli]**; tarif faol
  bo'lgani `user/get-me` da ko'rindi **[jonli]**. To'liq header to'plami bilan javob **[ochiq]** — door2
  birinchi ishga tushganda tekshiriladi (`python -m tv check`).

## 3. Token yangilash [bundle]

- `PUT /user/device/refresh-token`, body `{"refreshToken": "<REFRESH_TOKEN>"}` →
  `data: {accessToken, refreshToken, expireAt}` (`expireAt` — Unix soniya).
- Web-ilova `now > expireAt - 30 s` bo'lsa so'rovdan oldin yangilaydi; javob 401 bo'lsa bir marta yangilab
  qayta yuboradi. Refresh so'rovining o'zi token yangilashdan o'tkazilmaydi.
- `.env` kalitlari: `ITV_ACCESS_TOKEN`, `ITV_REFRESH_TOKEN`, `itv:expire-at`, `itv:account-id`.

## 4. Kanallar [jonli]

- `GET iptv/get-categories` → `data[]{categoryId, categoryName}` (8 = O'zbek kanallari).
- `GET iptv/channels/get-list?categoryId=<id>&itemsPerPage=0&moduleId=1` → `data[]{channelId, channelTitle,
  moduleId, files{posterUrl, streamUrl:null, timeshiftUrl:null, adUrl:null}, params{ageLimit, isFree,
  qualityLabel}, paymentParams}`. `itemsPerPage=0` = hammasi.
- `GET iptv/channels/info?channelId=<id>` → `data{channelId, channelTitle, channelDescription, params, files,
  shareUrl}`.
- Tasdiqlangan ID'lar: 74 ZO'R TV HD, 256 ZO'R TV FHD, 73 Sevimli TV HD, 22 Sevimli TV SD, 15 MY5 HD,
  139 MY5 SD, 16 Milliy TV HD, 138 Milliy SD, 4 Toshkent, 10 Futbol TV, 5 Sport UZ HD, 12 O'zbekiston 24 HD,
  1 O'zbekiston, 3 Yoshlar, 7 Mahalla, 8 Bolajon, 25 Uzreport HD.

## 5. EPG [jonli]

- `GET iptv/channels/epg/get-days?channelId=<id>&timeDifference=18000`
- `GET iptv/channels/epg/get-items?channelId=<id>&timeDifference=18000&timestamp=<UTC yarim tun, Unix s>` →
  `data[]{guideId, programTitle, programDuration (s), isArchive, startTime "HH:MM", timestamp{startAt, endAt}
  (Unix s), category, ageLimit, description, imageUrl, isAvailable}`.
- `GET iptv/channels/epg/get-info?channelId=<id>&startAt=<Unix s>`
- `timeDifference` — soniyada mahalliy siljish (`18000` = +05:00).

## 6. Jonli efir va arxiv (timeshift) [bundle]

- `GET iptv/channels/show?channelId=<id>&videoFormat=dash` → `data.files.streamUrl`, `data.files.timeshiftUrl`,
  `data.files.adUrl` (bo'lsa player `hasAds`), `data.params.isTimeshiftAvailable`.
- Jonli manifest: `streamUrl + "&updatedTime=" + now_ms`.
- Arxiv manifest: `timeshiftUrl.replace("{START_AT}", <Unix s>).replace("{SECONDS}", <siljish s>)
  + "&updatedTime=" + now_ms` — alohida arxiv API yo'q; EPG `timestamp.startAt` ishlatiladi.
- Topshiriqda berilgan jonli URL shakli: `https://stream2.itv.uz/t/<TOKEN>/e/<unix_expiry>/<stream_id>/index.mpd
  ?ip=<IP>` (token ~3 soat, IP'ga bog'langan) **[ochiq]**.

### 6.1 Arxiv jonli tekshiruvda (2026-12-02/03) [jonli]

- `channels/show?channelId=74` (imzoli so'rov) → `streamUrl` DASH `iptv.itv.uz/hls/live/t/<TOKEN>/e/<exp>/1016/
  index.mpd?ip=<IP>`; `timeshiftUrl` `api.itv.uz/hls/timeshift/1016/{START_AT}/{SECONDS}/index.m3u8?ignore_gaps=true
  &traffic=false&token=<TOKEN>&expire=<exp>&ip=<IP>`. ZO'R TV HD `stream_id` = 1016. Token muddati ~3 soat.
- Arxiv URL `stream9.itv.uz/t/<TOKEN>/e/<exp>/1016/timeshift_rel-<N>.m3u8` ga yo'naltiradi (HLS master):
  variantlar 1024x576 (~2.0 Mbit/s) va 1280x720 (~3.0 Mbit/s); `tracks-v1a1` — video + o'zbekcha audio birga.
- Variant playlist: 12 ta 4 s segment (`dvr-YYYY/MM/DD/HH/MM/SS-04000.ts`), `EXT-X-PROGRAM-DATE-TIME` aniq
  efir vaqtini beradi; START_AT 4 s panjaraga tushadi. Oyna **real vaqtda** suriladi: VOD rejimi yo'q,
  `SECONDS` faqat START_AT ga qo'shiladigan siljish. 1 soat arxiv ~1 soatda yoziladi.
- **Diqqat:** `EXT-X-MEDIA-SEQUENCE` har qayta yuklashda ~24 ga sakraydi (oyna 1 segmentga surilganda ham).
  ffmpeg'ning HLS o'quvchisi shu sababli bir xil 44–48 s ni qayta-qayta yozadi (61 daqiqalik "yozuv" — 44 s
  takrorlanuvchi halqa; 2026-12-03 da topildi, o'sha ma'lumot `main_yadro/door2_data_invalid_hlsloop_20261203/`
  ga chetga olindi). door2 segmentlarni o'zi o'qiydi (`tv/hls.py`): segment efir vaqti bo'yicha aniqlanadi,
  har biri bir marta yoziladi, bo'shliqlar loglanadi; `process` esa doimiy siljishda takrorlanuvchi yozuvni
  rad etadi (`fingerprint.loop_share`).
- Himoya belgilari (ContentProtection, widevine, playready, fairplay, cenc, license, `EXT-X-KEY`) topilmadi.

## 7. DRM

- URL'larda `license`/`widevine`/`playready` ko'rinmadi; master, variant playlist va har qayta yuklashda tekshiriladi.
- Qoida: door2 har manifestni yuklashdan oldin matn sifatida o'qiydi; `<ContentProtection>` yoki license
  URL bo'lsa — yozib olish to'xtaydi, `captures.status = drm_blocked`, segment so'ralmaydi.
