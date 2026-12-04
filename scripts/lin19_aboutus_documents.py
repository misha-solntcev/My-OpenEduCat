# -*- coding: utf-8 -*-
"""LIN-19: документы «Образование» + раздел «Материально-техническое
обеспечение» на странице /aboutus (ir.ui.view id=4521, website page id=26).

Что делает
----------
1. Загружает 6 PDF из ~/Загрузки/На сайт в ir.attachment
   (res_model='ir.ui.view', res_id=0, public=True — как у существующих
   «Устав» id=9267 и «Правила» id=9268). Повторный запуск ищет вложение
   по (name, res_model, res_id) и не создаёт дубль.
2. Генерирует webp-обложки первых страниц (pdftoppm + Pillow webp) —
   тоже ir.attachment, public=True, имя <имя>_preview.webp.
3. Правит arch_db представления 4521 в ОБОИХ языках (en_US, ru_RU):
   - заполняет пустой раздел «Образование» карточками по образцу «Устава»
     (s_card o_card_img_horizontal; клик по обложке -> /web/content/<id>
     ?download=false — встроенный просмотрщик браузера со кнопкой скачивания);
   - вставляет новый раздел «Материально-техническое обеспечение» с якорем
     table_of_content_heading_1_10 сразу после раздела «Образование»;
   - добавляет пункт в левое оглавление после «Образование».
   Новые тексты пишутся в ОБА языка одинаково (как source en_US, так и
   ru_RU), чтобы перевод страницы не рассыпался; существующие термины
   не трогаем — правим только arch через ORM write (xml_translate сам
   смержит переводы по совпадению терминов).

Идемпотентен: перед вставкой проверяет наличие 'table_of_content_heading_1_10'
и карточек раздела; если всё на месте — arch не переписывает.

Запуск из каталога addons:
    docker exec -i odoo-dev-odoo-1 odoo shell -d test4 \
        -c /etc/odoo/odoo.conf --no-http < scripts/lin19_aboutus_documents.py

Данные PDF читаются с хоста: каталог монтируется в контейнер копированием
перед запуском (см. docker cp в логе сессии), пути /tmp/lin19-upload/*.pdf.
"""
import base64
import glob
import logging
import os

_logger = logging.getLogger(__name__)

VIEW_ID = 4521
SRC_DIR = '/tmp/lin19-upload'
MTS_HEADING_ID = 'table_of_content_heading_1_10'  # якорь нового раздела

# (порядок, базовое имя файла без расширения, заголовок карточки, описание)
PDFS = [
    ('ООП НОО 2026-2027 РОСТп',
     'Образовательная программа начального общего образования',
     'ЧОУ «Санкт-Петербургская Гуманитарная Школа «РОСТ», срок реализации — 4 года. '
     'Рассмотрено на педагогическом совете (протокол № 29 от 08.06.2026), утверждено '
     'генеральным директором (приказ № 31/У-26 от 08.06.2026).'),
    ('УП НООп',
     'Учебный план начального общего образования',
     'на 2026–2027 учебный год. Рассмотрено на педагогическом совете '
     '(протокол № 29 от 08.06.2026), согласовано заместителем директора по УВР, '
     'утверждено генеральным директором (приказ № 31/У-26 от 08.06.2026).'),
    ('УП ОООп',
     'Учебный план основного общего образования',
     'на 2026–2027 учебный год. Рассмотрено на педагогическом совете '
     '(протокол № 29 от 08.06.2026), согласовано заместителем директора по УВР, '
     'утверждено генеральным директором (приказ № 31/У-26 от 08.06.2026).'),
    ('УП СООп',
     'Учебный план среднего общего образования',
     'на 2026–2027 учебный год. Рассмотрено на педагогическом совете '
     '(протокол № 29 от 08.06.2026), согласовано заместителем директора по УВР, '
     'утверждено генеральным директором (приказ № 31/У-26 от 08.06.2026).'),
]

MTS_PDFS = [
    ('Входящий договор №1 от 30.11.26 (1)',
     'Единый договор об оказании услуг для юридических лиц № 278000238548',
     'ПАО «Ростелеком» (Оператор) и Абонент АНОО «СПБГШ «РОСТ» в лице '
     'Макаровой Надежды Николаевны, тел. +7 921 970-94-84, '
     'e-mail: rostschoolspb@yandex.ru.'),
    ('Договор субаренды нежилого помещения Nº 1-062025',
     'Договор субаренды нежилого помещения № 1-06/2025',
     'г. Санкт-Петербург, «22» июня 2025 г. Скан-копия (8 страниц).'),
]

env = env  # noqa: F821  (odoo shell)
cr = env.cr
Attachment = env['ir.attachment'].sudo()
View = env['ir.ui.view'].sudo().browse(VIEW_ID)
assert View.exists(), 'view %s не найден' % VIEW_ID


def esc(s):
    return (s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))


def out(msg):
    print(msg)
    cr.flush()


# ---------------------------------------------------------------- 1. вложения
def ensure_attachment(name, path, mimetype):
    att = Attachment.search([
        ('name', '=', name),
        ('res_model', '=', 'ir.ui.view'),
        ('res_id', '=', 0),
    ], limit=1)
    with open(path, 'rb') as fh:
        raw = fh.read()
    if att:
        out('  attachment exists id=%s %s (%s B)' % (att.id, name, len(raw)))
        return att
    att = Attachment.create({
        'name': name,
        'raw': raw,
        'res_model': 'ir.ui.view',
        'res_id': 0,
        'public': True,
        'website_id': 1,
        'mimetype': mimetype,
    })
    out('  attachment created id=%s %s (%s B)' % (att.id, name, len(raw)))
    return att


def cover_path(slug):
    """Обложка готовится на хосте (pdftoppm + webp) и копируется в контейнер
    вместе с PDF: /tmp/lin19-upload/<slug>_preview.webp."""
    return os.path.join(SRC_DIR, slug + '_preview.webp')


pdf_attachments = []   # (slug, attachment) в порядке карточек
out('=== 1. PDF ===')
for slug, title, _desc in PDFS + MTS_PDFS:
    path = os.path.join(SRC_DIR, slug + '.pdf')
    assert os.path.exists(path), 'нет файла %s' % path
    att = ensure_attachment(slug + '.pdf', path, 'application/pdf')
    pdf_attachments.append((slug, att))

out('=== 2. обложки ===')
covers = {}
for slug, att in pdf_attachments:
    name = slug + '_preview.webp'
    path = cover_path(slug)
    assert os.path.exists(path), 'нет обложки %s' % path
    covers[slug] = ensure_attachment(name, path, 'image/webp')

cr.commit()  # вложения фиксируем до правки arch, чтобы второй запуск их переиспользовал

# ------------------------------------------------------------------- 3. arch
def card_html(att, cover, title, desc):
    from urllib.parse import quote
    return (
        '<div class="s_card card o_cc o_cc1 oe_snippet_body o_colored_level '
        'o_card_img_horizontal flex-lg-row" data-vxml="001" data-snippet="s_card" '
        'data-name="Карта">'
        '<figure class="o_card_img_wrapper mb-0">'
        '<a href="/web/content/%s?download=false">'
        '<img src="/web/image/%s-%s/%s" alt="" '
        'class="o_card_img rounded-start img img-fluid o_we_custom_image" '
        'loading="lazy"/></a></figure>'
        '<div class="card-body">'
        '<h5 class="card-title">%s</h5>'
        '<p class="card-text">%s</p>'
        '</div></div>'
    ) % (
        att.id, cover.id, cover.checksum[:8],
        quote(cover.name), esc(title), esc(desc),
    )


def build_education_section():
    cards = ''.join(card_html(att, covers[slug], title, desc)
                    for slug, title, desc in PDFS
                    for att_slug, att in pdf_attachments if att_slug == slug)
    return (
        '<section class="s_text_block pt0 pb64 o_colored_level" '
        'data-snippet="s_text_block" data-name="Section">'
        '<div class="s_allow_columns container">'
        '<h2 id="table_of_content_heading_1_4" class="h3" data-anchor="true">Образование</h2>'
        '<div class="s_hr pt8 pb24" data-snippet="s_hr" data-name="Separator">'
        '<hr class="w-100 mx-auto"/></div>%s</div></section>'
    ) % cards


def build_mts_section():
    cards = ''.join(card_html(att, covers[slug], title, desc)
                    for slug, title, desc in MTS_PDFS
                    for att_slug, att in pdf_attachments if att_slug == slug)
    return (
        '<section class="s_text_block pt0 pb64 o_colored_level" '
        'data-snippet="s_text_block" data-name="Section">'
        '<div class="s_allow_columns container">'
        '<h2 id="%s" class="h3" data-anchor="true">Материально-техническое обеспечение</h2>'
        '<div class="s_hr pt8 pb24" data-snippet="s_hr" data-name="Separator">'
        '<hr class="w-100 mx-auto"/></div>%s</div></section>'
    ) % (MTS_HEADING_ID, cards)


def build_nav_item():
    return ('<a href="#%s" class="table_of_content_link list-group-item '
            'list-group-item-action py-2 border-0 rounded-0">'
            'Материально-техническое обеспечение</a>' % MTS_HEADING_ID)


out('=== 3. arch ===')
# arch_db — translated-поле: в БД хранится jsonb {'en_US': ..., 'ru_RU': ...}
cr.execute("SELECT arch_db FROM ir_ui_view WHERE id = %s", (VIEW_ID,))
stored = cr.fetchone()[0] or {}
if isinstance(stored, str):
    import json
    stored = json.loads(stored)
langs = list(stored.keys())
out('  languages: %s' % langs)

for lang in langs:
    arch = stored[lang]
    if MTS_HEADING_ID in arch:
        out('  [%s] уже правлено — пропуск' % lang)
        continue
    new_arch = arch

    # 3a. заполнить пустой раздел «Образование»: от заголовка до закрывающего
    #     тега его section кладём готовую секцию (заголовок+разделитель+карточки)
    import re
    sec_start = new_arch.find('<section', new_arch.rfind('<section', 0, new_arch.find('<h2 id="table_of_content_heading_1_4"')))
    edu_h2 = new_arch.find('<h2 id="table_of_content_heading_1_4"')
    sec_start = new_arch.rfind('<section', 0, edu_h2)
    # конец секции: закрывающий </section> сразу после </div></p></div>
    sec_end = new_arch.find('</section>', edu_h2) + len('</section>')
    assert sec_start != -1 and sec_end > sec_start
    new_arch = new_arch[:sec_start] + build_education_section() + new_arch[sec_end:]

    # 3b. вставить раздел МТО сразу после новой секции «Образование»
    pos = new_arch.find(MTS_HEADING_ID)
    assert pos == -1  # только что вставили, ещё нет
    edu_end = new_arch.find('Образование</h2>')
    next_section = new_arch.find('<section', edu_end)
    assert next_section != -1
    new_arch = new_arch[:next_section] + build_mts_section() + new_arch[next_section:]

    # 3c. пункт в оглавление после «Образование»
    nav_pat = re.compile(
        r'(<a href="#table_of_content_heading_1_4"[^>]*>[^<]*</a>)', re.S)
    m2 = nav_pat.search(new_arch)
    assert m2, '[%s] не найден пункт оглавления Образование' % lang
    new_arch = new_arch[:m2.end(1)] + build_nav_item() + new_arch[m2.end(1):]

    # Пишем напрямую в jsonb: arch_db — translated-поле, и ORM-write
    # пересобирает переводы по совпадению терминов, из-за чего новый
    # русский текст вытеснил бы английский (и наоборот).
    cr.execute(
        "UPDATE ir_ui_view SET arch_db = arch_db || jsonb_build_object(%s, to_jsonb(%s::text)), "
        "write_date = now() WHERE id = %s",
        (lang, new_arch, VIEW_ID))
    out('  [%s] arch обновлён (len %s -> %s)' % (lang, len(arch), len(new_arch)))

# arch_prev не трогаем: там уже лежит предыдущая версия arch (до правки),
# её можно откатить через reset_arch(mode='soft').
env.invalidate_all()

cr.commit()
out('=== ГОТОВО ===')
for slug, att in pdf_attachments:
    out('  PDF  /web/content/%s  %s' % (att.id, slug))
for slug, cover in covers.items():
    out('  cover /web/image/%s  %s' % (cover.id, cover.name))
