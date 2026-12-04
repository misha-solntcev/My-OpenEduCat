# -*- coding: utf-8 -*-
"""LIN-21: документы на /aboutus — в аккордеон (Образование, Документы, МТО).

Страницы в репозитории нет: она живёт в БД (ir.ui.view id=4521, website
page 26) и правится как arch. Скрипт перестраивает указанные секции:
каждая карточка-документ (s_card: обложка + описание, клик по обложке
открывает PDF) заворачивается в пункт аккордеона. Видно название; по клику
раскрывается прежний блок с предпросмотром и описанием — как сделано в
разделе «Основные сведения» (snippet s_accordion).

Секции и их маркеры — в SECTIONS; заголовок, разделитель и любой контент
вне карточек сохраняются как есть.

Идемпотентен: повторный прогон пересобирает аккордеон из найденных в
секции карточек. Карточки, добавленные в секцию между прогонами, при
следующем запуске тоже попадут в аккордеон; порядок карточек сохраняется.

arch_db — translated-поле (jsonb по локалям): пишем напрямую в jsonb, как в
scripts/lin19_aboutus_documents.py; ORM-write пересобирает переводы по
совпадению терминов и разъехался бы между языками.

Запуск из каталога addons:
    docker exec -i odoo-dev-odoo-1 odoo shell -d test4 \
        -c /etc/odoo/odoo.conf --no-http < scripts/lin21_aboutus_accordion.py
На проде — от пользователя сервиса (иначе filestore уйдёт в /root/...):
    sudo -u odoo /usr/bin/odoo shell -d rostschoolspb -c /etc/odoo/odoo.conf \
        --no-http < /opt/odoo/custom-addons/openeducat_erp/scripts/lin21_aboutus_accordion.py
"""
import json
import re

VIEW_ID = 4521
PAGE_MARKER = 'table_of_content_heading_1_4'  # страховка поиска вьюхи по якорю

# name — подпись для лога; h2 — якорь раздела; id'ы — маркеры нашего аккордеона
SECTIONS = [
    {
        'name': 'Образование',
        'h2': 'table_of_content_heading_1_4',
        'accordion_id': 'lin21EduAccordion',
        'collapse_id': 'lin21EduCollapse',
        'item_prefix': 'lin21Edu',
    },
    {
        'name': 'Документы',
        'h2': 'table_of_content_heading_1_8',
        'accordion_id': 'lin21DocAccordion',
        'collapse_id': 'lin21DocCollapse',
        'item_prefix': 'lin21Doc',
    },
    {
        'name': 'Материально-техническое обеспечение',
        'h2': 'table_of_content_heading_1_10',
        'accordion_id': 'lin21MtsAccordion',
        'collapse_id': 'lin21MtsCollapse',
        'item_prefix': 'lin21Mts',
    },
]

env = env  # noqa: F821  (odoo shell)
cr = env.cr if env is not None else None  # noqa: F821  (None — офлайн-тест)

DIV_TOKEN = re.compile(r'<div\b|</div>')
CARD_TOKEN = re.compile(r'<div class="s_card')
CARD_TITLE_TOKEN = re.compile(r'<h5 class="card-title[^"]*">(.*?)</h5>', re.S)
CONTAINER_OPEN = '<div class="s_allow_columns container">'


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


def plain_text(html):
    txt = re.sub(r'<[^>]+>', '', html)
    txt = txt.replace('&nbsp;', ' ').replace('&amp;', '&').replace('\xa0', ' ')
    return txt.strip()


def card_title(card_html):
    """Первый НЕПУСТОЙ card-title: в «Документах» перед настоящим заголовком
    стоит пустой <h5 class="card-title"><br/></h5>."""
    for m in CARD_TITLE_TOKEN.finditer(card_html):
        if plain_text(m.group(1)):
            return m.group(1).strip()
    return None


def find_section(arch, h2_id):
    h2 = arch.find('<h2 id="%s"' % h2_id)
    assert h2 != -1, 'нет заголовка %s' % h2_id
    sec_start = arch.rfind('<section', 0, h2)
    assert sec_start != -1, 'не найдено открытие section'
    sec_end = arch.find('</section>', h2) + len('</section>')
    assert sec_end > sec_start
    return sec_start, sec_end


def build_accordion(cards, cfg):
    """cards: [(suffix, card_html, title_inner)] -> HTML аккордеона."""
    items = []
    for suffix, card_html, title_inner in cards:
        tab_id = '%sTab%s' % (cfg['item_prefix'], suffix)
        btn_id = '%sBtn%s' % (cfg['item_prefix'], suffix)
        # Название уже стоит в шапке пункта — внутри карточки его прячем
        # (текст остаётся в arch: по нему пересобирается шапка при повторном
        # прогоне и на случай правки в редакторе). В «Документах» card-title
        # два — пустой и настоящий, прячем оба.
        card_html = card_html.replace(
            '<h5 class="card-title">', '<h5 class="card-title d-none">')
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
               cfg['collapse_id'], card_html)
        )
    return (
        '<div class="o_container_small">'
        '<div class="s_accordion" data-snippet="s_accordion" data-name="Аккордеон" id="%s">'
        '<div class="accordion s_accordion_highlight" id="%s">%s</div>'
        '</div></div>' % (cfg['accordion_id'], cfg['collapse_id'], ''.join(items))
    )


def extract_cards(inner):
    """[(start, end, suffix, card_html, title_inner)] в порядке arch."""
    cards = []
    for m in CARD_TOKEN.finditer(inner):
        start = m.start()
        end = match_div(inner, start)
        card_html = inner[start:end]
        title = card_title(card_html)
        assert title, 'у карточки нет непустого card-title: %s…' % card_html[:80]
        content_id = re.search(r'/web/content/(\d+)', card_html)
        suffix = content_id.group(1) if content_id else str(len(cards) + 1)
        cards.append((start, end, suffix, card_html, title))
    return cards


def find_old_accordion(inner, accordion_id):
    pos = inner.find('id="%s"' % accordion_id)
    if pos == -1:
        return None
    start = inner.rfind('<div class="o_container_small">', 0, pos)
    assert start != -1, 'не найден контейнер аккордеона %s' % accordion_id
    return start, match_div(inner, start)


def transform_section(arch, cfg):
    sec_start, sec_end = find_section(arch, cfg['h2'])
    section = arch[sec_start:sec_end]

    cont_open = section.find(CONTAINER_OPEN)
    assert cont_open != -1, '[%s] нет контейнера s_allow_columns' % cfg['name']
    inner_start = cont_open + len(CONTAINER_OPEN)
    sec_close = section.rfind('</section>')
    cont_close = section.rfind('</div>', 0, sec_close)
    assert cont_close > inner_start, '[%s] нет закрытия контейнера' % cfg['name']
    inner = section[inner_start:cont_close]

    cards = extract_cards(inner)
    assert cards, '[%s] не найдено ни одной карточки' % cfg['name']

    old_acc = find_old_accordion(inner, cfg['accordion_id'])
    if old_acc:
        rep_start, rep_end = old_acc
    else:
        rep_start, rep_end = cards[0][0], cards[-1][1]
        # между карточками не должно быть постороннего контента — иначе
        # молча потеряем; до первой и после последней карточки — сохраняем
        gap = inner[rep_start:rep_end]
        for _s, _e, _suf, card_html, _t in cards:
            gap = gap.replace(card_html, '', 1)
        assert not gap.strip(), (
            '[%s] между карточками есть контент — скрипт его не сохранит:\n%r'
            % (cfg['name'], gap.strip()[:300]))

    accordion = build_accordion(
        [(suf, html, title) for _s, _e, suf, html, title in cards], cfg)
    new_inner = inner[:rep_start] + accordion + inner[rep_end:]
    new_section = section[:inner_start] + new_inner + section[cont_close:]
    return arch[:sec_start] + new_section + arch[sec_end:], len(cards)


def _view_id(cr):
    cr.execute('SELECT id FROM ir_ui_view WHERE id = %s', (VIEW_ID,))
    row = cr.fetchone()
    if row:
        return row[0]
    # страховка: id в разных базах может отличаться — ищем по якорю раздела
    cr.execute(
        "SELECT id FROM ir_ui_view WHERE arch_db::text LIKE %s ORDER BY id LIMIT 1",
        ('%' + PAGE_MARKER + '%',))
    row = cr.fetchone()
    assert row, 'не найдено представление страницы с разделом «Образование»'
    return row[0]


def main(cr, env):
    view_id = _view_id(cr)
    print('view id: %s' % view_id)
    cr.execute('SELECT arch_db FROM ir_ui_view WHERE id = %s', (view_id,))
    row = cr.fetchone()
    assert row, 'view %s не найден' % view_id
    stored = row[0] or {}
    if isinstance(stored, str):
        stored = json.loads(stored)

    print('languages: %s' % sorted(stored.keys()))
    for lang in sorted(stored.keys()):
        arch = stored[lang]
        counts = []
        for cfg in SECTIONS:
            arch, n_cards = transform_section(arch, cfg)
            counts.append('%s: %s' % (cfg['name'], n_cards))
        if arch == stored[lang]:
            print('  [%s] без изменений (%s)' % (lang, ', '.join(counts)))
            continue
        cr.execute(
            'UPDATE ir_ui_view SET arch_db = arch_db || jsonb_build_object(%s, to_jsonb(%s::text)), '
            'write_date = now() WHERE id = %s',
            (lang, arch, view_id))
        print('  [%s] аккордеоны (%s), len %s -> %s'
              % (lang, ', '.join(counts), len(stored[lang]), len(arch)))

    # arch_prev не трогаем: там предыдущая версия для reset_arch(mode='soft').
    env.invalidate_all()
    cr.commit()
    print('=== ГОТОВО ===')


if cr is not None:
    main(cr, env)  # noqa: F821  (odoo shell)
