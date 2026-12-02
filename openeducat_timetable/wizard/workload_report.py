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
        """«10 А  2026/2027» -> «10А» (год в ячейке не нужен)."""
        parts = (name or '').split()
        if not parts:
            return ''
        if len(parts) > 1 and not parts[1][:1].isdigit():
            return parts[0] + parts[1]
        return parts[0]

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
        teacher_list = []
        for t in sorted(teachers.values(), key=lambda x: x['name']):
            subjects = []
            for subj in sorted(t['subjects'].values(),
                               key=lambda x: x['name']):
                subjects.append({
                    'name': subj['name'],
                    'cells': {
                        k: '\n'.join(sorted(
                            v, key=lambda l: int(re.match(r'\d+', l).group())))
                        for k, v in subj['cells'].items()
                    },
                })
            teacher_list.append({'name': t['name'], 'subjects': subjects})
        return {
            'start_date': str(self.start_date),
            'end_date': str(self.end_date),
            'days': [{
                'id': d.id,
                'name': d.name,
                'width': widths[d.id],
                'lessons': list(range(1, widths[d.id] + 1)),
            } for d in days],
            'teachers': teacher_list,
        }

    def action_export_xlsx(self):
        self.ensure_one()
        matrix = self._build_matrix()
        output = io.BytesIO()
        wb = xlsxwriter.Workbook(output, {'in_memory': True})
        ws = wb.add_worksheet('Нагрузка')
        # Печать из Excel: A4 альбомно, без сжатия; широкая матрица режется
        # вертикальными разрывами на листы по группам дней, ФИО/предмет
        # и шапка повторяются на каждом листе.
        ws.set_landscape()
        ws.set_paper(9)  # A4
        ws.repeat_rows(0, 1)
        ws.repeat_columns(0, 1)
        ws.freeze_panes(2, 2)
        ws.set_margins(0.3, 0.3, 0.4, 0.4)
        # 85%: шрифт 12 даёт ~10,2pt на печати; 38 строк по 15pt
        # помещаются по высоте A4 альбомно.
        ws.set_print_scale(85)
        ws.set_default_row(15)
        ws.set_row(0, 20)
        ws.set_row(1, 20)
        def fmt(**kw):
            props = {'font_name': 'Times New Roman', 'font_size': 12}
            props.update(kw)
            return wb.add_format(props)

        p_head = dict(bold=True, align='center', valign='vcenter',
                      border=1, bg_color='#E9E5EA', text_wrap=True)
        p_day = dict(bold=True, align='center', valign='vcenter',
                     border=1, bg_color='#D9D2DC')
        p_cell = dict(border=1, align='center', valign='vcenter',
                      text_wrap=True)
        f_head = fmt(**p_head)
        f_day = fmt(**p_day)
        f_label = fmt(border=1, valign='vcenter', text_wrap=True)
        f_teach = fmt(bold=True, border=1, valign='vcenter', text_wrap=True)
        f_cell = fmt(**p_cell)
        # Чередование заливки по дням как в форме завуча: чётные дни серые.
        shade = '#EFEFEF'
        f_head_sh = fmt(**dict(p_head, bg_color=shade))
        f_cell_sh = fmt(**dict(p_cell, bg_color=shade))
        ws.set_column(0, 0, 22)
        ws.set_column(1, 1, 32)
        ws.set_column(2, 2 + sum(d['width'] for d in matrix['days']), 4.5)
        # Оценка ширины в пикселях (символ ~7px). Бюджет с запасом, чтобы
        # Excel/LibreOffice не добавляли свои разрывы посреди недели:
        # два дня на лист, пятница отдельно.
        label_px = (22 * 7 + 5) + (32 * 7 + 5)
        budget = 900
        breaks = []
        used = label_px
        col = 2
        for d in matrix['days']:
            day_px = d['width'] * (4 * 7 + 5)
            if used + day_px > budget and used > label_px:
                breaks.append(col)
                used = label_px
            used += day_px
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
                ws.write(row, 1, subj['name'], f_label)
                col = 2
                tall = len(subj['name']) > 36
                for di, d in enumerate(matrix['days']):
                    for n in d['lessons']:
                        val = subj['cells'].get('%s:%s' % (d['id'], n), '')
                        if '\n' in val:
                            tall = True
                        ws.write(row, col, val,
                                 f_cell_sh if di % 2 else f_cell)
                        col += 1
                if tall:
                    ws.set_row(row, 30)
                row += 1
            if row - 1 > first:
                ws.merge_range(first, 0, row - 1, 0, t['name'], f_teach)
            else:
                ws.write(first, 0, t['name'], f_teach)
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
