# -*- coding: utf-8 -*-
"""LIN-22: подразделы «Образование» на /aboutus — рабочие программы.

Страницы в репозитории нет: она живёт в БД (ir.ui.view id=4521, website
page 26) и правится как arch. Скрипт добавляет в раздел «Образование»
четыре подраздела — Начальное общее образование, Основное общее
образование, Среднее общее образование, Программы внеурочной
деятельности — и складывает в каждый аккордеон документы из папок
НОО/ООО/СОО/РПВД. Дополнительно в существующий верхний аккордеон
(lin21EduAccordion) сразу после ООП НОО добавляются образовательные
программы ООО и СОО (группа top в docs.json). Остальные пункты верхнего
аккордеона (учебные планы) не трогаются. В раздел «Материально-техническое
обеспечение» в конец аккордеона добавляются два положения об ЭИОС
(группа mts).

Документы и обложки загружаются в ir.attachment (res_model='ir.ui.view',
res_id=0, public=True) — как в scripts/lin19_aboutus_documents.py.
Заголовки взяты из самих PDF (первая страница), а не придуманы.

Идемпотентен: вложения ищутся по имени, блоки подразделов с маркером
data-lin22=<group> удаляются и собираются заново — повторный прогон
подхватит изменённые тексты и новые файлы в docs.json.

Входные данные: /tmp/lin22-upload/{noo,ooo,soo,rpvd}/*.pdf,
/tmp/lin22-upload/covers/*.webp, /tmp/lin22-upload/docs.json
(готовятся scripts/lin22_aboutus_prepare.py на хосте).

Запуск из каталога addons:
    docker exec -i odoo-dev-odoo-1 odoo shell -d test4 \\
        -c /etc/odoo/odoo.conf --no-http < scripts/lin22_aboutus_subsections.py
На проде — от пользователя сервиса (иначе filestore уйдёт в /root/...):
    sudo -u odoo /usr/bin/odoo shell -d rostschoolspb \\
        -c /etc/odoo/odoo.conf --no-http \\
        < /opt/odoo/custom-addons/openeducat_erp/scripts/lin22_aboutus_subsections.py
"""
import json
import os
import re
from urllib.parse import quote

VIEW_ID = 4521
SRC_DIR = '/tmp/lin22-upload'
PAGE_MARKER = 'table_of_content_heading_1_4'  # якорь раздела «Образование»

GROUPS = [
    ('noo', 'Начальное общее образование', 'lin22Noo'),
    ('ooo', 'Основное общее образование', 'lin22Ooo'),
    ('soo', 'Среднее общее образование', 'lin22Soo'),
    ('rpvd', 'Программы внеурочной деятельности', 'lin22Vd'),
]

env = env  # noqa: F821  (odoo shell)
cr = env.cr

DIV_TOKEN = re.compile(r'<div\b|</div>')
CONTAINER_OPEN = '<div class="s_allow_columns container">'


def out(msg):
    print(msg)
    cr.flush()


def esc(s):
    return s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def match_div(s, start):
    depth = 0
    for m in DIV_TOKEN.finditer(s, start):
        if m.group(0) == '</div>':
            depth -= 1
            if depth == 0:
                return m.end()
        else:
            depth += 1
    raise AssertionError('не найден закрывающий </div> от позиции %s' % start)


def fmt_size(n):
    if n >= 1048576:
        return ('%.1f МБ' % (n / 1048576.0)).replace('.', ',')
    return '%d КБ' % max(1, round(n / 1024.0))


# ------------------------------------------------------------- вложения
Attachment = env['ir.attachment'].sudo()  # noqa: F821


def ensure_attachment(name, path, mimetype):
    att = Attachment.search([
        ('name', '=', name),
        ('res_model', '=', 'ir.ui.view'),
        ('res_id', '=', 0),
    ], limit=1)
    if att:
        return att
    with open(path, 'rb') as fh:
        raw = fh.read()
    att = Attachment.create({
        'name': name,
        'raw': raw,
        'res_model': 'ir.ui.view',
        'res_id': 0,
        'public': True,
        'website_id': 1,
        'mimetype': mimetype,
    })
    out('  created id=%s %s (%s B)' % (att.id, name, len(raw)))
    return att


with open(os.path.join(SRC_DIR, 'docs.json'), encoding='utf-8') as fh:
    docs = json.load(fh)

out('=== 1. вложения ===')
by_group = {}
for doc in docs:
    pdf_name = doc['file']
    pdf_path = os.path.join(SRC_DIR, doc['group'], pdf_name)
    assert os.path.exists(pdf_path), 'нет файла %s' % pdf_path
    cover_name = os.path.splitext(pdf_name)[0] + '_preview.webp'
    cover_path = os.path.join(SRC_DIR, 'covers', doc['cover'])
    assert os.path.exists(cover_path), 'нет обложки %s' % cover_path
    pdf = ensure_attachment(pdf_name, pdf_path, 'application/pdf')
    cover = ensure_attachment(cover_name, cover_path, 'image/webp')
    by_group.setdefault(doc['group'], []).append((doc, pdf, cover))

cr.commit()  # вложения фиксируем до правки arch

# ----------------------------------------------------------------- HTML
def card_html(doc, pdf, cover):
    href = '/web/content/%s?download=false' % pdf.id
    img = '/web/image/%s-%s/%s' % (cover.id, cover.checksum[:8], quote(cover.name))
    if doc.get('desc'):
        # карточки верхнего блока (ООП) — описание как у ООП НОО из LIN-19
        body = '<p class="card-text">%s</p>' % esc(doc['desc'])
    else:
        meta = '%s стр. · %s' % (doc['pages'], fmt_size(doc['size']))
        body = ('<p class="card-text">%s</p>'
                '<p class="card-text"><a href="%s">Открыть PDF</a> '
                '<span class="text-muted">· %s</span></p>'
                % (esc(doc['official']), href, meta))
    return (
        '<div class="s_card card o_cc o_cc1 oe_snippet_body o_colored_level '
        'o_card_img_horizontal flex-lg-row" data-vxml="001" data-snippet="s_card" '
        'data-name="Карта">'
        '<figure class="o_card_img_wrapper mb-0">'
        '<a href="%s"><img src="%s" alt="" '
        'class="o_card_img rounded-start img img-fluid o_we_custom_image" '
        'loading="lazy"/></a></figure>'
        '<div class="card-body">'
        '<h5 class="card-title d-none">%s</h5>%s'
        '</div></div>'
        % (href, img, esc(doc['title']), body)
    )


def item_html(doc, pdf, cover, prefix, parent_id, extra_attr=''):
    tab_id = '%sTab%s' % (prefix, pdf.id)
    btn_id = '%sBtn%s' % (prefix, pdf.id)
    return (
        '<div data-name="Accordion Item" class="accordion-item '
        'position-relative z-1"%s>'
        '<button aria-controls="%s" data-bs-target="#%s" id="%s" '
        'aria-expanded="false" data-bs-toggle="collapse" '
        'class="accordion-header accordion-button gap-2 bg-transparent h6-fs '
        'fw-bold text-decoration-none text-reset transition-none '
        'justify-content-between collapsed" type="button">'
        '<span class="flex-grow-1"><h5>%s</h5></span></button>'
        '<div aria-labelledby="%s" id="%s" role="region" '
        'data-bs-parent="#%s" class="accordion-collapse collapse">'
        '<div class="accordion-body">%s</div></div></div>'
        % (extra_attr, tab_id, tab_id, btn_id, esc(doc['title']), btn_id,
           tab_id, parent_id, card_html(doc, pdf, cover))
    )


def subsection_html(key, heading, prefix):
    items = [item_html(doc, pdf, cover, prefix, prefix + 'Collapse')
             for doc, pdf, cover in by_group.get(key, [])]
    return (
        '<div class="lin22-subsection" data-lin22="%s">'
        '<h3 class="h4 mt-5 mb-3" id="%sHeading">%s</h3>'
        '<div class="o_container_small">'
        '<div class="s_accordion" data-snippet="s_accordion" '
        'data-name="Аккордеон" id="%sAccordion">'
        '<div class="accordion s_accordion_highlight" id="%sCollapse">%s'
        '</div></div></div></div>'
        % (key, prefix, esc(heading), prefix, prefix, ''.join(items))
    )


def top_items_html():
    """ООП ООО/СОО — в существующий верхний аккордеон (lin21EduCollapse),
    сразу после ООП НОО."""
    return ''.join(
        item_html(doc, pdf, cover, 'lin22Top', 'lin21EduCollapse',
                  extra_attr=' data-lin22-top="%s"' % pdf.id)
        for doc, pdf, cover in by_group.get('top', [])
    )


def mts_items_html():
    """Положения об ЭИОС — в конец аккордеона «Материально-техническое
    обеспечение» (lin21MtsCollapse)."""
    return ''.join(
        item_html(doc, pdf, cover, 'lin22Mts', 'lin21MtsCollapse',
                  extra_attr=' data-lin22-mts="%s"' % pdf.id)
        for doc, pdf, cover in by_group.get('mts', [])
    )


def find_section(arch):
    h2 = arch.find('<h2 id="%s"' % PAGE_MARKER)
    assert h2 != -1, 'нет заголовка раздела «Образование»'
    sec_start = arch.rfind('<section', 0, h2)
    sec_end = arch.find('</section>', h2) + len('</section>')
    assert sec_start != -1 and sec_end > sec_start
    return sec_start, sec_end


def remove_old(arch, key):
    marker = '<div class="lin22-subsection" data-lin22="%s">' % key
    while True:
        pos = arch.find(marker)
        if pos == -1:
            return arch
        arch = arch[:pos] + arch[match_div(arch, pos):]


def remove_top_items(arch):
    marker = 'data-lin22-top="'
    while True:
        pos = arch.find(marker)
        if pos == -1:
            return arch
        start = arch.rfind('<div data-name="Accordion Item"', 0, pos)
        assert start != -1, 'маркер data-lin22-top без карточки аккордеона'
        arch = arch[:start] + arch[match_div(arch, start):]


def remove_mts_items(arch):
    marker = 'data-lin22-mts="'
    while True:
        pos = arch.find(marker)
        if pos == -1:
            return arch
        start = arch.rfind('<div data-name="Accordion Item"', 0, pos)
        assert start != -1, 'маркер data-lin22-mts без карточки аккордеона'
        arch = arch[:start] + arch[match_div(arch, start):]


def insert_top_items(arch, items_html):
    """Вставить пункты сразу после пункта «ООП начального общего образования»."""
    if not items_html:
        return arch
    acc = arch.find('id="lin21EduCollapse"')
    assert acc != -1, 'на странице нет верхнего аккордеона lin21EduCollapse'
    anchor = arch.find('Образовательная программа начального общего образования', acc)
    if anchor != -1:
        start = arch.rfind('<div data-name="Accordion Item"', acc, anchor)
    else:
        start = arch.find('<div data-name="Accordion Item"', acc)
    assert start != -1, 'в верхнем аккордеоне нет ни одного пункта'
    end = match_div(arch, start)
    return arch[:end] + items_html + arch[end:]


def insert_mts_items(arch, items_html):
    """Добавить пункты в конец аккордеона «Материально-техническое обеспечение»."""
    if not items_html:
        return arch
    pos = arch.find('id="lin21MtsCollapse"')
    assert pos != -1, 'на странице нет аккордеона lin21MtsCollapse (МТО)'
    start = arch.rfind('<div', 0, pos)
    end = match_div(arch, start)
    close = end - len('</div>')
    return arch[:close] + items_html + arch[close:]


def rebuild(arch):
    for key, _heading, _prefix in GROUPS:
        arch = remove_old(arch, key)
    arch = remove_top_items(arch)
    arch = remove_mts_items(arch)
    arch = insert_top_items(arch, top_items_html())
    arch = insert_mts_items(arch, mts_items_html())

    sec_start, sec_end = find_section(arch)
    section = arch[sec_start:sec_end]
    cont_open = section.find(CONTAINER_OPEN)
    assert cont_open != -1, 'в разделе «Образование» нет контейнера'
    sec_close = section.rfind('</section>')
    cont_close = section.rfind('</div>', 0, sec_close)
    assert cont_close > cont_open

    blocks = ''.join(subsection_html(*cfg) for cfg in GROUPS)
    new_section = section[:cont_close] + blocks + section[cont_close:]
    return arch[:sec_start] + new_section + arch[sec_end:]


def _view_id():
    cr.execute('SELECT id FROM ir_ui_view WHERE id = %s', (VIEW_ID,))
    row = cr.fetchone()
    if row:
        return row[0]
    cr.execute(
        "SELECT id FROM ir_ui_view WHERE arch_db::text LIKE %s ORDER BY id LIMIT 1",
        ('%' + PAGE_MARKER + '%',))
    row = cr.fetchone()
    assert row, 'не найдено представление страницы с разделом «Образование»'
    return row[0]


out('=== 2. arch ===')
view_id = _view_id()
cr.execute('SELECT arch_db FROM ir_ui_view WHERE id = %s', (view_id,))
row = cr.fetchone()
assert row, 'view %s не найден' % view_id
stored = row[0] or {}
if isinstance(stored, str):
    stored = json.loads(stored)

out('view id: %s, languages: %s' % (view_id, sorted(stored.keys())))
for lang in sorted(stored.keys()):
    arch = stored[lang]
    new_arch = rebuild(arch)
    if new_arch == arch:
        out('  [%s] без изменений' % lang)
        continue
    # arch_db — translated jsonb: пишем напрямую, ORM-write пересобирает
    # переводы по совпадению терминов и разъезжается между языками.
    cr.execute(
        'UPDATE ir_ui_view SET arch_db = arch_db || jsonb_build_object(%s, '
        'to_jsonb(%s::text)), write_date = now() WHERE id = %s',
        (lang, new_arch, view_id))
    out('  [%s] подразделы добавлены, len %s -> %s'
        % (lang, len(arch), len(new_arch)))

# arch_prev не трогаем: там предыдущая версия для reset_arch(mode='soft').
env.invalidate_all()  # noqa: F821
cr.commit()

out('=== ГОТОВО ===')
out('Верхний блок (ООП ООО/СОО): %s' % len(by_group.get('top', [])))
for doc, pdf, _cover in by_group.get('top', []):
    out('  /web/content/%s %s' % (pdf.id, doc['title']))
out('МТО (положения об ЭИОС): %s' % len(by_group.get('mts', [])))
for doc, pdf, _cover in by_group.get('mts', []):
    out('  /web/content/%s %s' % (pdf.id, doc['title']))
for key, heading, _prefix in GROUPS:
    out('%s: %s' % (heading, len(by_group.get(key, []))))
    for doc, pdf, _cover in by_group.get(key, []):
        out('  /web/content/%s %s' % (pdf.id, doc['title']))
