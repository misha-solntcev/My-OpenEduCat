# -*- coding: utf-8 -*-
"""Бэкфилл: литеральный «&lt;br/&gt;» в description -> настоящий <br/>.

Зачем. hw_set_text до фикса 2026-12 (ревью, п.3) собирал description как
Markup('<p>%s</p>') % text.replace('\\n', Markup('<br/>')) — то есть
подставлял разметку PLAIN-строкой. markupsafe экранирует вставку: в БД
остаётся «&lt;br/&gt;», html2plaintext возвращает его литералом «<br/>»,
и ленты миниаппа (/api/homework, /teacher_homework, _hw_item_payload)
показывают «...<br/>...» вместо перевода строки (на test4 — 15 заданий,
13 из них опубликованы).

Фикс в hw_set_text теперь пишет Markup(text).replace('\\n', Markup('<br/>'))
— настоящие <br/>. Этот скрипт переводит старые записи на тот же формат
ПО ТЕКСТУ: результат round-trip (hw_text) у записи не меняется, меняется
только кодировка переводов строк в HTML. Пишем description напрямую:
hw_set_text() на сверившихся записях делает early-return и не
переписал бы поле.

Что делает:
1. Ищет op.assignment, у которых в description есть «&lt;br/&gt;»
   (варианты с пробелом «&lt;br /&gt;» тоже).
2. Для каждого берёт canonical-текст hw_text() (он разворачивает
   литеральные <br/>, включая эти) и ПЕРЕзаписывает description через
   hw_set_text() — единственная точка записи текста.
3. hw_set_text сверяет round-trip: записи, где текст совпадает с name,
   получат только переписанный description.

ЗАПУСК С ПРОСМОТРОМ (ничего не пишет, только показывает план):
    docker compose exec -T odoo odoo shell -d test4 --no-http \
        --max-cron-threads=0 < rost_lesson_homework/scripts/backfill_hw_description_br.py

ПОСЛЕ ПРОСМОТРА — переведите DRY_RUN в False и повторите.
"""
import logging

_logger = logging.getLogger(__name__)

# План просмотрен на test4 2026-12-13: 15 заданий, 13 опубликованы.
DRY_RUN = True

Asg = env['op.assignment'].sudo()
# &lt;br/&gt; может лежать и как «&lt;br /&gt;» — маска с необязательным
# пробелом; экранированные сущности в SQL-поиске совпадают буквально.
asgs = Asg.search(['|',
                   ('description', 'ilike', '&lt;br/&gt;'),
                   ('description', 'ilike', '&lt;br /&gt;')])
print('заданий с экранированным <br/>: %d' % len(asgs))

fixed = skipped = failed = 0
for a in asgs:
    # hw_text() разворачивает и литеральные «<br/>» (которые и есть
    # экранированные после html2plaintext), и настоящие <br/> элементы.
    text = a.hw_text()
    if not text:
        skipped += 1
        continue
    if DRY_RUN:
        print('  [%s] %s -> %d строк(и)' % (
            a.state, (text[:60] + '…') if len(text) > 60 else text,
            text.count('\n') + 1))
        fixed += 1
        continue
    try:
        with env.cr.savepoint():
            # hw_set_text() не перепишет запись, где round-trip уже
            # совпадает (old == text -> early return False) — а нужно
            # поменять КОДИРОВКУ переводов строк в description. Поэтому
            # пишем поле напрямую тем же способом, что и hw_set_text.
            from markupsafe import Markup
            a.description = Markup('<p>%s</p>') % Markup(text).replace(
                '\n', Markup('<br/>'))
            env.flush_all()
        fixed += 1
    except Exception:
        _logger.exception('backfill failed for assignment %s', a.id)
        failed += 1

print('=' * 72)
print('обработано: %d, пропущено (пустой текст): %d, ошибок: %d'
      % (fixed, skipped, failed))
if DRY_RUN:
    print('DRY_RUN=True — база НЕ менялась. Переведите DRY_RUN в False.')
else:
    env.cr.commit()
    print('ЗАКОММИЧЕНО')
