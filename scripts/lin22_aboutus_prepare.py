# -*- coding: utf-8 -*-
"""LIN-22: подготовка загрузки документов «Образование» на /aboutus.

Запускается на ХОСТЕ (нужны pdftotext/pdfinfo/pdftoppm и Pillow), результат
кладётся в LIN22_OUT (по умолчанию /tmp/lin22-upload):

    /tmp/lin22-upload/
        noo/*.pdf, ooo/*.pdf, soo/*.pdf, rpvd/*.pdf   — копии исходников
        covers/*.webp                                  — обложки первых страниц
        docs.json                                      — заголовки и метаданные

Затем каталог целиком переносится в контейнер/на сервер к пути SRC_DIR из
scripts/lin22_aboutus_subsections.py:

    docker cp /tmp/lin22-upload odoo-dev-odoo-1:/tmp/

Заголовки НЕ придумываются: скрипт берёт «РАБОЧАЯ ПРОГРАММА …» с первой
страницы каждого PDF; диапазон классов, если он не пропечатался в PDF,
добирается из имени файла. Уровень (базовый/углублённый) — тоже из PDF.

Исходные папки: LIN22_SRC (по умолчанию ~/Загрузки), подпапки НОО, ООО,
СОО, РПВД.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile

from PIL import Image

BASE = os.environ.get('LIN22_SRC', os.path.expanduser('~/Загрузки'))
OUT = os.environ.get('LIN22_OUT', '/tmp/lin22-upload')
COVERS = os.path.join(OUT, 'covers')
GROUPS = [('НОО', 'noo', 'Начальное общее образование'),
          ('ООО', 'ooo', 'Основное общее образование'),
          ('СОО', 'soo', 'Среднее общее образование'),
          ('РПВД', 'rpvd', 'Программы внеурочной деятельности')]

# порядок предметов в подразделе (как в учебном плане, не по алфавиту)
ORDER = {
    'noo': ['Русский язык', 'Литературное чтение', 'Английский', 'Математика',
            'Окружающий мир', 'ОРКСЭ', 'Музыка', 'ИЗО', 'Труд', 'Физкультура'],
    'ooo': ['Русский язык', 'Литература', 'Английский', 'Математика 5-6',
            'Алгебре', 'Геометрия', 'ВиС', 'Информатика', 'История',
            'Обществознание', 'География', 'Биология', 'Физика', 'Химия',
            'ДНКНР', 'Музыка', 'ИЗО', 'Труд', 'ОБиЗР'],
    'soo': ['Русский язык', 'Литература', 'Английский', 'Алгебре', 'Геометрия',
            'ВиС', 'Информатика', 'История', 'Обществознание', 'География',
            'Биология', 'Физика', 'Химия', 'ОБиЗР', 'Физкультура'],
    'rpvd': ['Разговоры о важном', 'Россия', 'Профориентация',
             'Функциональная грамотность', 'Основы логики',
             'В мире русского языка', 'Музыкальный театр',
             'Основы военной подготовки'],
}


def sh(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, errors='replace')


def pdf_text(path, pages=2):
    return sh(['pdftotext', '-f', '1', '-l', str(pages), '-layout', path, '-']).stdout


def pages_count(path):
    m = re.search(r'^Pages:\s+(\d+)', sh(['pdfinfo', path]).stdout, re.M)
    return int(m.group(1)) if m else 0


def norm(s):
    s = re.sub(r'\s+', ' ', s).strip()
    s = re.sub(r'(\d)\s*[-–—]\s*(\d)', r'\1–\2', s)
    return s


def title_from(path):
    lines = [re.sub(r'\s+', ' ', l).strip() for l in pdf_text(path).splitlines()]
    lines = [l for l in lines if l]
    start = next((i for i, l in enumerate(lines)
                  if re.match(r'^РАБОЧАЯ ПРОГРАММА', l)), None)
    if start is None:
        return None
    parts = []
    for l in lines[start:start + 8]:
        if l.startswith(('Санкт-Петербург', 'г. Санкт-Петербург')):
            break
        l = re.sub(r'\(ID \d+\)', '', l).strip()
        if not l:
            continue
        parts.append(l)
        if re.match(r'^для обучающихся', l):
            break
    return norm(' '.join(parts)) or None


def grades_from_filename(fname):
    m = re.search(r'(\d+)\s*-\s*(\d+)\s*(?:кл|класс)', fname)
    if m:
        return '%s–%s' % (m.group(1), m.group(2))
    m = re.search(r'(\d+)\s*(?:кл|класс)', fname)
    if m:
        return m.group(1)
    return None


def build_titles(official, fname):
    official = norm(official).replace(' - ', ' — ')
    # диапазон классов мог не пропечататься в PDF — берём из имени файла
    if re.search(r'для обучающихся классов', official):
        g = grades_from_filename(fname)
        official = official.replace('для обучающихся классов',
                                    'для обучающихся %s классов' % g)
    level = ''
    m = re.search(r'[.(]?\s*(базовый|углубл[её]нный)\s+уровень\)?', official, re.I)
    if m:
        level = m.group(1).lower().replace('ё', 'е')
    m = re.search(r'«([^»]+)»', official)
    if m:
        subject = m.group(1)
    else:
        m = re.search(
            r'ВНЕУРОЧНОЙ ДЕЯТЕЛЬНОСТИ\s+(.+?)\s+для обучающихся', official)
        subject = m.group(1).strip(' «»') if m else fname.rsplit('.', 1)[0]
    subject = norm(re.sub(r'[.(]?\s*(базовый|углубл[её]нный)\s+уровень\)?', '',
                          subject, flags=re.I))
    subject = subject.strip(' .')
    subject = subject.replace(' - ', ' — ')
    g = re.search(r'для обучающихся ([\d–]+) класс', official)
    grades = g.group(1) if g else ''
    kind = ' курса' if 'учебного курса' in official else ''
    suffix = ''
    if level == 'базовый':
        suffix = ', базовый уровень'
    elif level == 'углубленный':
        suffix = ', углублённый уровень'
    classes = 'класс' if grades and '–' not in grades else 'классы'
    short = 'Рабочая программа%s «%s»' % (kind, subject)
    if grades:
        short += ', %s %s%s' % (grades, classes, suffix)
    else:
        short += suffix
    return short, official


def make_cover(pdf, dest):
    with tempfile.TemporaryDirectory() as td:
        sh(['pdftoppm', '-f', '1', '-l', '1', '-r', '50', '-png', '-singlefile',
            pdf, os.path.join(td, 'p')])
        png = os.path.join(td, 'p.png')
        im = Image.open(png).convert('RGB')
        w = 520
        h = round(im.height * w / im.width)
        im = im.resize((w, h), Image.Resampling.LANCZOS)
        im.save(dest, 'WEBP', quality=80, method=5)


if os.path.isdir(OUT):
    shutil.rmtree(OUT)
os.makedirs(COVERS)

docs = []
for folder, key, heading in GROUPS:
    d = os.path.join(BASE, folder)
    files = sorted(f for f in os.listdir(d) if f.lower().endswith('.pdf'))

    def rank(f):
        for i, needle in enumerate(ORDER[key]):
            if needle.lower() in f.lower():
                return i
        return len(ORDER[key])

    files.sort(key=rank)
    os.makedirs(os.path.join(OUT, key), exist_ok=True)
    for idx, fname in enumerate(files, 1):
        path = os.path.join(d, fname)
        official = title_from(path)
        assert official, fname
        short, official = build_titles(official, fname)
        cover_name = '%s_%02d.webp' % (key, idx)
        make_cover(path, os.path.join(COVERS, cover_name))
        shutil.copy2(path, os.path.join(OUT, key, fname))
        docs.append({
            'group': key,
            'heading': heading,
            'file': fname,
            'path': path,
            'title': short,
            'official': official,
            'pages': pages_count(path),
            'size': os.path.getsize(path),
            'cover': cover_name,
        })
        print('%-5s %-55s -> %s' % (key, fname[:55], short))

# ООП ООО/СОО лежат в корне ~/Загрузки и встают в ВЕРХНИЙ аккордеон
# «Образования» сразу после ООП НОО (группа top).
EXTRA_DIR = os.path.join(OUT, 'top')
os.makedirs(EXTRA_DIR, exist_ok=True)
oop = sorted(f for f in os.listdir(BASE)
             if f.startswith('ООП') and f.lower().endswith('.pdf'))
for idx, fname in enumerate([f for f in oop if 'ООО' in f] +
                            [f for f in oop if 'ООО' not in f], 1):
    path = os.path.join(BASE, fname)
    is_ooo = 'ООО' in fname
    official = ('Образовательная программа основного общего образования' if is_ooo
                else 'Образовательная программа среднего общего образования')
    title = official
    desc = ('ЧОУ «Санкт-Петербургская Гуманитарная Школа «РОСТ», срок реализации — %s. '
            'Рассмотрено на педагогическом совете (протокол № 29 от 08.06.2026), '
            'утверждено генеральным директором (приказ № 31/У-26 от 08.06.2026).'
            % ('5 лет' if is_ooo else '2 года'))
    cover_name = 'top_%02d.webp' % idx
    make_cover(path, os.path.join(COVERS, cover_name))
    shutil.copy2(path, os.path.join(EXTRA_DIR, fname))
    docs.append({
        'group': 'top',
        'heading': '',
        'file': fname,
        'path': path,
        'title': title,
        'official': official,
        'desc': desc,
        'pages': pages_count(path),
        'size': os.path.getsize(path),
        'cover': cover_name,
    })
    print('%-5s %-55s -> %s' % ('top', fname[:55], title))

# Положения для раздела «Материально-техническое обеспечение» — в аккордеон
# lin21MtsCollapse, в конец (группа mts).
MTO_DOCS = [
    ('Положение о ЭОСп.pdf',
     'Положение об электронной информационно-образовательной среде',
     'Положение об электронной информационно-образовательной среде'),
    ('Положение о порядке доступа к ЭОС.pdf',
     'Положение о порядке доступа к информационно-телекоммуникационным сетям и базам данных',
     'Положение о порядке доступа участников образовательного процесса к '
     'информационно-телекоммуникационным сетям и базам данных, учебным и '
     'методическим материалам, музейным фондам, материально-техническим '
     'средствам обеспечения образовательной деятельности в ЧОУ СПБГШ «РОСТ»'),
]
MTS_DIR = os.path.join(OUT, 'mts')
os.makedirs(MTS_DIR, exist_ok=True)
for idx, (fname, title, official) in enumerate(MTO_DOCS, 1):
    path = os.path.join(BASE, fname)
    assert os.path.exists(path), path
    cover_name = 'mts_%02d.webp' % idx
    make_cover(path, os.path.join(COVERS, cover_name))
    shutil.copy2(path, os.path.join(MTS_DIR, fname))
    docs.append({
        'group': 'mts',
        'heading': '',
        'file': fname,
        'path': path,
        'title': title,
        'official': official,
        'pages': pages_count(path),
        'size': os.path.getsize(path),
        'cover': cover_name,
    })
    print('%-5s %-55s -> %s' % ('mts', fname[:55], title))

with open(os.path.join(OUT, 'docs.json'), 'w', encoding='utf-8') as f:
    json.dump(docs, f, ensure_ascii=False, indent=1)

names = [d['file'] for d in docs]
dups = {n for n in names if names.count(n) > 1}
print('total:', len(docs), 'dups:', dups)
print('total size MB:', round(sum(d['size'] for d in docs) / 1048576, 1))
