import base64
import io
import re
from datetime import timedelta

import xlsxwriter
from dateutil.relativedelta import relativedelta

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class WorkloadReport(models.TransientModel):
    _name = 'timetable.workload.report'
    _description = 'Матрица нагрузки преподавателей (неделя)'

    # Дефолты обязаны быть lambda: значение без lambda вычисляется ОДИН РАЗ
    # при загрузке модуля и застывает на дне недели старта сервера.
    start_date = fields.Date(
        'Дата начала', required=True,
        default=lambda self: fields.Date.context_today(self)
        - relativedelta(days=fields.Date.context_today(self).weekday()))
    end_date = fields.Date(
        'Дата окончания', required=True,
        default=lambda self: fields.Date.context_today(self)
        - relativedelta(days=fields.Date.context_today(self).weekday())
        + timedelta(days=6))

    @api.constrains('start_date', 'end_date')
    def _check_dates(self):
        for rec in self:
            if rec.end_date < rec.start_date:
                raise ValidationError(
                    _('End Date cannot be before Start Date.'))
            if rec.end_date > rec.start_date + timedelta(days=6):
                raise ValidationError(_('Select date range for a week!'))

    @staticmethod
    def _short_batch(name):
        """«10 А  2026/2027» -> «10» (буква параллели и год не нужны)."""
        parts = (name or '').split()
        if not parts:
            return ''
        return re.sub(r'\D+$', '', parts[0]) or parts[0]

    @staticmethod
    def _short_faculty(name):
        """«Рудик Екатерина Сергеевна» -> «Рудик Е. С.»."""
        parts = (name or '').split()
        if len(parts) < 2:
            return name or ''
        return '%s %s' % (parts[0], ' '.join('%s.' % p[0] for p in parts[1:]))

    def _build_matrix(self):
        """Общая сборка матрицы для PDF и XLSX.

        Строки: учитель -> предмет; колонки: день -> номер урока;
        ячейка: склеенные классы (совмещённые уроки — через запятую).
        Ширина дня = максимальный номер урока этого дня в данных.
        """
        self.ensure_one()
        sessions = self.env['op.session'].search([
            ('timetable_date', '>=', self.start_date),
            ('timetable_date', '<=', self.end_date),
            ('state', '!=', 'cancel'),
        ])
        days = sessions.days_id.sorted('sequence')
        widths = {}
        for s in sessions:
            widths[s.days_id.id] = max(
                widths.get(s.days_id.id, 0), s.lesson_number)
        teachers = {}
        for s in sessions:
            t = teachers.setdefault(s.faculty_id.id, {
                'name': self._short_faculty(s.faculty_id.name),
                'subjects': {},
            })
            subj = t['subjects'].setdefault(s.subject_id.id, {
                'name': s.subject_id.name,
                'cells': {},
            })
            key = '%s:%s' % (s.days_id.id, s.lesson_number)
            subj['cells'].setdefault(key, set()).add(
                self._short_batch(s.batch_id.name))
        # Порядок учителей — по типу предмета: sequence первого заявленного
        # предмета из карточки преподавателя (m2m читается по _order
        # op.subject = sequence, name, т.е. «первый предмет в карточке»).
        # Внутри одного типа — по алфавиту; без заявленных предметов
        # учитель уходит в конец списка.
        for faculty in self.env['op.faculty'].browse(teachers.keys()):
            subjects = faculty.faculty_subject_ids
            teachers[faculty.id]['seq'] = (
                subjects[0].sequence if subjects else 9999)
        teacher_list = []
        # Высоты строк по факту рендера wkhtmltopdf (замер по сетке PNG,
        # 100 dpi): строка = 0.65 + 4.95 мм * на число строк текста.
        # Название предмета переносится в колонке 60 мм (~30 символов на
        # строку при 9.5pt); совмещённые классы дают строки через \n.
        total_h = 11.2  # две строки шапки
        for t in sorted(teachers.values(),
                        key=lambda x: (x['seq'], x['name'])):
            subjects = []
            for subj in sorted(t['subjects'].values(),
                               key=lambda x: x['name']):
                cells = {
                    k: '\n'.join(sorted(
                        v, key=lambda l: int(re.match(r'\d+', l).group())))
                    for k, v in subj['cells'].items()
                }
                lines = max(
                    (len(subj['name']) + 29) // 30,
                    max(v.count('\n') + 1 for v in cells.values()),
                    1)
                total_h += 0.65 + 4.95 * lines
                subjects.append({
                    'name': subj['name'],
                    'lines': lines,
                    'cells': cells,
                })
            teacher_list.append({'name': t['name'], 'subjects': subjects})
        # Дни делим на 2 страницы: лист 1 несёт колонки ФИО + Предмет
        # (100 мм), поэтому вмещает мало уроковых колонок; лист 2 — все
        # остальные дни во всю ширину без подписей. Высоты строк на обоих
        # листах считаются из одних данных, поэтому строки совпадают.
        day_list = [{
            'id': d.id,
            'name': d.name,
            'width': widths[d.id],
            'lessons': list(range(1, widths[d.id] + 1)),
        } for d in days]
        pages, page = [], []
        budget = 14  # лист с подписями: 194.8 - 100 мм на ФИО/Предмет
        for d in day_list:
            cols = sum(x['width'] for x in page) + d['width']
            if page and cols > budget:
                pages.append({'days': page, 'labels': True})
                page, budget = [], 27  # остальные листы — на всю ширину
                # (94.8 мм / 3.5 мм на колонку ≈ 27 колонок)
            page.append(d)
        if page:
            pages.append({'days': page, 'labels': bool(pages) is False})
        for page in pages:
            # Таблица без явной ширины = сумма колонок. Колонки с классами
            # сужаем до шага 0.1 мм, чтобы сумма влезла в печатную область
            # (body в PDF даёт ~4 мм индента: доступно ~190.7 мм).
            free = 190.0 - (100.0 if page['labels'] else 0.0)
            page['colw'] = int(
                free / sum(x['width'] for x in page['days']) * 10) / 10
        return {
            'start_date': str(self.start_date),
            'end_date': str(self.end_date),
            'days': day_list,
            'pages': pages,
            'teachers': teacher_list,
            'total_h': total_h,
        }

    def action_export_xlsx(self):
        self.ensure_one()
        matrix = self._build_matrix()
        output = io.BytesIO()
        wb = xlsxwriter.Workbook(output, {'in_memory': True})
        ws = wb.add_worksheet('Нагрузка')
        # Печать из Excel: A4 портретно (как PDF), масштаб 79% (шрифт 12
        # даёт ~9,5pt на печати). Лист 1 — ФИО + Предмет + Пн–Вт, лист 2 —
        # Ср–Пт; разрывы заданы ниже по границам дней.
        ws.set_paper(9)  # A4
        ws.repeat_rows(0, 1)
        ws.freeze_panes(2, 2)
        ws.set_margins(0.3, 0.3, 0.4, 0.4)
        ws.set_print_scale(79)
        ws.set_default_row(20)  # 5.6мм печати при 79% — как строка PDF
        ws.set_row(0, 20)
        ws.set_row(1, 20)
        def fmt(**kw):
            props = {'font_name': 'Times New Roman', 'font_size': 12}
            props.update(kw)
            return wb.add_format(props)

        grid = '#A6A6A6'
        p_head = dict(bold=True, align='center', valign='vcenter',
                      border=1, border_color=grid, bg_color='#E9E5EA',
                      text_wrap=True)
        p_day = dict(bold=True, align='center', valign='vcenter',
                     border=1, border_color=grid, bg_color='#D9D2DC')
        p_cell = dict(border=1, border_color=grid, align='center',
                      valign='vcenter', text_wrap=True)
        f_head = fmt(**p_head)
        f_day = fmt(**p_day)
        f_label = fmt(border=1, border_color=grid, valign='vcenter',
                      text_wrap=True)
        f_teach = fmt(bold=True, border=1, border_color=grid,
                      valign='vcenter', text_wrap=True)
        f_cell = fmt(**p_cell)
        # Чередование заливки по дням как в форме завуча: чётные дни серые.
        # Блоки учителей разделяются тонкой (thin ~1pt) чёрной верхней
        # границей на фоне светлой сетки.
        shade = '#EFEFEF'
        f_head_sh = fmt(**dict(p_head, bg_color=shade))
        f_cell_sh = fmt(**dict(p_cell, bg_color=shade))
        f_label_t = fmt(border=1, border_color=grid, top=1,
                        top_color='#000000', valign='vcenter',
                        text_wrap=True)
        f_teach_t = fmt(bold=True, border=1, border_color=grid, top=1,
                        top_color='#000000', valign='vcenter',
                        text_wrap=True)
        f_cell_t = fmt(**dict(p_cell, top=1, top_color='#000000'))
        f_cell_sh_t = fmt(**dict(p_cell, bg_color=shade, top=1,
                                 top_color='#000000'))
        ws.set_column(0, 0, 16)
        ws.set_column(1, 1, 31)
        ws.set_column(2, 2 + sum(d['width'] for d in matrix['days']), 3.5)
        # Разрывы страниц по ширине — заданы явно, чтобы Excel/LibreOffice
        # не вставили свои разрезы посреди дня. Калибровано рендером
        # LibreOffice (портрет, 79%): ФИО (16 ед.) = 117px, Предмет
        # (31 ед.) = 222px; с ними лист 1 вмещает Пн+Вт (14 колонок),
        # лист 2 = Ср–Пт без меток. Раскладка как в PDF.
        budget = 770
        labels_px = 117 + 222
        page_px = labels_px
        breaks = []
        col = 2
        for i, d in enumerate(matrix['days']):
            w = d['width'] * 29.5
            if page_px + w > budget and i > 0:
                breaks.append(col)
                page_px = 0  # метки-колонки только на первом листе
            page_px += w
            col += d['width']
        ws.set_v_pagebreaks(breaks)
        ws.merge_range(0, 0, 1, 1, 'ФИО / Предмет', f_head)
        col = 2
        for di, d in enumerate(matrix['days']):
            ws.merge_range(0, col, 0, col + d['width'] - 1, d['name'], f_day)
            for i, n in enumerate(d['lessons']):
                ws.write(1, col + i, n, f_head_sh if di % 2 else f_head)
            col += d['width']
        row = 2
        for t in matrix['teachers']:
            first = row
            for subj in t['subjects']:
                top = row == first
                ws.write(row, 1, subj['name'],
                         f_label_t if top else f_label)
                col = 2
                # Число строк текста: перенос названия предмета (при 31 ед.
                # ~30 символов в строке) или совмещённые классы через \n.
                lines_x = max(
                    (len(subj['name']) + 29) // 30,
                    max((v.count('\n') + 1 for v in subj['cells'].values()),
                        default=1),
                )
                for di, d in enumerate(matrix['days']):
                    for n in d['lessons']:
                        val = subj['cells'].get('%s:%s' % (d['id'], n), '')
                        if top:
                            f = f_cell_sh_t if di % 2 else f_cell_t
                        else:
                            f = f_cell_sh if di % 2 else f_cell
                        ws.write(row, col, val, f)
                        col += 1
                # Высота строки как в PDF: (0.65 + 4.95*lines) мм печати,
                # перевод в pt файла: /0.79 (масштаб) /0.3528 (мм→pt).
                ws.set_row(row, round((0.65 + 4.95 * max(lines_x, 1)) / 0.79 / 0.3528))
                row += 1
            if row - 1 > first:
                ws.merge_range(first, 0, row - 1, 0, t['name'], f_teach_t)
            else:
                ws.write(first, 0, t['name'], f_teach_t)
        wb.close()
        att = self.env['ir.attachment'].create({
            'name': 'Нагрузка_%s_%s.xlsx' % (
                matrix['start_date'], matrix['end_date']),
            'type': 'binary',
            'datas': base64.b64encode(output.getvalue()),
            'res_model': self._name,
            'res_id': self.id,
        })
        return {
            'type': 'ir.actions.act_url',
            'url': '/web/content/%d?download=true' % att.id,
            'target': 'self',
        }
