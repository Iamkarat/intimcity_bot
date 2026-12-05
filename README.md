# IntimCity Check Telegram Bot

Лёгкий асинхронный Telegram-бот на Python 3.12 (`aiogram 3.x` + `Playwright`) для выполнения проверок через ваш авторизованный личный кабинет `https://rlc.intimcity.cards/blacklist/probiv`.

## Установка на macOS

1. Перейдите в директорию проекта:

```bash
cd intimcity_bot
```

2. Создайте и активируйте виртуальное окружение Python 3.12:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
```

3. Установите зависимости и браузер Chromium для Playwright:

```bash
pip install -r requirements.txt
playwright install chromium
```

## Настройка `.env`

Если файла `.env` ещё нет, скопируйте шаблон:

```bash
cp .env.example .env
```

Заполните переменные в `.env`:

```env
BOT_TOKEN=ваш_токен_от_BotFather
ALLOWED_USER_IDS=123456789
INTIMCITY_LOGIN=ваш_логин
INTIMCITY_PASSWORD=ваш_пароль
INTIMCITY_URL=https://rlc.intimcity.cards/blacklist/probiv
```

> Не публикуйте `.env` и папку `.browser_state/`. Они добавлены в `.gitignore`.

## Проверка переменных окружения

```bash
python3 -m services.intimcity --check-env
```

Команда покажет только статус заполнения переменных без вывода паролей и токенов.

## Тест авторизации и диагностика селекторов

1. Проверка входа через Playwright:

```bash
python3 -m services.intimcity --test-auth
```

Если сайт запросит CAPTCHA или дополнительное подтверждение, откроется окно браузера для ручного прохождения, после чего сессия сохранится в `.browser_state/storage_state.json`.

2. Принудительный ручной вход (если требуется пройти CAPTCHA/2FA вручную):

```bash
python3 -m services.intimcity --manual-login
```

3. Диагностика подтверждённых HTML-форм страницы `/blacklist/probiv`:

```bash
python3 -m services.intimcity --diagnose
```

## Запуск бота

```bash
source .venv/bin/activate
python3 bot.py
```

## Тестовая замена модели

Модель по умолчанию — `gpt-4.1`. Инструкция, JSON-схема, правила
рейтинга и форматирование результата не изменены. Явное значение
`OPENAI_MODEL` в окружении имеет приоритет над значением по умолчанию:
для теста задайте `OPENAI_MODEL=gpt-4.1`, для отката — `OPENAI_MODEL=gpt-5-mini`.
Не запускайте второй polling-процесс с токеном работающего бота.

Локальная проверка: `python3 -m unittest discover -s tests`.
Тесты не измеряют реальную скорость OpenAI и не гарантируют совпадения
выводов разных моделей. Сравнение качества и времени требует отдельных
запросов с обезличенными примерами и действующего ключа OpenAI.

Страница состояния тестовой версии без Telegram polling:
`python3 preview.py` (только `0.0.0.0:3000`). Она не обращается к внешним
источникам и не запускает проверки персональных данных.

## Результат технической проверки

На Python 3.12.16 выполнено 103 теста, все успешно. Команда:
` .venv312/bin/python -m unittest discover -s tests `.
Внешние API в тестах подменяются; эти тесты не доказывают ускорение или
равенство качества моделей. Ключ OpenAI есть на платформе, но недоступен
в песочнице. Рабочие настройки и бот не изменялись. До отдельного реального
сравнения моделей публикация не рекомендуется. Итог: `verification.json`.
