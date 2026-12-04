# -*- coding: utf-8 -*-
"""LIN-21: документы раздела «Образование» на /aboutus — в аккордеон.

Страницы в репозитории нет: она живёт в БД (ir.ui.view id=4521, website
page 26) и правится как arch. Скрипт перестраивает секцию «Образование»
(h2#table_of_content_heading_1_4): каждая карточка-документ (s_card:
обложка + описание, клик по обложке открывает PDF) заворачивается в пункт
аккордеона. Видно название; по клику раскрывается прежний блок с
предпросмотром и описанием — как сделано в разделе «Основные сведения»
(snippet s_accordion).

Идемпотентен: повторный прогон пересобирает аккордеон из найденных в
секции карточек. Карточки, добавленные в секцию между прогонами (например,
17 рабочих программ), при следующем запуске тоже попадут в аккордеон;
порядок карточек сохраняется.

arch_db — translated-поле (jsonb по локалям): пишем напрямую в jsonb, как в
scripts/lin19_aboutus_documents.py; ORM-write пересобирает переводы по
совпадению терминов и разъехался бы между языками.

Запуск из каталога addons:
    docker exec -i odoo-dev-odoo-1 odoo shell -d test4 \
        -c /etc/odoo/odoo.conf --no-http < scripts/lin21_aboutus_accordion.py
"""
import json
import re

VIEW_ID = 4521
EDU_H2_ID = 'table_of_content_heading_1_4'
ACCORDION_ID = 'lin21EduAccordion'
COLLAPSE_ID = 'lin21EduCollapse'

env = env  # noqa: F821  (odoo shell)
cr = env.cr if env is not None else None  # noqa: F821  (None — офлайн-тест transform)

DIV_TOKEN = re.compile(r'<div\b|</div>')
CARD_TOKEN = re.compile(r'<div class="s_card')


def match_div(s, start):
    """start — индекс первого '<div'; вернуть индекс сразу после парного </div>."""
    depth = 0
    for m in DIV_TOKEN.finditer(s, start):
        if m.group(0) == '</div>':
            depth -= 1
            if depth == 0:
                return m.end()
        else:
            depth += 1
    raise AssertionError('не найден закрывающий </div> от позиции %s' % start)


def find_section(arch):
    h2 = arch.find('<h2 id="%s"' % EDU_H2_ID)
    assert h2 != -1, 'нет заголовка %s' % EDU_H2_ID
    sec_start = arch.rfind('<section', 0, h2)
    assert sec_start != -1, 'не найдено открытие section'
    sec_end = arch.find('</section>', h2) + len('</section>')
    assert sec_end > sec_start
    return sec_start, sec_end


def build_accordion(cards):
    """cards: [(suffix, card_html, title_inner)] -> HTML аккордеона."""
    items = []
    for suffix, card_html, title_inner in cards:
        tab_id = 'lin21EduTab%s' % suffix
        btn_id = 'lin21EduBtn%s' % suffix
        # Название уже стоит в шапке пункта — внутри карточки его прячем
        # (текст остаётся в arch: по нему пересобирается шапка при повторном
        # прогоне и на случай правки в редакторе).
        card_html = card_html.replace(
            '<h5 class="card-title">', '<h5 class="card-title d-none">', 1)
        items.append(
            '<div data-name="Accordion Item" class="accordion-item position-relative z-1">'
            '<button aria-controls="%s" data-bs-target="#%s" id="%s" aria-expanded="false" '
            'data-bs-toggle="collapse" class="accordion-header accordion-button gap-2 '
            'bg-transparent h6-fs fw-bold text-decoration-none text-reset transition-none '
            'justify-content-between collapsed" type="button">'
            '<span class="flex-grow-1"><h5>%s</h5></span></button>'
            '<div aria-labelledby="%s" id="%s" role="region" data-bs-parent="#%s" '
            'class="accordion-collapse collapse">'
            '<div class="accordion-body">%s</div>'
            '</div></div>'
            % (tab_id, tab_id, btn_id, title_inner, btn_id, tab_id,
               COLLAPSE_ID, card_html)
        )
    return (
        '<div class="o_container_small">'
        '<div class="s_accordion" data-snippet="s_accordion" data-name="Аккордеон" id="%s">'
        '<div class="accordion s_accordion_highlight" id="%s">%s</div>'
        '</div></div>' % (ACCORDION_ID, COLLAPSE_ID, ''.join(items))
    )


def transform(arch):
    sec_start, sec_end = find_section(arch)
    section = arch[sec_start:sec_end]

    cont_open = section.find('<div class="s_allow_columns container">')
    assert cont_open != -1, 'нет контейнера раздела Образование'
    cont_inner_start = cont_open + len('<div class="s_allow_columns container">')
    cont_close = section.rfind('</div></section>')
    assert cont_close > cont_inner_start, 'нет закрытия контейнера раздела Образование'
    inner = section[cont_inner_start:cont_close]

    # заголовок и разделитель — сохраняем как есть
    h2 = inner.find('<h2 id="%s"' % EDU_H2_ID)
    h2_end = inner.find('</h2>', h2) + len('</h2>')
    heading_block = inner[h2:h2_end]
    hr_start = inner.find('<div class="s_hr', h2_end)
    assert hr_start != -1, 'нет разделителя под заголовком'
    hr_end = match_div(inner, hr_start)
    sep_block = inner[hr_start:hr_end]

    # старый аккордеон (если уже стоит) вырезаем целиком
    old_acc = None
    acc_pos = inner.find('id="%s"' % ACCORDION_ID)
    if acc_pos != -1:
        acc_start = inner.rfind('<div class="o_container_small">', 0, acc_pos)
        assert acc_start != -1, 'не найден контейнер старого аккордеона'
        acc_end = match_div(inner, acc_start)
        old_acc = inner[acc_start:acc_end]

    # карточки — в порядке следования в arch (в т.ч. внутри старого аккордеона)
    cards = []
    for m in CARD_TOKEN.finditer(inner):
        start = m.start()
        end = match_div(inner, start)
        card_html = inner[start:end]
        t = re.search(r'<h5 class="card-title[^"]*">(.*?)</h5>', card_html, re.S)
        assert t, 'у карточки нет заголовка card-title: %s…' % card_html[:80]
        content_id = re.search(r'/web/content/(\d+)', card_html)
        suffix = content_id.group(1) if content_id else str(len(cards) + 1)
        cards.append((suffix, card_html, t.group(1).strip()))
    assert cards, 'в разделе Образование не найдено ни одной карточки'

    # страховка: кроме заголовка, разделителя, карточек и старого аккордеона
    # в контейнере не должно быть постороннего контента — иначе молча потеряем
    skeleton = inner
    for block in (old_acc, heading_block, sep_block):
        if block:
            skeleton = skeleton.replace(block, '', 1)
    if old_acc:
        pass  # карточки уже внутри вырезанного аккордеона
    else:
        for _suffix, card_html, _title in cards:
            skeleton = skeleton.replace(card_html, '', 1)
    assert not skeleton.strip(), (
        'в разделе Образование есть контент помимо карточек — '
        'скрипт его не сохранит, нужен ручной разбор:\n%r' % skeleton.strip()[:300])

    accordion = build_accordion(cards)
    new_inner = '\n                            %s\n                            %s\n                            %s\n                        ' % (
        heading_block, sep_block, accordion)
    new_section = section[:cont_inner_start] + new_inner + section[cont_close:]
    return arch[:sec_start] + new_section + arch[sec_end:], len(cards)


def _view_id(cr):
    cr.execute('SELECT id FROM ir_ui_view WHERE id = %s', (VIEW_ID,))
    row = cr.fetchone()
    if row:
        return row[0]
    # страховка: id в разных базах может отличаться — ищем по якорю раздела
    cr.execute(
        "SELECT id FROM ir_ui_view WHERE arch_db::text LIKE %s ORDER BY id LIMIT 1",
        ('%' + EDU_H2_ID + '%',))
    row = cr.fetchone()
    assert row, 'не найдено представление страницы с разделом «Образование»'
    return row[0]


def main(cr, env):
    view_id = _view_id(cr)
    print('view id: %s' % view_id)
    cr.execute('SELECT arch_db FROM ir_ui_view WHERE id = %s', (view_id,))
    row = cr.fetchone()
    assert row, 'view %s не найден' % VIEW_ID
    stored = row[0] or {}
    if isinstance(stored, str):
        stored = json.loads(stored)

    print('languages: %s' % sorted(stored.keys()))
    for lang in sorted(stored.keys()):
        new_arch, n_cards = transform(stored[lang])
        if new_arch == stored[lang]:
            print('  [%s] без изменений (карточек: %s)' % (lang, n_cards))
            continue
        cr.execute(
            'UPDATE ir_ui_view SET arch_db = arch_db || jsonb_build_object(%s, to_jsonb(%s::text)), '
            'write_date = now() WHERE id = %s',
            (lang, new_arch, view_id))
        print('  [%s] карточек в аккордеоне: %s (len %s -> %s)'
              % (lang, n_cards, len(stored[lang]), len(new_arch)))

    # arch_prev не трогаем: там предыдущая версия для reset_arch(mode='soft').
    env.invalidate_all()
    cr.commit()
    print('=== ГОТОВО ===')


if cr is not None:
    main(cr, env)  # noqa: F821  (odoo shell)
