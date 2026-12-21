# Новый Debian-хост и безопасный выпуск prod

## 1. Подготовить новый хост

Сценарий рассчитан на свежий Debian/Ubuntu с systemd и Python 3.10+.
Для сервера с действующей установкой используйте
[инструкцию по переезду](HOST_MIGRATION.md): bootstrap защищает существующие
каталоги, пользователей и системные файлы от перезаписи.

Зайдите обычным пользователем с правом выполнять `sudo`. У минимального
образа могут отсутствовать Git и sudo. Администратор устанавливает их через
консоль root и настраивает свою административную учётную запись.

Откройте каталог этого комплекта инфраструктуры. Сверьте полный SHA
текущих веток приложения в GitHub. Для `test` нужен SHA защищённой ветки с успешным CI на
событии `push`. Для установки файлов `prod` можно взять текущий SHA `main`.
Его допуск к запуску проверяется отдельно. Сверьте адрес доверенного
репозитория с настройками [установщика](../scripts/bootstrap_debian.py)
и [проверки CI](../scripts/test_release.py). Введите свой путь к репозиторию,
например `example-org/reminder_bot`. Переменная в примере служит для
сверки SHA и не перенастраивает контроллеры.

```bash
read -r -p 'Репозиторий приложения в формате owner/repository: ' APP_REPOSITORY
repo="https://github.com/$APP_REPOSITORY.git"
TEST_SHA=$(git ls-remote --exit-code "$repo" refs/heads/test | cut -f1)
PROD_SHA=$(git ls-remote --exit-code "$repo" refs/heads/main | cut -f1)
printf 'test=%s\nprod=%s\n' "$TEST_SHA" "$PROD_SHA"
python3 scripts/bootstrap_debian.py audit
python3 scripts/bootstrap_debian.py setup "$TEST_SHA" "$PROD_SHA"
```

`setup` последовательно устанавливает пакеты через APT, создаёт системных
пользователей и каталоги, устанавливает systemd units и готовит код и
зависимости обоих окружений. Для повышения прав используются обычные
команды sudo с запросом в терминале. Системные пользователи создаются без
интерактивного входа. Установка оставляет bot-сервисы и таймер выключенными.

| Объект | test | prod |
|---|---|---|
| Системный пользователь | `reminderbot` | `reminderbot-prod` |
| Каталог | `/srv/reminder_bot/test` | `/srv/reminderbot-production/prod` |
| SQLite по умолчанию | `.runtime/reminder_bot.sqlite3` внутри экземпляра | `.runtime/reminder_bot.sqlite3` внутри экземпляра |
| Снимки по умолчанию | `.runtime/backups/test/` внутри экземпляра | `/srv/reminderbot-production/backup/snapshots/prod/` |
| Сервис | `reminderbot-test.service` | `reminderbot-prod.service` |
| Автообновление | `reminderbot-test-deploy.timer` | Контроллер выпуска main после первичной установки |

При разделении ролей администратор может отдельно выполнить `packages`
и `install-services`. Подготовка кода выполняется от двух разных
пользователей. Пример повторного запуска после устранения ошибки pip:

```bash
sudo -u reminderbot -H -- python3 /usr/local/lib/reminderbot/bootstrap_debian.py prepare test "$TEST_SHA"
sudo -u reminderbot-prod -H -- python3 /usr/local/lib/reminderbot/bootstrap_debian.py prepare prod "$PROD_SHA"
```

Повтор с тем же SHA сохраняет уже введённые настройки и продолжает
прерванную подготовку. Замена SHA подготовленного экземпляра относится к
обычному обновлению релиза. Если архив ещё не скачан, а ветка успела
измениться, сверяйте SHA заново. Системные файлы, отличающиеся от комплекта,
сравнивает и обновляет администратор.

## 2. Заполнить настройки и восстановить данные

В каждом экземпляре заполните `reminder_bot_credentials.env` через
`sudoedit`, сохранив права 600. Нужны собственные `BOT_TOKEN`,
`ADMIN_TG_ID`, `GROUP_CHAT_ID`, `YANDEX_PUBLIC_URL` и сформированный
`REMINDER_BOT_BACKUP_DIR`. Оставьте базу в каталоге её экземпляра.
В новом шаблоне prod строка `# REMINDER_BOT_PROD_BACKUP_KEEP=2` отключена.
Сначала проверьте восстановление из независимого USB-архива, затем
[настройте и проверьте ротацию](PROD_DEPLOY_DEBIAN.md#локальные-копии-prod).
Повторная подготовка сохраняет существующие настройки.
Токены test и prod должны быть разными. Для test используйте тестовые
чаты и источник расписания. При переносе рабочего экземпляра
перенесите также используемые JSON конфигурации, включая шаблоны и Web App.

```bash
sudoedit /srv/reminder_bot/test/reminder_bot_credentials.env
sudoedit /srv/reminderbot-production/prod/reminder_bot_credentials.env
sudo -u reminderbot -H -- python3 /usr/local/lib/reminderbot/bootstrap_debian.py check test
sudo -u reminderbot-prod -H -- python3 /usr/local/lib/reminderbot/bootstrap_debian.py check prod
```

Для восстановления перенесите полный штатный снимок каждого окружения
в каталог снимков из таблицы выше, назначьте
владельцем пользователя этого экземпляра и сохраните приватные права.
В режиме уже действующего test остановите также таймер и дождитесь
завершения задачи обновления. Команда использует существующее
`manage.sh restore-data` с проверками manifest, окружения и SQLite.

```bash
sudo -u reminderbot -H -- python3 /usr/local/lib/reminderbot/bootstrap_debian.py restore test "$TEST_SNAPSHOT"
sudo -u reminderbot-prod -H -- python3 /usr/local/lib/reminderbot/bootstrap_debian.py restore prod "$PROD_SNAPSHOT"
```

Если текущий SHA `main` ещё не умеет использовать
`REMINDER_BOT_BACKUP_DIR`, bootstrap подготовит его код и зависимости.
Для проверки конфигурации, восстановления и запуска с локальными
снимками понадобится выпуск поддержки этого параметра в `main`.

После проверки test запустите его вручную. После ответа на `/start`
в личном чате включите автозапуск бота и таймер обновления:

```bash
python3 scripts/bootstrap_debian.py start test
sudo systemctl enable reminderbot-test.service
sudo systemctl enable --now reminderbot-test-deploy.timer
```

Команда `start` проверяет создание PID и стабильность процесса.
При неудачном старте скрипт останавливает запущенный им экземпляр.
Проверка ответа Telegram выполняется отдельно.

## Первое переключение и дальнейшие выпуски

После подготовки test проверьте его службу и SHA. Для prod сохраните архив соответствующего коммита, восстановите финальный снимок и перенесите локальные конфигурации по локальной инструкции администратора исходного хоста. Запускать рабочий токен можно после остановки предыдущего экземпляра.

    python3 scripts/bootstrap_debian.py start prod --confirm-prod

Проверьте службу, ответ бота и следующий комплект на USB. Затем включите автозапуск prod и установите [контроллер выпуска main](PROD_DEPLOY_DEBIAN.md). Для контроллера нужны проверенные маркер установленного SHA и архив кода в каталоге release.

## Автоматическая очистка тестовых релизов Debian

Таймер `reminderbot-test-deploy.timer` запускает проверку примерно раз в 15 минут.
После подтверждения версии и снятия обработчика остановки службы
`refresh_test_debian.sh` запускает `prune_test_releases.py --apply` от имени
`reminderbot`. При отсутствии новой версии таймер повторяет очистку.
Обе операции используют общую блокировку выкладки и блокировку шага.
Ошибка очистки остаётся в журнале. Бот продолжает работу.

В `.test-deploy` остаются текущая версия, три последних других каталога версий
и три последних каталога отката по времени изменения. Сохраняются также
зависимости их окружений. Это ограничение количества, размер может меняться.
При наличии `pending` или `installing`, несовпадении активного venv с
`installed`, недоступной службе или неизвестной ссылке удаление отменяется.
Prod, архивы USB и Raspberry Pi эта операция не обслуживает.

Для существующей установки обновите из сборки своего профиля оба файла
в `/usr/local/lib/reminderbot` под блокировкой `/run/lock/reminderbot-test-deploy.lock`.
Сначала установите Python-скрипт, затем оболочку. Владелец root, режим 0755.
Проверить кандидатов без удаления и посмотреть результат последнего запуска можно так

```bash
sudo -u reminderbot /usr/bin/python3 -IB /usr/local/lib/reminderbot/prune_test_releases.py
sudo journalctl -u reminderbot-test-deploy.service -n 25 --no-pager
```
