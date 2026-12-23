"""Сквозная проверка токена student_named на исправленном шаблоне."""
import io
import re
import zipfile

import odoo
odoo.tools.config.parse_config(['-d', 'test4', '--stop-after-init'])
from odoo.api import Environment  # noqa: E402

SRC = '/var/lib/odoo/filestore/test4/cb/cbc2e8f0e9e592f824ef62eaa6227c6c2e7c9a4b'


class FakeCourse:
    name = '8'


class FakeDetail:
    course_id = FakeCourse()


def make_student_ctx(env, gender):
    from odoo.addons.rost_school_billing.models.doc_engine import _rost_student_ctx

    class S:
        name = 'Хорошавина Юлия Романовна'
        birth_date = None

        @property
        def gender(self):
            return getattr(self, '_g', 'm')

    S._g = gender

    def _get_billing_course_detail(self):
        return FakeDetail()

    S._get_billing_course_detail = _get_billing_course_detail

    return _rost_student_ctx(env['res.partner'], S())


BASE = {
    'contract_number_full': '1', 'contract_year': '2026-2027',
    'contract_date_quoted': 'x', 'company_director_acc': 'X',
    'company_director_basis': 'X', 'parent_name': 'X',
    'parent_named': 'X', 'parent_being': 'X',
    'contract_price_year_fmt': '1', 'contract_price_year_words': '1',
    'contract_main_months_n': '1', 'contract_main_months_word': '1',
    'contract_main_range': '1', 'contract_month_main_fmt': '1',
    'contract_month_main_words': '1', 'contract_summer_months_n': '0',
    'contract_summer_months_word': '0', 'contract_summer_list': '',
    'contract_month_summer_fmt': '', 'contract_month_summer_words': '',
    'contract_summer_range': '', 'contract_month_summer_words': '',
    'doc_date_quoted': '', 'contract_valid_until_quoted': '',
    'parent_short': '', 'parent_passport': '',
}


def main():
    registry = odoo.registry('test4')
    with registry.cursor() as cr:
        env = Environment(cr, odoo.SUPERUSER_ID, {})
        from docxtpl import DocxTemplate
        tpl_bytes = open(SRC, 'rb').read()
        for g in ('f', 'm'):
            doc = DocxTemplate(io.BytesIO(tpl_bytes))
            doc.render({**BASE, **make_student_ctx(env, g)})
            buf = io.BytesIO()
            doc.save(buf)
            text = re.sub(
                r'<[^>]+>', '',
                zipfile.ZipFile(buf).read('word/document.xml').decode('utf-8'))
            i = text.find('класса,')
            print(g, '->', repr(text[i:i + 110]))


main()
