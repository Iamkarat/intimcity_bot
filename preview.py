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
<title>Проверка замены модели</title><style>
body{margin:0;background:#101720;color:#e8edf5;font:17px/1.7 system-ui,sans-serif}
main{max-width:760px;margin:6vh auto;padding:24px}small{color:#90b9ed}
h1{line-height:1.2}section{padding:24px;border:1px solid #344355;border-radius:16px}
code{color:#a9d1ff}li{margin:12px 0}</style><main><small>ТЕСТОВАЯ ВЕРСИЯ · БЕЗ ПУБЛИКАЦИИ</small>
<h1>Замена модели анализа</h1><section><p>Модель в тестовом коде: <code>'''
                       + escape(model) + '''</code></p><ul>
<li>Python 3.12: 103 теста из 103 пройдены.</li>
<li>В том числе проверены выбор модели, передача прежней инструкции и JSON-схемы.</li>
<li>Инструкция анализа, правила рейтинга и оформление ответа не изменены.</li>
<li>Откат: <code>OPENAI_MODEL=gpt-5-mini</code>.</li></ul></section>
<h2>Что пока не проверено</h2>
<p>Реальная скорость, стоимость и качество GPT-4.1: ключ OpenAI недоступен в песочнице.
На платформе ключ настроен как секрет; его значение не извлекалось и не копировалось.</p>
<p>Ответ за 20 секунд не гарантирован. Автоматические тесты используют подмену внешних запросов
и не заменяют сравнение моделей через OpenAI API.</p>
<p>Это страница состояния, а не работающий Telegram-бот. Опрос Telegram и запросы к внешним
источникам здесь отключены. Рабочий бот и его настройки не менялись.</p>
<p>Публикация до реального сравнения моделей не рекомендуется.</p></main></html>''').encode()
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
