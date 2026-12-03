# Solid Add

Solid Add ochiq Telegram kanallari va TV efirlaridagi reklamani kuzatadi. Yadro post hamda reklama roliklarini tahlil qiladi. Admin panel tahlil navbati, xavf signallari va dalillarni ko‘rsatadi.

## Modullar

- [Telegram parseri](telegram_channels_door/README.md) ochiq kanallardan post va media yig‘adi.
- [Yadro](main_yadro/README.md) mahalliy qoidalar va kerakli bosqichlarda Gemini yordamida xavf signallarini tekshiradi.
- [TV moduli](tv_door/README.md) efirdagi reklama bloklari va roliklarini ajratadi.
- [Admin panel](admin_panel/README.md) kanallarni boshqarish hamda tahlil va dalillarni ko‘rish uchun ishlatiladi.

## O‘rnatish

Python 3.11 yoki yangirog‘i kerak. Video ishlovi uchun FFmpeg va ffprobe, TV moduli uchun FFmpeg 6 yoki yangirog‘i kerak.

Repozitoriy ildizida bajaring.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ./main_yadro -e ./telegram_channels_door -e ./tv_door -e ./admin_panel
```

Gemini va nutqni matnga aylantirish servislarining kalitlari `main_yadro/.env` faylida saqlanadi. Yangi nusxada faylni [`main_yadro/.env.example`](main_yadro/.env.example) asosida yarating va kerakli qiymatlarni kiriting. TV arxivi sozlamalari [TV hujjatida](tv_door/docs/ITV_CONTRACT.md) berilgan.

## Ishga tushirish

Faollashtirilgan `.venv` bilan repozitoriy ildizidan uchta alohida terminalda ishga tushiring.

```bash
python -m parser daemon
```

```bash
python -m yadro daemon --interval 180
```

```bash
python -m panel --host 127.0.0.1 --port 8099
```

Admin panel [127.0.0.1:8099](http://127.0.0.1:8099) da ochiladi. Telegram tahlil rejimi, model va xarajat sozlamalari [`main_yadro/settings.yaml`](main_yadro/settings.yaml) faylida. TV oqimi uchun alohida buyruqlar [TV moduli qo‘llanmasida](tv_door/README.md) keltirilgan.

Lokal SQLite bazalari, yuklangan media, demo nusxalari, real postlardan olingan eval to‘plamlari va `.env` fayllari Git’dan tashqarida saqlanadi.

## Testlar

```bash
python -m pip install -e './main_yadro[dev]' -e './telegram_channels_door[dev]' -e './tv_door[dev]' -e './admin_panel[dev]'
(
  set -e
  for module in main_yadro telegram_channels_door tv_door admin_panel; do
    (cd "$module" && python -m pytest)
  done
)
```
