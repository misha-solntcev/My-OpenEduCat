"""Смоук-тесты op.session (ROST, 2026-09).

Прежний tests/test_timetable.py (2016, апстрим OpenEduCat) вызывал
методы, которых у модели давно нет (_compute_day, _compute_batch_users,
_check_date_time, onchange_course, notify_user, get_subject,
get_import_templates) и создавал wizard с удалённым course_id —
любой прогон тестов падал с AttributeError. Удалён, вместо него —

проверки актуального контракта модели:
- state machine кнопок (lecture_*);
- гейт пересчёта conflict-флагов: write({'state': ...}) НЕ пересчитывает
  соседей, изменение геометрии/отмена — пересчитывает (кейс Ермаковой);
- день недели и учебный год проставляются compute'ами.
"""
from odoo import fields
from odoo.tests import common
from odoo.exceptions import UserError
from unittest import mock


class TestSessionSmoke(common.TransactionCase):

    def _make_session(self, **over):
        Timing = self.env['op.timing']
        timing = Timing.search([], limit=1)
        vals = {
            'timing_id': timing.id,
            'start_datetime': '2026-09-14 06:00:00',
            'end_datetime': '2026-09-14 06:40:00',
            'faculty_id': self.env['op.faculty'].search([], limit=1).id,
            'batch_id': self.env['op.batch'].search([], limit=1).id,
            'subject_id': self.env['op.subject'].search([], limit=1).id,
            'course_id': self.env['op.course'].search([], limit=1).id,
        }
        vals.update(over)
        return self.env['op.session'].create(vals)

    def test_state_machine(self):
        s = self._make_session()
        s.lecture_confirm()
        self.assertEqual(s.state, 'confirm')
        s.lecture_start()
        self.assertEqual(s.state, 'start')
        s.lecture_done()
        self.assertEqual(s.state, 'done')
        s.lecture_edit()
        self.assertEqual(s.state, 'start')
        s.lecture_cancel()
        self.assertEqual(s.state, 'cancel')
        s.lecture_draft()
        self.assertEqual(s.state, 'draft')

    def test_day_and_year_computed(self):
        s = self._make_session()  # 2026-09-14 = понедельник
        self.assertEqual(s.timetable_date.strftime('%A').lower(), 'monday')
        self.assertTrue(s.days_id)
        # учебный год: сентябрь попадает в год 2026/2027 (тестовая БД
        # может иметь любой конкретный год — проверяем сам факт заполнения)
        self.assertTrue(s.academic_year_id)

    def test_state_write_skips_neighbor_recompute(self):
        """Гейт: state-переходы не запускают пересчёт флагов соседей."""
        s = self._make_session()
        called = []

        def _fake_recompute(recset):
            called.append(1)

        s.lecture_confirm()
        self.assertEqual(s.state, 'confirm')
        # прямой контракт: write state не меняет геометрию — соседи
        # не пересчитываются (функция не вызывается вообще).
        # Патчим через mock.patch.object: детектор «утёкших» атрибутов
        # классов (odoo.tests.common) считает прямое присваивание
        # env_session.<attr> = ... утечкой, даже с восстановлением в finally.
        env_session = type(s)
        with mock.patch.object(env_session, '_recompute_conflict_flags',
                               _fake_recompute):
            s.write({'state': 'start'})
            self.assertEqual(called, [], 'state write must skip recompute')
            # геометрия — должна вызвать (auto_reset добавляет второй
            # вызов: основной + после сброса conflict_override)
            s.write({'timetable_date': '2026-09-15'})
            self.assertEqual(len(called), 2,
                             'geometry write must recompute (2x with auto_reset)')

    def test_unlink_overlapping_pair(self):
        """Пакетное удаление пересекающихся уроков («Английский А/Б» на
        одном звонке): pre_neighbors не должны включать сами удаляемые
        записи — иначе после unlink пересчёт флагов падал MissingError
        («Запись не существует»), откатывая удаление целиком."""
        s1 = self._make_session(
            start_datetime='2026-09-14 06:00:00',
            end_datetime='2026-09-14 06:40:00')
        s2 = self._make_session(
            start_datetime='2026-09-14 06:00:00',
            end_datetime='2026-09-14 06:40:00')
        (s1 + s2).unlink()
        self.assertFalse(self.env['op.session'].search_count(
            [('id', 'in', [s1.id, s2.id])]))

    def test_bad_time_raises(self):
        # start >= end отсекается раньше: пишем время ОТНОСИТЕЛЬНО
        # существующего, гарантируя end < start после сдвига на сутки.
        s = self._make_session()
        # отменённый урок не участвует в conflict-проверках, но
        # проверку порядка времени проходит первой же — двигаем в cancel
        # нельзя (skip), поэтому просто создаем новую запись с плохим временем
        with self.assertRaises(UserError):
            self._make_session(
                start_datetime='2026-10-01 07:00:00',
                end_datetime='2026-10-01 06:00:00',
                timing_id=False)


class TestParentSessionAccess(common.TransactionCase):
    """Родитель видит расписание класса своего ребёнка (LIN-20).

    Регресс: правило «Student Session rule» сужало чтение op.session
    ветками user.user_line / session.user_ids. У родителя user.user_line
    пуст, а session.user_ids — stored compute, рассчитанный до выдачи
    ребёнку учётной записи. Родитель не видел ни одной сессии.
    """

    def setUp(self):
        super().setUp()
        self.env = self.env(context={'lang': 'en_US'})
        year = self.env['op.academic.year'].create({
            'name': '2026/2027 (test parent access)',
            'start_date': '2026-09-01', 'end_date': '2027-06-30'})
        course = self.env['op.course'].create({
            'name': 'Test course parent access', 'code': 'TPA'})
        self.batch = self.env['op.batch'].create({
            'name': 'Test class parent access', 'code': 'TPAB',
            'start_date': '2026-09-01', 'end_date': '2027-06-30',
            'course_id': course.id})
        timing = self.env['op.timing'].create({
            'name': 'Test slot parent access', 'lesson_hour': 8,
            'lesson_minute': 30, 'duration': 40, 'sequence': 999})
        faculty = self.env['op.faculty'].create({
            'name': 'Teacher parent access', 'first_name': 'T',
            'last_name': 'Teacher'})
        subject = self.env['op.subject'].create({
            'name': 'Subject parent access', 'code': 'TPAS'})
        self.session = self.env['op.session'].create({
            'timing_id': timing.id,
            'start_datetime': '2026-12-07 06:00:00',
            'end_datetime': '2026-12-07 06:40:00',
            'faculty_id': faculty.id,
            'batch_id': self.batch.id,
            'subject_id': subject.id,
            'course_id': course.id,
        })

        student_group = self.env.ref('openeducat_core.group_op_students')
        parent_user = self.env['res.users'].create({
            'name': 'Parent of child',
            'login': 'parent_of_child@example.org',
            'groups_id': [(6, 0, [student_group.id])],
        })
        child_user = self.env['res.users'].create({
            'name': 'Child student',
            'login': 'child_student@example.org',
            'groups_id': [(6, 0, [student_group.id])],
        })
        self.parent_user = parent_user
        child_user.child_ids = [(6, 0, parent_user.ids)]
        parent_user.child_ids = [(6, 0, child_user.ids)]

        child = self.env['op.student'].create({
            'name': 'Child student record',
            'first_name': 'Child',
            'last_name': 'Student',
            'user_id': child_user.id,
            'gender': 'm',
        })
        self.env['op.student.course'].create({
            'student_id': child.id,
            'course_id': course.id,
            'batch_id': self.batch.id,
            'academic_years_id': year.id,
            'state': 'running',
        })

    def test_parent_sees_child_class_sessions(self):
        Session = self.env['op.session']
        visible = Session.with_user(self.parent_user).search([
            ('id', '=', self.session.id)])
        self.assertTrue(
            visible,
            'родитель должен видеть уроки класса своего ребёнка (LIN-20)')

    def test_parent_does_not_see_other_class_sessions(self):
        other_course = self.env['op.course'].create({
            'name': 'Other course parent access', 'code': 'TPO'})
        other_batch = self.env['op.batch'].create({
            'name': 'Other class parent access', 'code': 'TPOB',
            'start_date': '2026-09-01', 'end_date': '2027-06-30',
            'course_id': other_course.id})
        other = self.env['op.session'].create({
            'timing_id': self.session.timing_id.id,
            'start_datetime': '2026-12-07 07:00:00',
            'end_datetime': '2026-12-07 07:40:00',
            'faculty_id': self.session.faculty_id.id,
            'batch_id': other_batch.id,
            'subject_id': self.session.subject_id.id,
            'course_id': other_course.id,
        })
        visible = self.env['op.session'].with_user(self.parent_user).search([
            ('id', '=', other.id)])
        self.assertFalse(
            visible,
            'родитель не должен видеть уроки чужого класса')


class TestImportLastWeek(common.TransactionCase):
    """Импорт в мастере «Создать расписание» (action_import_last_week).

    Параллельные уроки («Английский А»/«Английский Б» на одном звонке)
    должны попадать в таблицу мастера ОТДЕЛЬНЫМИ строками; отсекаются
    только полные дубли (тот же предмет и учитель в том же слоте —
    повтор в неделях периода импорта). Раньше ключ дедупликации был
    (день, слот) и второй урок пары молча терялся.
    """

    WEEK1_MONDAY = '2026-11-16'   # понедельник
    WEEK2_MONDAY = '2026-11-23'   # понедельник следующей недели

    def setUp(self):
        super().setUp()
        self.timing = self.env['op.timing'].create({
            'name': 'Тест слот', 'lesson_hour': 8, 'lesson_minute': 30,
            'duration': 40, 'sequence': 999})
        course = self.env['op.course'].create({
            'name': 'Тест курс импорта', 'code': 'TIMP'})
        self.batch = self.env['op.batch'].create({
            'name': 'Тест класс импорта', 'code': 'TIMP',
            'start_date': '2026-09-01', 'end_date': '2027-06-30',
            'course_id': course.id})
        self.subject_a = self.env['op.subject'].create({
            'name': 'Английский язык А (тест)', 'code': 'TIMPA'})
        self.subject_b = self.env['op.subject'].create({
            'name': 'Английский язык Б (тест)', 'code': 'TIMPB'})
        self.fac_a = self.env['op.faculty'].create({
            'name': 'Учитель А', 'first_name': 'А', 'last_name': 'Учитель'})
        self.fac_b = self.env['op.faculty'].create({
            'name': 'Учитель Б', 'first_name': 'Б', 'last_name': 'Учитель'})

    def _make_session(self, subject, faculty, date):
        """Урок в понедельник на тестовый слот (время — середина дня UTC,
        чтобы timetable_date совпал с датой при любом часовом поясе)."""
        return self.env['op.session'].create({
            'timing_id': self.timing.id,
            'start_datetime': date + ' 06:00:00',
            'end_datetime': date + ' 06:40:00',
            'faculty_id': faculty.id,
            'batch_id': self.batch.id,
            'subject_id': subject.id,
            'course_id': self.batch.course_id.id,
        })

    def _make_wizard(self):
        return self.env['generate.time.table'].create({
            'batch_id': self.batch.id,
            'source_batch_id': self.batch.id,
            'import_start_date': self.WEEK1_MONDAY,
            'import_end_date': self.WEEK1_MONDAY,
            'start_date': '2026-12-07',
            'end_date': '2026-12-13',
        })

    def _make_pair(self, date):
        self._make_session(self.subject_a, self.fac_a, date)
        self._make_session(self.subject_b, self.fac_b, date)

    def test_parallel_lessons_imported(self):
        """Два урока на одном звонке импортируются двумя строками."""
        self._make_pair(self.WEEK1_MONDAY)
        wizard = self._make_wizard()
        res = wizard.action_import_last_week()

        lines = wizard.time_table_lines
        self.assertEqual(len(lines), 2,
                         'оба параллельных урока должны попасть в таблицу')
        self.assertEqual({l.subject_id for l in lines},
                         {self.subject_a, self.subject_b})
        # обе строки на одном (день, слот)
        self.assertEqual(len({(l.day, l.timing_id.id) for l in lines}), 1)
        # тост — успех без пропусков; упомянут параллельный слот
        self.assertEqual(res['tag'], 'display_notification')
        self.assertEqual(res['params']['type'], 'success')
        self.assertIn('Слотов с параллельными уроками: 1',
                      res['params']['message'])
        # next переоткрывает мастера с этой же записью; views обязателен —
        # клиентские действия не проходят серверный generate_views
        self.assertEqual(res['params']['next']['res_id'], wizard.id)
        self.assertEqual(res['params']['next']['views'], [[False, 'form']])

    def test_full_duplicates_skipped_with_warning(self):
        """Полные дубли (та же пара предмет+учитель в том же слоте второй
        недели) отсекаются, тост — warning с их числом."""
        self._make_pair(self.WEEK1_MONDAY)
        self._make_pair(self.WEEK2_MONDAY)
        wizard = self._make_wizard()
        wizard.import_end_date = self.WEEK2_MONDAY
        res = wizard.action_import_last_week()

        self.assertEqual(len(wizard.time_table_lines), 2)
        self.assertEqual(res['params']['type'], 'warning')
        self.assertIn('Пропущено полных дублей: 2', res['params']['message'])

    def test_confirm_warns_about_parallel_conflicts(self):
        """Пара из импорта на ПУСТОЙ период генерации: stat_parallel > 0 и
        has_soft_conflicts=True — иначе шаг подтверждения молчит, галочка
        «Утвердить конфликты автоматически» не показывается и вся пара
        создаётся красной (предыстория: «Английский А/Б» приходилось
        утверждать вручную)."""
        self._make_pair(self.WEEK1_MONDAY)
        wizard = self._make_wizard()
        wizard.action_import_last_week()

        action = wizard.act_gen_time_table()
        confirm = self.env['generate.time.table.confirm'].browse(
            action['res_id'])
        self.assertEqual(confirm.stat_new, 2)
        self.assertFalse(confirm.stat_existing)
        self.assertFalse(confirm.stat_overlap)
        self.assertEqual(confirm.stat_parallel, 2)
        self.assertTrue(confirm.has_soft_conflicts)
        # единый список совпадений: раздел параллелей с обоими предметами
        self.assertIn('Параллельные уроки в одном слоте', confirm.conflicts_html)
        self.assertIn('Английский язык А (тест) ↔ Английский язык Б (тест)',
                      confirm.conflicts_html)

    def test_reimport_keeps_parallel_toggle_in_overlap_mode(self):
        """Повторный импорт того же расписания: режим overlap (совпадающие
        заменяются), но галочка автоутверждения должна остаться видимой —
        пары «А/Б» конфликтуют внутри генерации в ЛЮБОМ режиме
        (has_parallel_conflicts)."""
        self._make_pair(self.WEEK1_MONDAY)
        wizard = self._make_wizard()
        wizard.action_import_last_week()
        # период генерации = период с уже существующей парой
        wizard.start_date = self.WEEK1_MONDAY
        wizard.end_date = '2026-11-22'
        action = wizard.act_gen_time_table()
        confirm = self.env['generate.time.table.confirm'].browse(
            action['res_id'])
        self.assertEqual(confirm.mode, 'overlap')
        self.assertEqual(confirm.stat_overlap, 2)
        self.assertEqual(confirm.stat_parallel, 2)
        self.assertTrue(confirm.has_soft_conflicts)
        self.assertTrue(confirm.has_parallel_conflicts)

    def test_faculty_joint_lesson_auto_approve(self):
        """Физра «два класса вместе»: один учитель ведёт физру у двух
        классов на одном звонке. Учительское пересечение с ДРУГИМ классом:
        без галочки — красная; с auto_approve_faculty — утверждена, причём
        и карточка чужого класса (иначе пара наполовину красная). Список
        пар в диалоге не пуст, stat_faculty посчитан."""
        subj_pe = self.env['op.subject'].create({
            'name': 'Физкультура (тест)', 'code': 'TPE'})
        fac_pe = self.env['op.faculty'].create({
            'name': 'Учитель физры', 'first_name': 'Ф',
            'last_name': 'Физрук'})
        batch2 = self.env['op.batch'].create({
            'name': 'Тест класс 2 импорта', 'code': 'TIMP2',
            'start_date': '2026-09-01', 'end_date': '2027-06-30',
            'course_id': self.batch.course_id.id})
        # физра в ЧУЖОМ классе: время строго из синхронизатора, чтобы
        # интервалы гарантированно совпали с созданными мастером
        sync = self.env['generate.time.table']._sync_time_values(
            date_val=fields.Date.to_date(self.WEEK1_MONDAY),
            timing_id=self.timing.id)
        self.env['op.session'].create({
            'timing_id': self.timing.id,
            'start_datetime': sync['start_datetime'],
            'end_datetime': sync['end_datetime'],
            'faculty_id': fac_pe.id,
            'batch_id': batch2.id,
            'subject_id': subj_pe.id,
            'course_id': self.batch.course_id.id,
        })

        wizard = self._make_wizard()
        wizard.source_batch_id = batch2
        # период генерации = неделя фикстуры, иначе урок встанет на другую
        # дату и учительского пересечения не будет
        wizard.start_date = self.WEEK1_MONDAY
        wizard.end_date = '2026-11-22'
        wizard.action_import_last_week()
        action = wizard.act_gen_time_table()
        confirm = self.env['generate.time.table.confirm'].browse(
            action['res_id'])
        self.assertEqual(confirm.stat_faculty, 1)
        self.assertTrue(confirm.conflicts_html)
        self.assertIn('Физкультура', confirm.conflicts_html)
        self.assertIn('Учительские пересечения', confirm.conflicts_html)

        # без галочки учителей — красная
        confirm.action_apply()
        new_pe = self.env['op.session'].search([
            ('batch_id', '=', self.batch.id), ('subject_id', '=', subj_pe.id)])
        self.assertEqual(len(new_pe), 1)
        self.assertTrue(new_pe.has_conflict)
        self.assertFalse(new_pe.conflict_override)

        # повторная генерация с галочкой — обе карточки утверждены
        wizard2 = self._make_wizard()
        wizard2.source_batch_id = batch2
        wizard2.start_date = self.WEEK1_MONDAY
        wizard2.end_date = '2026-11-22'
        wizard2.action_import_last_week()
        action2 = wizard2.act_gen_time_table()
        confirm2 = self.env['generate.time.table.confirm'].browse(
            action2['res_id'])
        confirm2.auto_approve_faculty = True
        confirm2.action_apply()
        pe_all = self.env['op.session'].search([
            ('subject_id', '=', subj_pe.id),
            ('timing_id', '=', self.timing.id)])
        self.assertEqual(len(pe_all), 2)
        self.assertTrue(all(s.conflict_override for s in pe_all),
                        'обе карточки пары должны быть утверждены')
        self.assertFalse(
            any(s.has_conflict and not s.conflict_override for s in pe_all))

