"""Заменить «именуемого» на {{student_named}} в трёх .docx-шаблонах школы."""
import re
import shutil
import zipfile

FILES = {
    'contract1': '/var/lib/odoo/filestore/test4/cb/cbc2e8f0e9e592f824ef62eaa6227c6c2e7c9a4b',
    'agreement5': '/var/lib/odoo/filestore/test4/06/06427aa9108c1cfd1b02a23ea2316e4c82decfab',
    'contract4': '/var/lib/odoo/filestore/test4/3f/3f670d9292e98cf993f66fcb488c4c8f81224d42',
}

# Разрыв «именуемо|го» на два run'а (шаблоны 1 и 4): заменяем оба run'а одним.
SPLIT = re.compile(
    r'именуемо</w:t></w:r><w:r [^>]*>(?:(?!</w:r>).)*?<w:t>го</w:t></w:r>',
    re.S)

for label, path in FILES.items():
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        data = {n: z.read(n) for n in names}
    xml = data['word/document.xml'].decode('utf-8')
    if label in ('contract1', 'contract4'):
        new_xml, n = SPLIT.subn('{{student_named}}', xml)
    else:
        new_xml, n = re.subn(', именуемого в дальнейшем',
                             '{{student_named}} в дальнейшем', xml)
    print(label, 'replaced:', n)
    data['word/document.xml'] = new_xml.encode('utf-8')
    shutil.copy(path, path + '.bak_named')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
        for name in names:
            z.writestr(name, data[name])
print('done')
