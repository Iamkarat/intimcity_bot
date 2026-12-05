"""Sandbox-only status page; no Telegram polling or external requests."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from html import escape
import json
from pathlib import Path
from config import load_settings


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ('/', '/health'):
            self.send_error(404)
            return
        model = load_settings().openai_model
        report_path = Path(__file__).with_name('verification.json')
        verification = json.loads(report_path.read_text()) if report_path.exists() else {}
        if self.path == '/health':
            content = json.dumps({'status': 'ok', 'model': model, 'mode': 'preview-only',
                                  'telegram_polling': False, 'verification': verification}).encode()
            content_type = 'application/json'
        else:
            content = ('''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Оптимизация Интимсити</title><style>
body{margin:0;background:#101720;color:#e8edf5;font:17px/1.7 system-ui,sans-serif}
main{max-width:760px;margin:6vh auto;padding:24px}small{color:#90b9ed}
h1{line-height:1.2}section{padding:24px;border:1px solid #344355;border-radius:16px}
li{margin:12px 0}</style><main><small>ТЕСТОВАЯ ВЕРСИЯ · БЕЗ ПУБЛИКАЦИИ</small>
<h1>Оптимизация работы с Интимсити</h1><section><ul>
<li>При ошибке вкладки сохраняются работающий браузер и сессия.</li>
<li>Медленный ответ больше не вызывает обязательный перезапуск браузера.</li>
<li>Добавлены замеры этапов и категории ошибок без контактов и URL в новых логах.</li>
<li>Нет автоматического повторения запроса после ошибки отправки: защита от дублей.</li>
<li>Парсер, отзывы и проверка полноты статистики не сокращались.</li>
</ul></section><h2>Проверка</h2><p>108 из 108 автоматических тестов пройдены на Python 3.12.
Внешние сервисы в тестах подменены. Реальная скорость Интимсити не измерена:
авторизованная сессия сайта недоступна в песочнице.</p>
<p>Это страница состояния, а не Telegram-бот. Опрос Telegram отключён.
Изменения этого этапа не опубликованы. Ответ за 20 секунд не гарантируется.</p></main></html>''').encode()
            content_type = 'text/html; charset=utf-8'
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Security-Policy', 'frame-ancestors *')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)


if __name__ == '__main__':
    HTTPServer(('0.0.0.0', 3000), Handler).serve_forever()
