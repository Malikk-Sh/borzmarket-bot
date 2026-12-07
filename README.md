# ART_CODE_WB

Telegram-бот помогает администратору собрать карточку или подборку из 2–6 товаров Wildberries и Ozon, проверить предпросмотр и отправить пост в выбранный канал. Публичный канал проекта — [ART_CODE_WB](https://t.me/art_code008). BorzMarket — прежнее тестовое название и имя службы на VPS.

| Где искать | Что там находится |
| --- | --- |
| [shopbot/](shopbot/) | Исходники Python, ресурсы коллажа, шрифты с лицензиями и зависимости |
| [CLAUDE.md](CLAUDE.md) | Карта кода, договорённости по продукту и сценарии проверки |
| [История решений](docs/decisions.md) | Эволюция импорта, цен, публикации, стиля и интерфейса |
| [Запуск и диагностика](docs/operations.md) | Локальная проверка, тестовый канал, VPS и Termux |
| [Соединение с Telegram на VPS](docs/telegram-network.md) | Webshare Backbone, Midas через Xray, диагностика и восстановление |
| [Происхождение исходников](docs/source.md) | Версия, состав снимка и связь с предыдущими ветками |

Версия исходников — **10.0.30**. При зависании бота журнал службы показывает этап операции, состояние получения обновлений Telegram и место блокировки цикла asyncio. [Разбор зависаний](docs/operations.md#если-бот-перестал-отвечать)

На VPS выбран Webshare Backbone для Telegram Bot API и Midas через локальный Xray как резерв. Инструменты настройки находятся в `ops/` и `shopbot/tools/`. [Инструкция по прокси](docs/telegram-network.md)

Локальная проверка из корня репозитория:

```bash
cd shopbot
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
PYTHON_DOTENV_DISABLED=1 .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python bot.py --help
```

Для запуска отдельного тестового экземпляра скопируйте `.env.example` в `.env`, заполните токен тестового бота и свой Telegram ID. Откройте настройки и выберите тестовый канал. Для действующего экземпляра используйте его существующие конфигурацию и базу. [Инструкция](docs/operations.md)
