"""Заменить разорванное «именуемо|го» на {{student_named}} (шаблоны 1 и 4)."""
import re
import zipfile

SPLIT = re.compile(
    r'именуемо</w:t></w:r>'                       # конец 1-го run'а
    r'<w:r [^>]*><w:rPr>(?:(?!</w:r>).)*?<w:t>го</w:t></w:r>',  # 2-й run
    re.S)

PATHS = [
    '/var/lib/odoo/filestore/test4/cb/cbc2e8f0e9e592f824ef62eaa6227c6c2e7c9a4b',
    '/var/lib/odoo/filestore/test4/3f/3f670d9292e98cf993f66fcb488c4c8f81224d42',
]

for path in PATHS:
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        data = {n: z.read(n) for n in names}
    xml = data['word/document.xml'].decode('utf-8')
    new_xml, n = SPLIT.subn('{{student_named}}</w:t></w:r>', xml)
    assert n == 1, f'{path}: expected 1 replacement, got {n}'
    # Два run'а сливаются в один: <w:t> открывается на 1 меньше, и </w:t>
    # тоже на 1 меньше — баланс сохраняется. Проверяем валидность XML ниже.
    data['word/document.xml'] = new_xml.encode('utf-8')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        for name in names:
            z.writestr(name, data[name])
    print(path.rsplit('/', 1)[-1][:8], 'replaced OK')

# XML validity check
from lxml import etree
for path in PATHS:
    etree.fromstring(zipfile.ZipFile(path).read('word/document.xml'))
    print(path.rsplit('/', 1)[-1][:8], 'XML valid')
print('done')
