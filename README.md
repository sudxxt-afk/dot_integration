# Dot Carousel

Русскоязычные карусели про ИИ и автоматизацию. Dot готовит материалы, сервер хранит версии, владелец подтверждает конкретный комплект в личном чате Telegram.

## Состав

- [Редактор](skills/ai-carousel-editor/SKILL.md) — тема, сюжет, проверка фактов и повторное согласование.
- [Гравюры](skills/engraving-art/SKILL.md) — визуальный язык и три примера.
- [Вёрстка](skills/carousel-layout/SKILL.md) — шаблон 1080 × 1350, шрифты с лицензиями и проверка Chromium.
- [Сервер](server/README.md) — FastAPI, SQLite, Telegram Bot API, Docker Compose.
- [План и критерии приёмки](docs/PLAN.md).

## Передача в Dot

Загрузите архив Dot-Carousel-v1.zip из [релизов](../../releases) и откройте [инструкцию](skills/START.md). Для сборки своей версии выполните из корня проекта:

    (cd skills && zip -qr ../Dot-Carousel.zip .)

Указание на архив в Library нужно включить в задание Dot. Наличие файла само по себе не подключает его к расписанию.

## Проверка без токена и внешних сообщений

После установки зависимостей Python 3.12 тест работает с временной БД и имитацией Telegram.

    python -m venv .venv
    .venv/bin/python -m pip install -r server/requirements.txt
    .venv/bin/python server/test_queue.py skills/engraving-art/assets/assistant.png skills/engraving-art/assets/diagram.png

## Границы прототипа

Реализованы загрузка версий, проверка PNG, отправка альбома, обратная связь владельца, блокировка устаревших кнопок и выдача одобренной версии одному исполнителю. Выдача выключена по умолчанию. Клиент для публикации в Instagram и расписание в этот код не входят. Не размещайте ключи, данные входа, персональные чаты и сессии браузера в репозитории или вложениях задач.
