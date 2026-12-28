# Friday Scripts 2.0 на Debian/Ubuntu

## Публикации и управление

Обычная пятница выходит в **10:00 ЕКБ** (`Asia/Yekaterinburg`, UTC+5).
Дата для выбора фото всегда берётся из исходной пятницы. Правило сохранено:
`mp.dps=61`, `int(str(mp.pi)[14:][day])`, сумма дня, месяца, года и цифры pi
по модулю 12. При остатке 5 используется `deerday.jpg`, иначе `newfriday.jpg`.
Оба файла лежат рядом с `TelegramMain.py`. При обновлении сохраняйте их содержимое,
иначе ранее показанный предпросмотр может отличаться от публикации.

Откройте личный чат бота с аккаунта `ADMIN_ID` и отправьте `/start` или `/menu`.
Для отмены черновика используйте «Отмена» или `/cancel`. Вводите дату и время
в формате ДД.ММ.ГГГГ ЧЧ:ММ в указанной ботом зоне. Например, полночь Москвы
1 января 2027 года соответствует 01.01.2027 02:00 ЕКБ.

- «Ближайшая пятница» показывает слот, фактическое время, статус и предпросмотр.
  Выберите фото, подпись или новое время. «Особенная пятница» открывает выбор
  из четырёх пятниц или позволяет ввести любую будущую пятницу вручную.
  Сохранение заменяет ровно выбранный слот. До его штатного срока можно
  восстановить обычную пятницу. После срока можно перенести или отменить
  ещё не отправленную замену. Повторной отправки после ошибки нет.
- «Создать отложенный пост» принимает дату и текст, фотографию или фотографию
  с подписью. Поддерживаются обычный текст до 4096 и подпись до 1024 единиц UTF-16.
  Фото из чата сохраняются по Telegram file_id этого бота. Предпросмотр отправляется
  только администратору. Отложенный пост независим от пятницы.
- «Отложенные посты» показывает активные замены и дополнительные посты
  по фактическому времени. Откройте карточку, чтобы изменить или отменить пост.
  При совпадении минуты или дня проверьте список конфликтов. «Выпустить обе»
  разрешает все показанные пары. Бот напоминает о каждой паре за 48 часов
  до первой публикации или сразу при позднем сохранении. При изменении времени
  требуется новое подтверждение. Попытка напоминания хранится в SQLite.
  Сбой доставки виден в журнале.

## Хранилище и работа процесса

Порядок выбора каталога: `STATE_DIRECTORY` от systemd, затем абсолютный
`FRIDAY_STATE_DIR`, затем `/var/lib/fridayscripts` на Linux. Для локального
запуска на Windows укажите отдельный абсолютный путь. По умолчанию используется
`fridayscripts-state` в LOCALAPPDATA или в корне диска скрипта.
Запись в `/opt/fridayscripts` запрещена. Unit создаёт каталог с правами 0700,
`UMask=0077`. Файл `calendar.sqlite3` создаётся с правами 0600. Используется
SQLite с журналом DELETE, транзакциями и `synchronous=FULL`.
Сохраняйте также `publisher.lock`. Он блокирует второй процесс на этом хосте
и помогает обнаружить потерю БД. Для одного токена и канала нужен один активный
экземпляр на всех хостах. Смена зоны или несовместимая версия схемы останавливает
запуск. Изменение зоны требует отдельной миграции с проверкой дат.

Первый запуск создаёт четыре будущих слота, следующие проверки пополняют календарь.
APScheduler запускает единый диспетчер каждые 15 секунд и при старте.
Публикации обрабатываются последовательно. Перед каждой отправкой проверяются
срок и статус. Для сохранённого поста допустима задержка до 300 секунд включительно.
После этого статус `missed` и уведомление. При ошибке SQLite отправка останавливается.

Перед запросом в канал фиксируется `sending`. Успешный ответ сохраняется как
`sent` с message_id. Отказ Telegram даёт `failed`. Таймаут, принудительная отмена
или незавершённый `sending` при перезапуске дают `unknown`. Проверьте канал вручную.
После сбоя записи результата также проверьте канал. Автоматических повторов нет.
Ошибка уведомления не меняет результат отправки. Telegram не гарантирует доставку
ровно один раз при потере ответа.

Один Bot выполняет polling и публикации. При старте `delete_webhook` с
`drop_pending_updates=True` удаляет webhook и накопившиеся команды. Незавершённые
черновики теряются. После перезапуска откройте `/menu` заново. При SIGINT/SIGTERM
бот останавливает polling и новые отправки, ждёт текущую до 90 секунд и закрывает
клиенты HTTPX и SQLite. Таймаут публикации 45 секунд, уведомления 15 секунд.
Unit ждёт остановку до 120 секунд.

## Файлы и настройки

Минимальный комплект:

- `TelegramMain.py`, `friday_calendar.py`, `friday_admin.py`, `deerday.jpg`, `newfriday.jpg`.
- `requirements-telegram.txt`, `constraints-telegram.txt`.
- `.env.example`, `deploy/fridayscripts.service`, эта инструкция.
- каталог `tests/` для локальных mock-проверок.

Настройки защищённого EnvironmentFile:

| Переменная | Требование |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Токен от BotFather, непустой, формат `число:секрет` |
| `TELEGRAM_CHANNEL_ID` | Отрицательный числовой ID канала или `@username` |
| `ADMIN_ID` | Положительный числовой ID личного чата администратора |
| `FRIDAY_TIMEZONE` | Доступная IANA-зона, например `Asia/Yekaterinburg` |

Администратор должен ранее открыть личный чат с ботом и отправить `/start`.
Бот должен иметь право публиковать сообщения в нужном канале.
Числовой channel ID предпочтителен: он не зависит от смены username.
Проверка формата переменных не подтверждает подлинность токена или права бота.

Не переносите Windows `venv`: создайте Linux venv заново. Прямые и транзитивные
Telegram-зависимости сохранены на версиях из исходного `req.txt`; массового обновления
нет. Пакеты для VK/aiogram/schedule не устанавливаются в Telegram venv.
`VKMain.py` и исходный `req.txt` сохранены; для VK используйте отдельный venv с
`pip install -r req.txt`. Не запускайте VK как постоянный сервис: скрипт создаёт
отложенные публикации при каждом запуске.

## Установка без запуска нового планировщика

Команды предназначены для оператора после согласования окна работ. Для обновления существующего сервера сначала выполните остановку и резервное копирование из следующего раздела.

Используйте системный Python 3.11 или новее. Перед установкой убедитесь, что
подготовленные файлы перенесены в `/tmp/fridayscripts-release` без секретов, `.git`
и venv. Например, на локальном Windows можно собрать архив:

```powershell
tar --exclude=__pycache__ --exclude=*.pyc -czf fridayscripts-linux.tar.gz TelegramMain.py friday_calendar.py friday_admin.py deerday.jpg newfriday.jpg requirements-telegram.txt constraints-telegram.txt .env.example deploy tests README-LINUX.md VALIDATION.md
```

Передайте архив привычным способом. На новом сервере:

```bash
mkdir -p /tmp/fridayscripts-release
tar -xzf fridayscripts-linux.tar.gz -C /tmp/fridayscripts-release
sudo apt-get update
sudo apt-get install -y python3 python3-venv ca-certificates tzdata rsync sqlite3
python3 --version
getent passwd fridayscripts || sudo useradd --system --user-group --home-dir /opt/fridayscripts --no-create-home --shell /usr/sbin/nologin fridayscripts
sudo install -d -o root -g fridayscripts -m 0750 /opt/fridayscripts
sudo rsync -r /tmp/fridayscripts-release/ /opt/fridayscripts/
sudo python3 -m venv /opt/fridayscripts/venv
sudo /opt/fridayscripts/venv/bin/python -m pip install -r /opt/fridayscripts/requirements-telegram.txt
sudo /opt/fridayscripts/venv/bin/python -m pip check
sudo chown -R root:fridayscripts /opt/fridayscripts
sudo chmod -R u+rwX,g+rX,o-rwx /opt/fridayscripts
sudo chmod 0750 /opt/fridayscripts
sudo chmod 0640 /opt/fridayscripts/TelegramMain.py /opt/fridayscripts/deerday.jpg /opt/fridayscripts/newfriday.jpg
sudo install -d -o root -g root -m 0700 /etc/fridayscripts
sudo test -e /etc/fridayscripts/telegram.env || sudo install -o root -g root -m 0600 /opt/fridayscripts/.env.example /etc/fridayscripts/telegram.env
sudoedit /etc/fridayscripts/telegram.env  # Только при первой настройке
```

`sudoedit` — место ввода реальных настроек; не помещайте токен в shell-команды,
историю команд, скриншоты или журнал. EnvironmentFile использует строки `NAME=value`,
без `export` и shell-подстановок. Не публикуйте его содержимое. PID 1 читает файл
как root и передаёт настройки процессу, поэтому пользователю сервиса не требуется
прямой доступ к файлу. После редактирования проверьте только метаданные:

```bash
sudo stat -c '%U:%G %a %n' /etc/fridayscripts /etc/fridayscripts/telegram.env
sudo -u fridayscripts test -r /opt/fridayscripts/deerday.jpg
sudo -u fridayscripts test -s /opt/fridayscripts/deerday.jpg
sudo -u fridayscripts test -r /opt/fridayscripts/newfriday.jpg
sudo -u fridayscripts test -s /opt/fridayscripts/newfriday.jpg
cd /opt/fridayscripts
sudo -u fridayscripts /opt/fridayscripts/venv/bin/python -B -m unittest discover -s tests -v
sudo systemd-run --unit=fridayscripts-check --wait --pipe --collect \
  --property=User=fridayscripts --property=Group=fridayscripts \
  --property=WorkingDirectory=/opt/fridayscripts \
  --property=EnvironmentFile=/etc/fridayscripts/telegram.env \
  --property=ProtectSystem=strict --property=ProtectHome=true \
  --property=PrivateTmp=true --property=NoNewPrivileges=true \
  /opt/fridayscripts/venv/bin/python -B /opt/fridayscripts/TelegramMain.py --check --no-dotenv
sudo install -o root -g root -m 0644 /opt/fridayscripts/deploy/fridayscripts.service /etc/systemd/system/fridayscripts.service
sudo systemd-analyze verify /etc/systemd/system/fridayscripts.service
sudo systemctl daemon-reload
```

Проверяйте остановленную БД. `--check` читает схему, версию, зону и проверяет целостность SQLite в режиме только чтения. При отсутствии БД сообщает о первичной инициализации. При наличии журнала нужен штатный запуск для восстановления. Проверка не создаёт каталог или файлы и не проверяет права на запись.

Ожидаемый offline check: код 0, обе фотографии доступны, следующее время — пятница
10:00 со смещением нужной зоны. Он не создаёт Bot, не вызывает Telegram API и не
отправляет сообщения. Отдельный API-режим не добавлен.

Готовый unit: [`deploy/fridayscripts.service`](deploy/fridayscripts.service).
Он использует абсолютный Python из venv, отдельного пользователя, journald,
`network-online.target`, `RestartSec=30` и максимум пять запусков за 300 секунд.
После исчерпания лимита исправьте причину и выполните `systemctl reset-failed`.
`network-online.target` не гарантирует доступность Telegram; проверьте используемый
службой сети wait-online механизм. `ProtectSystem=strict` оставляет файлы читаемыми,
`ProtectHome` совместим с расположением в `/opt`; DNS, TLS и исходящий HTTPS разрешены.

## Переключение и резервная копия

Выберите окно вне публикаций. Сверьте будущие посты и активные замены.
На старом сервере остановите и отключите службу. Проверьте отсутствие других
процессов, cron и экземпляров на прочих хостах. Команды ниже выполняйте
отдельно, проверяя результат перед следующим шагом.

```bash
sudo systemctl disable --now fridayscripts.service
sudo systemctl is-active fridayscripts.service
sudo systemctl show fridayscripts.service -p MainPID
pgrep -f TelegramMain.py
```

Дождитесь `inactive`, MainPID=0 и пустого результата pgrep.
Создайте проверенную резервную копию в закрытом каталоге root.
Для первого перехода со старого cron каталога состояния может ещё не быть.
Сохраняйте конфигурацию отдельно от архива кода. При наличии состояния
копируйте весь остановленный каталог вместе с журналом и lock-файлом.

```bash
sudo install -d -m 0700 /root/fridayscripts-backup
sudo cp -a /opt/fridayscripts /root/fridayscripts-backup/code
sudo cp -a /etc/systemd/system/fridayscripts.service /root/fridayscripts-backup/
sudo cp -a /etc/fridayscripts/telegram.env /root/fridayscripts-backup/
sudo cp -a /var/lib/fridayscripts /root/fridayscripts-backup/state
```

Используйте новый каталог для каждой копии. При переносе на другой сервер
восстановите состояние до первого запуска, сохранив владельца fridayscripts
и права 0700/0600. Проверьте SQLite после остановки, например через
`sqlite3 -readonly /var/lib/fridayscripts/calendar.sqlite3 'PRAGMA integrity_check;'`.
Сверьте последние статусы с каналом. Выполните установку, offline check,
`systemd-analyze verify` и проверьте отсутствие других экземпляров.
Только затем запустите службу:

```bash
sudo systemctl enable --now fridayscripts.service
sudo systemctl is-active fridayscripts.service
sudo systemctl show fridayscripts.service -p MainPID -p NRestarts -p ExecMainStatus
sudo stat -c '%U:%G %a %n' /var/lib/fridayscripts /var/lib/fridayscripts/calendar.sqlite3
sudo journalctl -u fridayscripts.service -n 50 --no-pager
```

Проверьте уведомление о запуске, личный `/start`, ближайшую пятницу и список
отложенных постов. После согласованного restart/reboot повторите проверку
статуса, прав, времени и сохранённых планов. Реальную отправку проверяйте
по штатному расписанию. Проверки DNS, TLS, NTP, прав канала, systemd и
доставки выполняются оператором на целевом сервере.

## Восстановление и откат

Остановите новый сервис и подтвердите отсутствие процесса. Сохраните текущую
БД отдельно. Сверьте все `sending` и `unknown` с каналом, затем проверьте
публикации после момента резервного копирования. Возврат старой БД может
повторить уже вышедшие сообщения. Восстанавливайте согласованный снимок
целиком, в пустой каталог, с исходными правами и владельцем. Проверьте
`--check --no-dotenv` перед запуском. Для отката к прежнему cron сначала
разберите активные замены, дополнительные посты и досрочно опубликованные
пятницы. Старый cron игнорирует SQLite и может выпустить вторую пятницу.
Сохраните новую БД и включайте прежний сервис только после ручной сверки
ближайших слотов и отдельного решения оператора.
