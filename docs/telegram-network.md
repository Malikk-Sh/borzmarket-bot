# Соединение с Telegram на VPS

На Debian VPS для `borzmarket.service` выбран Webshare **Backbone** как основной маршрут и Midas через локальный Xray как первый резерв. Оба маршрута проверялись с VPS отдельными вызовами Telegram Bot API. Действующий порядок задаётся в `shopbot/.env`.

| Роль | Переменная | Значение |
| --- | --- | --- |
| Основной | `TELEGRAM_PROXY` | `socks5://LOGIN:PASSWORD@BACKBONE_HOST:PORT` |
| Первый резерв | `TELEGRAM_PROXY_FALLBACKS` | `socks5://127.0.0.1:10809` |
| Дополнительные резервы | `TELEGRAM_PROXY_FALLBACKS` | После Midas через запятую, у каждого адреса своя авторизация |

`127.0.0.1:10809` принадлежит Xray на VPS. Xray соединяется с Midas по VLESS. Служба Xray запускается через systemd, поэтому схема работает после отключения Termux. Эти маршруты обслуживают Bot API Telegram. Прокси маркетплейсов настраиваются отдельно в `OZON_PROXY` и `WB_PROXY`.

## Проверить существующую настройку

На VPS:

```bash
cd /root/borzmarket-proxy/shopbot
systemctl is-active borzmarket borzmarket-xray
.venv/bin/python -B bot.py --check-telegram-proxies
```

Команда проверяет `getMe` через каждый прокси по очереди. При указанном порядке №1 — Webshare, №2 — Midas. Для проверки только маршрута, который выберет новая сессия, используйте `.venv/bin/python -B bot.py --check-telegram`. После применения изменений отправьте боту `/start` для проверки получения обновлений.

События переключения работающего процесса:

```bash
journalctl -u borzmarket -n 25 --no-pager --grep='Telegram Bot API: (переключение|подключён прокси)'
```

Проверки `getMe` выполняются в отдельном процессе. Они подтверждают доступ к API и не показывают, какой прокси активен внутри уже запущенного бота.

## Настроить Webshare основным

1. В Webshare откройте **Proxy List → Backbone Connection → Username/Password**. Скопируйте одну строку выгрузки вида `host:port:username:password`. У Backbone могут отличаться адрес, порт и логин. Используйте реквизиты из строки выбранного прокси. [Документация Webshare](https://help.webshare.io/en/articles/9658025-how-to-connect-through-a-backbone-connection)
2. Если на VPS ещё нет утилиты, из копии репозитория в Termux передайте её в действующий каталог. Замените `VPS_HOST` адресом своего сервера.

   ```bash
   ssh root@VPS_HOST 'mkdir -p /root/borzmarket-proxy/shopbot/tools' &&
   scp shopbot/tools/configure_webshare_backbone.py root@VPS_HOST:/root/borzmarket-proxy/shopbot/tools/
   ```

3. Выполните на VPS и вставьте строку в скрытый запрос. Команда применит настройки и перезапустит службу после успешной проверки Webshare и Midas.

   ```bash
   cd /root/borzmarket-proxy/shopbot &&
   .venv/bin/python -B -m tools.configure_webshare_backbone &&
   systemctl restart borzmarket &&
   systemctl is-active borzmarket
   ```

Утилита кодирует логин и пароль для SOCKS5 URL, оставляет корректно записанные дополнительные резервы и сохраняет исходный `.env` в закрытом файле `.env.before-webshare.*`. Она проверяет два основных маршрута. Дополнительные адреса можно проверить через `--check-telegram-proxies`.

При ручном редактировании используйте SOCKS5 URL из таблицы выше. Строка выгрузки `host:port:username:password` подаётся в утилиту. В `.env` требуется готовый URL. Ошибка «Проверьте прокси №…» возникает при разборе URL ещё до подключения.

## Установить или обновить резерв Midas

Загрузите [установщик Xray](../ops/setup_borzmarket_xray.py) в `/root/` через SCP. Экспортируйте один сервер из подписки Midas как VLESS JSON в формате Xray. Сохраните файл только на VPS. Подписку, JSON и рабочий `.env` храните вне репозитория.

```bash
umask 077
nano /root/midas-server.json
```

После сохранения профиля:

```bash
python3 /root/setup_borzmarket_xray.py /root/midas-server.json
```

Установщик использует Xray-core v26.11.9, сверяет SHA-256 архива при скачивании и проверяет JSON перед запуском. Он создаёт службу `borzmarket-xray.service` и проверяет Telegram через новый локальный SOCKS5. При успешной установке Midas становится основным. Для возврата к порядку **Webshare → Midas** повторите настройку Backbone выше. При неудачной проверке установщик восстанавливает прежние настройки службы, а при сбое после записи `.env` возвращает и его. [Релизы Xray-core](https://github.com/XTLS/Xray-core/releases/tag/v26.11.9)

| Компонент | Путь на VPS |
| --- | --- |
| Бинарник Xray | `/usr/local/bin/borzmarket-xray` |
| Закрытая рабочая конфигурация | `/etc/borzmarket-xray/config.json` |
| Служба Xray | `/etc/systemd/system/borzmarket-xray.service` |
| Зависимость запуска бота | `/etc/systemd/system/borzmarket.service.d/90-borzmarket-xray.conf` |
| Резервная копия окружения перед настройкой Xray | `/root/borzmarket-proxy/shopbot/.env.before-xray.*` |

Xray запускается с `DynamicUser` и получает закрытый профиль через `LoadCredential`. Зависимости `Wants` и `After` дают systemd возможность подготовить локальный SOCKS5 до старта бота. В первой версии установщика после `umask 077` каталог под `/usr/local/libexec/` создавался с правами `0700` и служба не могла войти в него. Исправленная версия запускает бинарник из `/usr/local/bin/` и умеет использовать уже скачанную копию. [Справка systemd.exec](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)

```bash
ss -ltn 'sport = :10809'
journalctl -u borzmarket-xray.service -n 30 --no-pager
```

При восстановлении прокси выберите нужную закрытую копию `.env.before-*`, скопируйте её на место `.env` и перезапустите `borzmarket`. Проверяйте срок и доступность выбранного VLESS-профиля при смене сервера подписки.

## Как работает резерв

`ProxySession` стартует с первого адреса. При транспортной ошибке маршрут получает паузу в 30 секунд. Сессия пробует доступный резерв для повторяемых запросов вроде `getUpdates` и `getMe`. Если запрос мог отправить пост, бот повторяет его через резерв только при ошибке, распознанной до отправки. Неоднозначный исход публикации обрабатывается отдельно. Сессия начинает следующие запросы с активного маршрута. Перезапуск возвращает начальный порядок.

В проверках 3 декабря 2026 года Webshare Direct с VPS не прошёл TCP-подключение к проверенному адресу и порту. Backbone прошёл TCP, пробный HTTPS-запрос и `getMe`. Сводка Webshare содержала `client_read_timeout` и `client_read_eof` без привязки к конкретным попыткам, поэтому точная причина таймаута Direct осталась неизвестной. Результат с VPS является основанием для выбора Backbone. [Режимы подключения](https://help.webshare.io/en/articles/8375305-understanding-proxy-connection-types-direct-rotating-and-backbone) · [Коды ошибок](https://help.webshare.io/en/articles/8570214-what-are-the-configuration-errors)
