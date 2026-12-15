# -*- coding: utf-8 -*-
import secrets
import re
import base64
import os
import datetime
from datetime import timedelta, time as dt_time
from odoo import http
from odoo.http import request
from odoo import fields, tools
import logging
from odoo.exceptions import AccessDenied
from markupsafe import Markup
from .session_middleware import restore_session_if_needed

# Школа работает в Europe/Moscow (UTC+3): тайминги уроков и «сейчас»
# считаем в школьной зоне, а не по UTC сервера / зоне пользователя.
SCHOOL_TZ = 'Europe/Moscow'


def _school_now():
    """Текущий момент naive-datetime в школьной зоне (Europe/Moscow)."""
    return fields.Datetime.context_timestamp(
        request.env.user.with_context(tz=SCHOOL_TZ),
        fields.Datetime.now(),
    ).replace(tzinfo=None)

_logger = logging.getLogger(__name__)

# Ключ сессии для нашего стабильного CSRF-токена (без o<timestamp>, в отличие
# от session['csrf_token'] Odoo). Токен создаётся лениво и не меняется в рамках
# сессии -> детерминированное сравнение на POST (без хрупкости time-suffixed
# формата Odoo, который ломался при разнице времени рендера и отправки).
CSRF_SESSION_KEY = 'spa_csrf_token'

# Текст-заглушка, когда ДЗ = только фото (учитель не писал описание).
# Живёт в имени и описании задания. Такая же константа есть в
# rost_lesson_homework/models/attendance_sheet.py: модули НЕ зависят друг
# от друга, импортировать нельзя — при правке меняй оба места.
PHOTO_HW_PLACEHOLDER = 'Домашнее задание (фото)'

# Trusted device cookie name (совпадает с auth_totp)
TRUSTED_DEVICE_COOKIE = 'td_id'
TRUSTED_DEVICE_AGE = 90 * 86400  # 90 days

# Веб-версии MAX (web.max.ru) и Telegram (web.telegram.org) открывают миниапп
# в iframe. Odoo по умолчанию не пускает чужие домены. X-Frame-Options не
# используем вовсе: ALLOW-FROM удалён из стандартов и игнорируется
# браузерами, а SAMEORIGIN запрещал бы встраивание — всю работу делает
# CSP frame-ancestors (приоритетнее XFO в современных браузерах).
MAX_FRAME_HEADERS = {
    'Content-Security-Policy': (
        'frame-ancestors https://*.max.ru https://web.telegram.org '
        'https://telegram.org https://*.telegram.org'
    ),
}


def _spa_response(template, **ctx):
    """Рендер SPA-страницы с заголовками, разрешающими iframe из MAX.

    no-cache обязателен: Telegram WebView кеширует HTML, и без этого
    заголовка показывает старую страницу со старой ссылкой на бандл
    (в MAX «сброс кэша» есть, в Telegram — нет).
    """
    # Версия бандла = mtime index.js: при каждом деплое URL меняется,
    # кеш WebView инвалидируется сам, ручные ?v=N не нужны.
    bundle = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'static', 'src', 'bundle', 'index.js')
    try:
        ctx['bundle_v'] = int(os.path.getmtime(bundle))
    except OSError:
        ctx['bundle_v'] = 0
    response = request.render(template, ctx)
    response.headers.update(MAX_FRAME_HEADERS)
    response.headers['Cache-Control'] = 'no-cache'
    return response


def _get_spa_csrf_token():
    """Стабильный CSRF-токен SPA, хранящийся в сессии под нашим ключом."""
    token = request.session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_hex(32)  # 256-bit случайный secret
        request.session[CSRF_SESSION_KEY] = token
    return token


def _check_spa_csrf():
    """Ручная валидация CSRF для JSON POST (системный валидатор Odoo для
    http-роутов ищет токен только в query/form-data, а фронт шлёт его в
    заголовке X-CSRF-Token). Сравниваем с нашим стабильным токеном SPA.

    Возвращает Response (400) при несовпадении, иначе None.
    """
    csrf_token = request.httprequest.headers.get('X-CSRF-Token')
    session_token = request.session.get(CSRF_SESSION_KEY)
    if not session_token or not csrf_token or csrf_token != session_token:
        return request.make_json_response({"error": "CSRF validation failed"}, status=400)
    return None


def _check_trusted_device(user):
    """Проверяет, является ли текущее устройство доверенным для пользователя с 2FA."""
    if not user.totp_enabled:
        return True
    key = request.cookies.get(TRUSTED_DEVICE_COOKIE)
    if not key:
        return False
    return request.env['auth_totp.device']._check_credentials_for_uid(
        scope="browser", key=key, uid=user.id
    )


def _generate_trusted_device_cookie(response, user):
    """Генерирует и устанавливает cookie доверенного устройства."""
    from datetime import datetime, timedelta
    name = f"{request.httprequest.user_agent.browser.capitalize()} on {request.httprequest.user_agent.platform.capitalize()}"
    if request.geoip.city.name:
        name += f" ({request.geoip.city.name}, {request.geoip.country_name})"

    key = request.env['auth_totp.device'].sudo()._generate(
        "browser",
        name,
        datetime.now() + timedelta(seconds=TRUSTED_DEVICE_AGE)
    )
    response.set_cookie(
        key=TRUSTED_DEVICE_COOKIE,
        value=key,
        max_age=TRUSTED_DEVICE_AGE,
        httponly=True,
        samesite='Lax'
    )
    return key


def _get_user_students(user):
    """Определить роль пользователя и список "его" учеников (op.student).

    Возвращает (role, students):
      role: 'admin' | 'teacher' | 'student' | 'parent' | 'guest'
      students: recordset op.student, чьи данные видит юзер:
        - teacher/admin -> пустой recordset (видят всё, ограничений по ученикам нет)
        - student       -> сам ученик
        - parent        -> дети (op.parent.student_ids)
    """
    if user.has_group('base.group_system'):
        return 'admin', request.env['op.student'].browse()
    faculty = request.env['op.faculty'].sudo().search([
        ('partner_id', '=', user.partner_id.id)
    ], limit=1)
    if faculty:
        return 'teacher', request.env['op.student'].browse()
    student = request.env['op.student'].sudo().search([
        ('partner_id', '=', user.partner_id.id)
    ], limit=1)
    if student:
        return 'student', student
    parent = request.env['op.parent'].sudo().search([
        ('partner_id', '=', user.partner_id.id)
    ], limit=1)
    if parent:
        return 'parent', parent.student_ids
    return 'guest', request.env['op.student'].browse()


def _get_user_children(user):
    """Дети юзера (op.student) — для родителя И для учителя-родителя.

    Источник тот же, что в правиле «свои дети» rost_school_access
    (op_security.xml: «свои дети» = student.user_id in user.child_ids):
    op.parent(partner_id=user.partner_id).student_ids, fallback — юзеры детей
    в user.child_ids (родительскую связь заводит openeducat_parent).
    Роль не важна: учитель-родитель получает своих детей тем же путём.
    """
    parent = request.env['op.parent'].sudo().search([
        ('partner_id', '=', user.partner_id.id)
    ], limit=1)
    children = parent.student_ids if parent \
        else request.env['op.student'].browse()
    if not children:
        children = request.env['op.student'].sudo().search([
            ('user_id', 'in', user.child_ids.ids), ('active', '=', True)])
    return children.filtered('active')


def _resolve_child(user, child_id):
    """Режим «ребёнок» (переключатель детей): валидация child_id.

    Возвращает (child, err): child — op.student выбранного ребёнка
    (None без параметра), err — готовый Response 403/404. Ребёнок
    обязан быть в детях ЮЗЕРА — иначе чужой ученик получил бы его
    оценки/ДЗ. IDOR-защита по построению.
    """
    if not child_id:
        return None, None
    try:
        child = request.env['op.student'].sudo().browse(
            int(child_id)).exists()
    except (TypeError, ValueError):
        child = request.env['op.student'].browse()
    if not child or child not in _get_user_children(user):
        _logger.warning(
            "Child-mode access violation: user %s (ID %s) requested child_id %s",
            user.login, user.id, child_id)
        return None, request.make_json_response(
            {"error": "Доступно только своим детям"}, status=403)
    return child, None


def _check_lesson_write_access(sheet):
    """Защита от фальсификации оценок: писать может только админ либо
    преподаватель, назначенный вести этот урок. Гость/студент/чужой
    преподаватель получают 403.

    Возвращает Response (403) при отказе, иначе None.
    """
    user = request.env.user
    is_admin = user.has_group('base.group_system')
    if is_admin:
        return None
    faculty = request.env['op.faculty'].sudo().search([
        ('partner_id', '=', user.partner_id.id)
    ], limit=1)
    if not faculty or sheet.faculty_id != faculty:
        _logger.warning(
            "Security write violation: User %s (ID %s) attempted to write grades on unauthorized lesson ID %s",
            user.login, user.id, sheet.id,
        )
        return request.make_json_response(
            {"error": "У вас нет прав для изменения оценок этого урока"}, status=403
        )
    return None


def _clean_hw_files(files):
    """Валидация вложений (base64 в JSON) — общая для сдач, материалов
    задания и материалов урока. Лимиты: 5 файлов, 10 МБ каждый, только
    изображения/pdf. Тело запроса целиком ограничено limiter'ом Odoo;
    10 МБ base64 ~ 13.7 МБ — в лимите по умолчанию.

    Возвращает (clean, None) или (None, Response) с ошибкой.
    """
    if not isinstance(files, list) or len(files) > 5:
        return None, request.make_json_response(
            {"error": "Не более 5 вложений"}, status=400)
    ALLOWED_MIMES = (
        'image/jpeg', 'image/png', 'image/webp',
        'image/heic', 'image/heif', 'application/pdf',
    )
    MAX_SIZE = 10 * 1024 * 1024
    clean = []
    for f in files:
        if not isinstance(f, dict) or not f.get('b64'):
            continue
        mime = (f.get('mimetype') or '').split(';')[0].strip().lower()
        if mime not in ALLOWED_MIMES:
            return None, request.make_json_response(
                {"error": "Только фото (JPEG/PNG/HEIC) или PDF"},
                status=400)
        try:
            raw = base64.b64decode(f['b64'], validate=True)
        except Exception:
            return None, request.make_json_response(
                {"error": "Некорректный файл"}, status=400)
        if len(raw) > MAX_SIZE:
            return None, request.make_json_response(
                {"error": "Файл больше 10 МБ"}, status=400)
        clean.append({
            'filename': (f.get('filename') or 'attachment')[:128],
            'mimetype': mime,
            'b64': f['b64'],
        })
    return clean, None


def _hw_parse_mark(body, key):
    """Разбор оценки ДЗ из body (mark | mark_2). Возвращает (val, err).

    val: float 2-5, 0.0 (сброс при пустом значении) или None (ключ не задан).
    """
    if key not in body:
        return None, None
    mark = body.get(key)
    if mark in (None, ''):
        return 0.0, None
    try:
        mark = float(mark)
    except (TypeError, ValueError):
        return None, "Оценка должна быть числом"
    if mark not in (2, 3, 4, 5):
        return None, "Оценка должна быть 2, 3, 4 или 5"
    return mark, None


# ---------------------------------------------------------------------------
# Чат по сдаче ДЗ
#
# Переписка живёт в штатном mail.thread строки сдачи: message_post() как
# у любого chatter в Odoo, статус-события («Отправлено на проверку») даёт
# сам трекинг state (tracking=True в core-модели). Никакой отдельной
# модели чата — то же решение, что в апстриме OpenEduCat (Chatter на
# op.assignment.sub.line), только с мессенджер-оформлением на фронте.
# ---------------------------------------------------------------------------

_HW_EVENT_TEXT = {
    'draft': 'Сдача создана',
    'submit': 'Отправлено на проверку',
    'change': 'Отправлено на доработку',
    'accept': 'Принято',
    'reject': 'Отклонено',
}


def _hw_post_chat(sub, text, clean_files=None, attachment_ids=None):
    """Сообщение в чат сдачи от текущего пользователя (author_id ставит
    message_post сам, по request.env.user — sudo() его не подменяет).

    clean_files — выход _clean_hw_files; вложения создаются как обычные
    ir.attachment на строке сдачи (без res_field, поэтому в домен
    hw_attachment сдач они не попадают) и вешаются на сообщение.
    attachment_ids — готовые вложения, которые линкуем к сообщению
    (например файлы сдачи при /submit: Chatter на ПК и лента миниаппа
    показывают их превьюшками).
    """
    body = False
    text = (text or '').strip()
    if text:
        # Body у mail.message — html: экранируем и сохраняем переводы строк.
        safe = tools.html_escape(text).replace('\n', Markup('<br/>'))
        body = Markup('<p>%s</p>') % safe
    att_ids = list(attachment_ids or [])
    for f in (clean_files or []):
        att_ids.append(request.env['ir.attachment'].sudo().create({
            'name': f['filename'],
            'res_model': sub._name,
            'res_id': sub.id,
            'mimetype': f['mimetype'],
            'datas': f['b64'],
        }).id)
    if not body and not att_ids:
        return
    # Подписка на сдачу: без неё message_post никого не уведомляет
    # (mail_create_nosubscribe стоял с самого начала), и ученик «не
    # получал» ответ учителя — узнавал, только сам открыв чат
    # (кейс 2026-12-15). Подписываем ученика-владельца и автора задания;
    # автор сообщения приходит сам через message_post.
    followers = sub.sudo().message_follower_ids.mapped('partner_id')
    to_subscribe = sub.student_id.partner_id
    if sub.assignment_id.faculty_id.partner_id:
        to_subscribe |= sub.assignment_id.faculty_id.partner_id
    missing = to_subscribe - followers
    if missing:
        sub.sudo().message_subscribe(partner_ids=missing.ids)
    sub.sudo().message_post(
        body=body,
        message_type='comment',
        subtype_xmlid='mail.mt_comment',
        attachment_ids=att_ids,
    )


def _hw_sub_feed(sub, viewer_student_id):
    """Лента чата сдачи для фронтов.

    viewer_student_id: id op.student текущего юзера-ученика (или None у
    учителя/админа/родителя). side считается относительно смотрящего:
    'out' — свои сообщения, 'in' — собеседник. Так один формат кормит и
    ученика (свои справа), и учителя (ученик слева).

    Коммент-сообщения — чат; notification-сообщения трекинга state —
    системные события. Пока в чате нет ни одного комментария (старые
    сдачи до фичи), ответ ученика и комментарий учителя показываем
    синтезированными сообщениями из полей note/teacher_note — хранить их
    заново не нужно, они уже в строке сдачи.
    """
    env = request.env
    msgs = env['mail.message'].sudo().search_read(
        [('model', '=', sub._name), ('res_id', '=', sub.id)],
        fields=['id', 'date', 'author_id', 'body', 'message_type',
                'attachment_ids'],
        order='date asc, id asc')
    chat = [m for m in msgs if m['message_type'] == 'comment']

    items = []
    if not chat and (sub.note or sub.teacher_note):
        # Легаси-сдачи: отвечаем полем note (ответ ученика при сдаче) и
        # teacher_note. Как только в чате появится настоящее сообщение,
        # ветка выключится сама — синтез только при пустом чате.
        if sub.note:
            items.append({
                'kind': 'msg',
                'side': 'out' if viewer_student_id == sub.student_id.id else 'in',
                'author': 'student',
                'text': sub.note,
                'date': str(sub.submission_date),
                'attachments': [],
                'synthetic': True,
            })
        if sub.teacher_note:
            items.append({
                'kind': 'msg',
                'side': 'in' if viewer_student_id == sub.student_id.id else 'out',
                'author': 'teacher',
                'text': sub.teacher_note,
                'date': str(sub.write_date),
                'attachments': [],
                'synthetic': True,
            })

    for m in chat:
        atts = []
        for att in env['ir.attachment'].sudo().browse(m['attachment_ids']):
            token = env['hw.attachment.token'].sudo().create({
                'attachment_id': att.id})
            atts.append({
                'name': att.name or 'attachment',
                'mimetype': att.mimetype or '',
                'size': att.file_size,
                'url': '/rost_max/hw_att/%s' % token.token,
            })
        author = 'student' if m['author_id'] and \
            m['author_id'][0] == sub.student_id.partner_id.id else 'teacher'
        items.append({
            'kind': 'msg',
            'side': 'out' if author == 'student' and
            viewer_student_id == sub.student_id.id else
            ('in' if author == 'student' else
             ('out' if viewer_student_id != sub.student_id.id else 'in')),
            'author': author,
            'text': tools.html2plaintext(m['body']) if m['body'] else '',
            'date': str(m['date']),
            'attachments': atts,
            'synthetic': False,
        })

    # Системные события — из трекинга state (mail.tracking.value).
    events_by_msg = {}
    if msgs:
        tracking = env['mail.tracking.value'].sudo().search_read(
            [('mail_message_id', 'in', [m['id'] for m in msgs])],
            fields=['mail_message_id', 'field_id', 'new_value_char'])
        field_ids = list({t['field_id'][0] for t in tracking if t['field_id']})
        field_names = {
            f['id']: f['name']
            for f in env['ir.model.fields'].sudo().browse(field_ids)
        } if field_ids else {}
        for t in tracking:
            fname = field_names.get(t['field_id'][0]) if t['field_id'] else None
            if fname == 'state':
                events_by_msg.setdefault(
                    t['mail_message_id'][0], []).append(t['new_value_char'])
    # Лейбл состояния из трекинга — переведённый label selection'а;
    # мапим на ключ и берём свой текст (не зависит от языка БД).
    state_labels = dict(
        env['op.assignment.sub.line']._fields['state'].selection
    ) if 'state' in env['op.assignment.sub.line']._fields else {}
    label_to_key = {label: key for key, label in state_labels.items()}
    seen_events = []
    for m in msgs:
        if m['message_type'] == 'comment':
            continue
        for label in events_by_msg.get(m['id'], []):
            key = label_to_key.get(label)
            text = _HW_EVENT_TEXT.get(key)
            if not text:
                continue
            if seen_events and seen_events[-1][0] == key:
                # Повтор одного события подряд — схлопываем (почти всегда
                # это перезапись одной даты), оставляем последнее время.
                seen_events[-1] = (key, text, str(m['date']))
                continue
            seen_events.append((key, text, str(m['date'])))
    event_items = [{
        'kind': 'event', 'text': text, 'date': date,
    } for _key, text, date in seen_events]

    # Мержим msg+event по дате, сохраняя хронологию.
    feed = sorted(items + event_items, key=lambda i: i['date'] or '')
    return feed


def _hw_sub_access(sub, want_post):
    """Доступ к чату сдачи. Возвращает (Response-ошибка | None, side_view).

    Читают: ученик-владелец, его родитель, автор задания, админ.
    Пишут: ученик-владелец (не родитель), автор задания, админ.
    """
    user = request.env.user
    is_admin = user.has_group('base.group_system')
    role, own_students = _get_user_students(user)
    is_owner = sub.student_id in own_students if role in ('student', 'parent') \
        else False
    faculty = request.env['op.faculty'].sudo().search([
        ('partner_id', '=', user.partner_id.id)], limit=1)
    is_author = bool(faculty) and \
        sub.assignment_id.faculty_id.id == faculty.id
    if not (is_admin or is_owner or is_author):
        return request.make_json_response(
            {"error": "Нет доступа к сдаче"}, status=403), None
    if want_post and role == 'parent':
        return request.make_json_response(
            {"error": "Писать в чат может только ученик"}, status=403), None
    return None, 'student' if is_owner else 'teacher'


class RostMaxTimetableController(http.Controller):
    """Мини-приложение для MAX: расписание занятий"""

    @http.route("/rost_max/login", type="http", auth="public", methods=["GET", "POST"], cors="*", csrf=False)
    def login_page(self, **kw):
        """API: аутентификация. GET возвращает SPA, POST - login"""
        if request.httprequest.method == 'POST':
            try:
                body = request.get_json_data()
            except Exception:
                return request.make_json_response(
                    {"error": "Invalid JSON"}, status=400
                )

            login = body.get('login')
            password = body.get('password')
            remember_me = body.get('remember_me', False)
            # csrf_token валидируется через заголовок X-CSRF-Token в _check_spa_csrf для API роутов
            # здесь для /rost_max/login используем свою проверку если нужно

            if not login or not password:
                return request.make_json_response(
                    {"error": "Email и пароль обязательны"}, status=400
                )

            try:
                credential = {'login': login, 'password': password, 'type': 'password'}
                auth_info = request.session.authenticate(request.db, credential)
                if not auth_info.get('uid'):
                    return request.make_json_response(
                        {"error": "Неверные учетные данные"}, status=400
                    )

                # authenticate() -> finalize() ставит should_rotate=True: Odoo
                # в конце запроса сгенерирует НОВЫЙ sid, и sid, отданный ниже
                # cookie, отданной ниже в JSON/Set-Cookie, умрёт. Гасим
                # ротацию, чтобы session_id в ответе и в X-Session-Id
                # fallback оставался валидным.
                request.session.should_rotate = False

                request.session['is_timetable_user'] = True
                user = request.env['res.users'].browse(auth_info['uid'])
                # with_user: на момент логина env запроса ещё публичный
                # (session.uid был None при старте запроса, authenticate()
                # env не пересобирает), а guard has_group() в Odoo 18 кидает
                # AccessError на browse-записи другого юзера. Свежий логин
                # (мёртвая/истёкшая сессия) падал 500 «Ошибка аутентификации»
                # ПОСЛЕ успешной проверки пароля. with_user(user) подставляет
                # самого юзера в env — guard пропускает. Тот же фикс на
                # TOTP-шаге ниже (login_totp).
                is_admin = user.with_user(user).has_group('base.group_system')

                # Проверяем 2FA
                if user.totp_enabled:
                    # Проверяем доверенное устройство
                    if _check_trusted_device(user):
                        # Устройство доверено — завершаем 2FA без кода.
                        # authenticate() при totp_enabled НЕ авторизует
                        # сессию (uid уходит в pre_uid, см. finalize в
                        # odoo/http.py); без finalize ответ success:true
                        # уходил с пустым session.uid, user/info отвечал
                        # 401 и фронт вечно выбрасывал на форму входа
                        # (прецедент inbox@, 17.11.2026). Набор — как в
                        # login_totp после проверки кода.
                        request.session.finalize(request.env)
                        request.session.should_rotate = False
                        request.session.uid = user.id
                        request.session.pop('pre_uid', None)
                    else:
                        # Нужно 2FA - сохраняем pre_uid и возвращаем challenge
                        request.session.pre_uid = auth_info['uid']
                        return request.make_json_response({
                            "success": False,
                            "require_2fa": True,
                            "two_factor_enabled": True,
                            "user_name": user.name,
                            "is_admin": is_admin,
                        })

                response_data = {
                    "success": True,
                    "user_name": user.name,
                    "is_admin": is_admin,
                    "csrf_token": _get_spa_csrf_token(),
                    # session_id в ответе — fallback для MAX WebView, где cookie
                    # может не сохраниться из-за SameSite/CSP ограничений.
                    # Клиент устанавливает его вручную через document.cookie.
                    "session_id": request.session.sid,
                }

                response = request.make_json_response(response_data)

                # Явно проставляем session_id куку в ответ, чтобы клиент зафиксировал новую сессию.
                # samesite='None' + secure=True обязательны для MAX WebView (cross-site context),
                # иначе cookie не сохраняется при первичной аутентификации через fetch API.
                # secure включаем только для HTTPS (локальная dev-среда работает по HTTP).
                is_secure = request.httprequest.url.startswith('https')
                # Для localhost/HTTP нельзя отправлять SameSite=None без
                # Secure: браузер отвергает такую cookie, поэтому login проходит,
                # но последующий запрос снова получает 401. В HTTPS оставляем
                # None+Secure для cross-site WebView.
                response.set_cookie(
                    'session_id',
                    request.session.sid,
                    max_age=90 * 86400,
                    httponly=True,
                    samesite='None' if is_secure else 'Lax',
                    secure=is_secure
                )

                return response

            except AccessDenied as e:
                if e.args == AccessDenied().args:
                    return request.make_json_response(
                        {"error": "Неверные учетные данные"}, status=400
                    )
                else:
                    return request.make_json_response(
                        {"error": e.args[0]}, status=400
                    )
            except Exception:
                _logger.exception("Login error")
                return request.make_json_response(
                    {"error": "Ошибка аутентификации"}, status=500
                )

        # GET - рендерим SPA (React router покажет LoginPage).
        # Явно передаём CSRF-токен: в голом SPA нет web-клиента Odoo, поэтому
        # кука csrf_token не проставляется, а фронт читает window.csrf_token.
        return _spa_response('rost_max_miniapp.spa_page',
                             csrf_token=_get_spa_csrf_token())

    @http.route("/rost_max/login/totp", type="http", auth="public", methods=["POST"], cors="*", csrf=False)
    def login_totp(self, **kw):
        """API: проверка 2FA кода (TOTP)."""
        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response({"error": "Invalid JSON"}, status=400)

        totp_code = body.get('totp_code')
        trusted_device = body.get('trusted_device', False)
        # csrf_token валидируется через заголовок X-CSRF-Token в _check_spa_csrf для API

        if not totp_code:
            return request.make_json_response(
                {"error": "Код обязателен"}, status=400
            )

        # Удаляем пробелы из кода
        totp_code = re.sub(r'\s', '', totp_code)

        # Получаем пользователя из pre_uid (установлен при первом логине)
        pre_uid = request.session.get('pre_uid')
        if not pre_uid:
            return request.make_json_response(
                {"error": "Сессия истекла, войдите снова"}, status=400
            )

        user = request.env['res.users'].browse(pre_uid)
        if not user.exists():
            return request.make_json_response(
                {"error": "Пользователь не найден"}, status=400
            )

        try:
            # Проверяем TOTP код
            with user._assert_can_auth(user=user.id):
                user._totp_check(int(totp_code))
        except AccessDenied as e:
            return request.make_json_response(
                {"error": str(e)}, status=400
            )
        except ValueError:
            return request.make_json_response(
                {"error": "Неверный формат кода"}, status=400
            )

        # 2FA успешно - финализируем сессию
        request.session.finalize(request.env)
        # finalize() ставит should_rotate=True — гасим, иначе sid в ответе
        # и в X-Session-Id fallback умрёт при ротации в конце запроса.
        request.session.should_rotate = False
        request.session.uid = user.id
        request.session['is_timetable_user'] = True
        request.session.pop('pre_uid', None)

        # with_user — см. коммент в login_page: env запроса ещё публичный,
        # guard has_group() в Odoo 18 кидает AccessError без подмены юзера.
        is_admin = user.with_user(user).has_group('base.group_system')

        response_data = {
            "success": True,
            "user_name": user.name,
            "is_admin": is_admin,
            "csrf_token": _get_spa_csrf_token(),
            # session_id в ответе — fallback для MAX WebView.
            "session_id": request.session.sid,
        }

        response = request.make_json_response(response_data)

        if trusted_device:
            _generate_trusted_device_cookie(response, user)

        # Сохраняем сессию и отправляем Cookie.
        # samesite='None' обязательно для MAX WebView (cross-site context).
        is_secure = request.httprequest.url.startswith('https')
        response.set_cookie(
            'session_id',
            request.session.sid,
            max_age=90 * 86400,
            httponly=True,
            samesite='None',
            secure=is_secure
        )

        return response

    @http.route("/rost_max/logout", type="http", auth="public", methods=["GET", "POST"])
    def logout(self):
        """Выход"""
        request.session.pop(CSRF_SESSION_KEY, None)
        request.session.logout()
        return request.redirect('/rost_max/login')

    @http.route("/rost_max/", type="http", auth="public")
    def index(self):
        """SPA: авторизационное состояние (login vs main) фронт решает сам
        по /api/user/info."""
        return _spa_response('rost_max_miniapp.spa_page',
                             csrf_token=_get_spa_csrf_token())

    def _get_user_timetable(self, user, date, faculty_id=None, batch_id=None,
                            child=None, scope=None):
        """Расписание пользователя на дату — из op.session (уроки расписания),
        как в веб-интерфейсе OpenEduCat. НЕ op.attendance.sheet: листы
        заводятся только у утверждённых уроков, а правило 629
        «Students: No Attendance Sheets» ([[0,'=',1]]) принципиально не
        даёт ученикам читать листы — на sheet-поиске от uid ученика
        расписание всегда пустое.

        Возвращает recordset op.session:
          - child передан (режим «ребёнок»): сессии классов ребёнка.
            Свои faculty-уроки учителя и админские фильтры игнорируются —
            валидность child_id проверена в _resolve_child;
          - admin/deputy: все сессии на дату (+ фильтры faculty_id/batch_id
            из query); scope='mine' — только свои уроки;
          - teacher: scope='mine' — свои сессии; БЕЗ scope — ВЕСЬ тайминг
            школы (как в ПК: read учителя не сужен, «Мои уроки» —
            снимаемый дефолтный фильтр);
          - student/parent: сессии своего класса — rule 173 «Student
            Session rule» (user_ids in user.id) сама срезает до batch'а;
          - guest: пусто.
        """
        is_admin = user.has_group('base.group_system')
        # Школьный обзор: админ + завуч (group_op_timetable_manager —
        # полный ACL на op.session и правило [(1,'=',1)]).
        is_overview = is_admin or user.has_group(
            'openeducat_timetable.group_op_timetable_manager')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)
        ], limit=1)

        domain = [('timetable_date', '=', date)]

        if child is not None:
            # Весь тайминг классов ребёнка (course_detail + active_batch —
            # как в rule 173, включая случай нескольких зачислений).
            batches = child.course_detail_ids.batch_id | child.active_batch_id
            domain.append(('batch_id', 'in', batches.ids))
        elif (is_overview or faculty) and scope != 'mine':
            # Школьный обзор: админ/завуч ИЛИ учитель со снятым фильтром
            # «Мои уроки» — как в ПК: учитель читает ВЕСЬ тайминг школы
            # (teacher_session_write_rule режет только write, perm_read=False).
            if faculty_id:
                domain.append(('faculty_id', '=', int(faculty_id)))
            if batch_id:
                # Список через запятую допускается: ось «Мой класс»
                # классного руководителя шлёт несколько batch за раз.
                domain.append(('batch_id', 'in', [
                    int(x) for x in str(batch_id).split(',')
                    if x.strip().isdigit()]))
        elif user == request.env.ref('base.public_user').sudo():
            return request.env['op.session'].browse()
        else:
            # Ученик/родитель: свои сессии под юзером.
            if faculty:
                domain.append(('faculty_id.user_id', '=', user.id))
            else:
                student = request.env['op.student'].sudo().search([
                    ('partner_id', '=', user.partner_id.id)
                ], limit=1)
                if not student:
                    return request.env['op.session'].browse()
                # Без фильтра по batch: право доступа срежет до своего
                # класса (rule 173), включая случай нескольких активных
                # course_detail. Родитель видит расписание класса ребёнка
                # так же (user_ids включает user.child_ids, см. rule 173).

        # sudo в режиме ребёнка: у чистого родителя нет ACL read на
        # op.session (ACL — Ученик/Учитель/Менеджер), а домен уже ограничен
        # классами валидированного ребёнка (IDOR по построению). Под юзером
        # search давал AccessError → 403 на главной/расписании родителя
        # (регресс 2026-10-14). Ученик/учитель/админ читают под юзером —
        # правило 173 само срезает до своих классов.
        Session = request.env['op.session'].sudo() if child is not None \
            else request.env['op.session']
        return Session.search(domain, order='start_datetime asc')

    def _faculty_avatar_map(self, sessions):
        """URL аватарок учителей для набора сессий.

        Без суффикса /WxH — иначе Одоо серверно кропнет квадрат по центру
        (срежет лоб). Отдаём image_512 целиком, квадрат режет браузер
        (objectPosition='center top' — голова всегда в кадре). Наличие фото
        проверяем search() БЕЗ выгрузки BLOB (EXISTS в SQL); URL только для
        залогиненных, иначе 404.
        """
        avatar_map = {}
        if sessions:
            faculty_ids = sessions.mapped('faculty_id').ids
            with_photo = request.env['op.faculty'].sudo().search(
                [('id', 'in', faculty_ids), ('image_128', '!=', False)])
            avatar_map = {
                f.id: '/web/image/op.faculty/%s/image_512' % f.id
                for f in with_photo
            }
        return avatar_map

    def _lesson_numbers(self, sessions):
        """Номер урока (пары) по сетке звонков — с учётом пропусков.

        Нумерация в школе привязана к сетке звонков (op.timing), а не к
        порядку строк: если в этот день первого урока нет, урок в 10:20
        остаётся ВТОРЫМ, а не становится первым (жалоба LIN-6 — миниапп
        раньше нумеровал просто i + 1).

        Возвращает {session.id: номер или None}. None — урок не привязан
        к сетке и время не совпало ни с одной парой: фронт падает на
        нумерацию по слотам дня.
        """
        if not sessions:
            return {}
        timings = request.env['op.timing'].sudo().search(
            [], order='sequence, lesson_hour, lesson_minute, id')
        by_id = {}
        by_clock = {}
        for num, t in enumerate(timings, 1):
            by_id[t.id] = num
            # Одна и та же пара может быть заведена дважды — берём первую.
            by_clock.setdefault((t.lesson_hour, t.lesson_minute), num)
        numbers = {}
        for s in sessions:
            num = by_id.get(s.timing_id.id) if s.timing_id else None
            if num is None and s.start_datetime:
                local = s._convert_to_local(s.start_datetime)
                num = by_clock.get((local.hour, local.minute))
            numbers[s.id] = num
        return numbers

    def _bell_slots(self):
        """Сетка звонков: [{num, timing}] по порядку пар.

        По ней фронт дорисовывает пустые слоты («Урока нет»): номер пары
        остаётся на своём месте, даже если урока в этот день нет
        (решение Миши 26.11.26, LIN-6).
        """
        timings = request.env['op.timing'].sudo().search(
            [], order='sequence, lesson_hour, lesson_minute, id')
        slots = []
        for num, t in enumerate(timings, 1):
            start = (t.lesson_hour or 0) * 60 + (t.lesson_minute or 0)
            end = start + (t.duration or 0)
            slots.append({
                "num": num,
                "timing": "%02d:%02d - %02d:%02d" % (
                    start // 60, start % 60, end // 60, end % 60),
            })
        return slots

    @http.route("/rost_max/api/timetable", type="http", auth="public", methods=["GET"])
    def api_timetable(self, date=None, faculty_id=None, batch_id=None,
                      child_id=None, scope=None):
        """API: список занятий на дате.

        child_id (режим «ребёнок», учитель-родитель/родитель): расписание
        класса ребёнка вместо своих уроков. Журналы (sheet_id) в этом
        режиме не отдаём: кнопки журнала — только в «Моих уроках».
        scope='mine' — режим «Мои уроки» свитча админа-родителя: его
        собственные уроки вместо всей школы (штатный учитель и так
        получает свои уроки, параметр для него избыточен).
        """
        restore_session_if_needed()
        user = request.env.user
        child, err = _resolve_child(user, child_id)
        if err:
            return err
        if scope not in (None, 'mine', 'school'):
            scope = None
        # «Мои уроки» требует faculty: админ без своего преподавания
        # (Макарова-директор) остаётся в режиме «Школа».
        if child is None and scope == 'mine' and not request.env[
                'op.faculty'].sudo().search(
                [('partner_id', '=', user.partner_id.id)], limit=1):
            scope = 'school'
        date = date or fields.Date.today()
        date_str = str(date)
        is_admin = user.has_group('base.group_system')

        # Фоллбек родителя без child_id — первый ребёнок (см. dashboard_info):
        # у родителя нет ни faculty, ни своих уроков, расписание иначе пустое
        # (регресс 2026-10-14).
        if child is None and not request.env['op.faculty'].sudo().search(
                [('partner_id', '=', user.partner_id.id)], limit=1) \
                and not request.env['op.student'].sudo().search(
                [('partner_id', '=', user.partner_id.id)], limit=1):
            kids = _get_user_children(user)
            if kids:
                child = kids[0]

        # batch_id игнорируется для не-админов: фильтр «класс» — чисто
        # админский инструмент, остальным роль срезает домен сама.
        lessons = self._get_user_timetable(
            user, date, faculty_id=faculty_id, batch_id=batch_id, child=child,
            scope=scope)

        # sheet_id (журнал) — только teacher/admin и ТОЛЬКО в «Моих уроках»:
        # в режиме ребёнка уроки чужие, журналов у них нет (и rule 629 не
        # даёт читать листы). IDOR-безопасно: sheet_id выдаётся только
        # вместе с правом на журнал.
        is_teacher = bool(request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)
        ], limit=1))
        sheets_map = {}
        if lessons and child is None and (is_admin or is_teacher):
            sheets_map = {
                s.session_id.id: s.id
                for s in request.env['op.attendance.sheet'].sudo().search(
                    [('session_id', 'in', lessons.ids)])
            }

        # Аватары учителей: URL на /web/image (Odoo ресайзит и кеширует,
        # плейсхолдер с первой буквой при отсутствии фото — как в журнале).
        avatar_map = self._faculty_avatar_map(lessons) if request.session.uid else {}
        numbers = self._lesson_numbers(lessons)

        return request.make_json_response({
            "date": date_str,
            "is_admin": is_admin,
            # Сетка звонков дня: по ней фронт рисует пустые слоты.
            "slots": self._bell_slots(),
            "lessons": [
                {
                    "id": l.id,
                    "subject": l.subject_id.name,
                    "batch": self._batch_short(l.batch_id.name),
                    "timing": l.timing or "",
                    # Номер пары по сетке звонков (LIN-6): пропущенный
                    # первый урок не сдвигает нумерацию.
                    "num": numbers.get(l.id),
                    "state": l.state,
                    "faculty": f"{l.faculty_id.last_name or ''} {l.faculty_id.first_name or ''} {l.faculty_id.middle_name or ''}".strip(),
                    "faculty_avatar": avatar_map.get(l.faculty_id.id, ''),
                    "room": l.classroom_id.sudo().name if l.classroom_id else "",
                    "sheet_id": sheets_map.get(l.id),
                }
                for l in lessons
            ]
        })

    @http.route("/rost_max/api/lesson/<int:lesson_id>/students", type="http", auth="public", methods=["GET"])
    def api_lesson_students(self, lesson_id):
        """API: список учеников урока с аватарками, оценкой и посещаемостью"""
        restore_session_if_needed()
        user = request.env.user
        sheet = request.env['op.attendance.sheet'].sudo().browse(lesson_id)
        if not sheet.exists():
            return request.make_json_response(
                {"lesson": None, "attendance_types": [], "students": []}
            )

        # IDOR-защита (журнал = sheet_id из /api/timetable): lesson_id — это
        # id op.attendance.sheet. Журнал доступен только admin/teacher —
        # семантика веба: у ученика/родителя кнопки журнала нет, их
        # собственные данные они берут через /api/my/subjects и
        # /api/my/grades. Гость тоже отсекается.
        role, own_students = _get_user_students(user)
        if role not in ('admin', 'teacher'):
            _logger.warning(
                "Security access violation: User %s (ID %s) role=%s attempted to view lesson journal ID %s",
                user.login, user.id, role, lesson_id,
            )
            return request.make_json_response(
                {"error": "Журнал доступен только учителям"}, status=403
            )
        if role == 'teacher' and sheet.faculty_id != request.env['op.faculty'].sudo().search([
                ('partner_id', '=', user.partner_id.id)], limit=1):
            _logger.warning(
                "Security access violation: User %s (ID %s) attempted to view unauthorized lesson ID %s",
                user.login, user.id, lesson_id,
            )
            return request.make_json_response(
                {"error": "Доступ к уроку запрещен"}, status=403
            )

        # Аватары учеников — как учителя в /api/timetable (см. b2575ef):
        # URL на /web/image БЕЗ суффикса /WxH — иначе Одоо серверно кропнет
        # квадрат по центру (срежет лоб). Отдаём avatar_1920 целиком, квадрат
        # режет браузер (objectPosition='center top' — голова всегда в кадре).
        # Наличие фото проверяем ОДНИМ батч-search() ДО цикла БЕЗ выгрузки
        # BLOB (EXISTS в SQL); URL только для залогиненных, иначе 404.
        avatar_map = {}
        if request.session.uid:
            student_ids = sheet.attendance_line.student_id.ids
            # image_128 (stored binary), НЕ avatar_128: avatar_* — non-stored
            # compute, в домен search не годится (ERROR 'cannot be searched').
            with_photo = request.env['op.student'].sudo().search(
                [('id', 'in', student_ids), ('image_128', '!=', False)])
            avatar_map = {
                s.id: '/web/image/op.student/%s/avatar_1920' % s.id
                for s in with_photo
            }

        attend_types = request.env['op.attendance.type'].search([])
        attendance_types = [{"id": at.id, "name": at.name} for at in attend_types]

        students = []
        for ln in sheet.attendance_line:
            student = ln.student_id
            if not student:
                continue
            # Учитель/админ видят весь класс (student/parent отсечены выше).

            avatar = avatar_map.get(student.id, '')

            last = student.last_name or ''
            first = student.first_name or ''
            middle = student.middle_name or ''
            initials = ('%s%s' % (last[:1], first[:1])).upper() if (last or first) else '?'
            name = ('%s %s %s' % (last, first, middle)).strip()

            students.append({
                "id": student.id,
                "name": name,
                "avatar": avatar,
                "initials": initials,
                "grade_1": ln.grade_1 or None,
                "grade_2": ln.grade_2 or None,
                # Оценки за ДЗ — из строки сдачи задания урока (единый
                # источник: sub.line.marks / marks_2, журнал их отображает).
                "hw_grade_1": (int(ln.hw_sub_line_id.marks)
                               if ln.hw_sub_line_id and ln.hw_sub_line_id.marks else None),
                "hw_grade_2": (int(ln.hw_sub_line_id.marks_2)
                               if ln.hw_sub_line_id and ln.hw_sub_line_id.marks_2 else None),
                "attendance_type_id": ln.attendance_type_id.id if ln.attendance_type_id else None,
                "remark": ln.remark or '',
            })

        # Сколько заданий к проверке у этого урока (счётчик у кнопки
        # «Проверить» в карточке темы). Один read_group по заданиям учителя
        # его класса и предмета: не грузим весь список заданий на клиент и не
        # делаем второй HTTP-запрос — журнал уже сейчас в этом ответе.
        hw_to_review = 0
        if sheet.subject_id and sheet.batch_id:
            hw_pending = request.env['op.assignment.sub.line'].sudo().search([
                ('assignment_id.state', '=', 'publish'),
                ('assignment_id.faculty_id', '=', sheet.faculty_id.id),
                ('assignment_id.subject_id', '=', sheet.subject_id.id),
                ('assignment_id.batch_id', '=', sheet.batch_id.id),
                ('state', '=', 'submit'),
            ])
            # Счётчик — про ЗАДАНИЯ, а не про работы: несколько сдач одного
            # задания должны давать единицу (как счётчик у сегмента
            # «Проверить» на странице «Заданий»). Поэтому берём количество
            # РАЗНЫХ assignment_id среди найденных строк.
            hw_to_review = len(hw_pending.mapped('assignment_id')) if hw_pending else 0

        lesson = {
            "subject": sheet.subject_id.name if sheet.subject_id else '',
            "can_edit": role in ('admin', 'teacher'),
            "batch": sheet.batch_id.name if sheet.batch_id else '',
            "date": str(sheet.attendance_date) if sheet.attendance_date else '',
            "timing": sheet.timing or '',
            # Четверть урока — вход в «Задания» («Проверить») открывает
            # фильтр четверти на ней, а не на текущей по календарю.
            "quarter": self._sheet_quarter(sheet),
            # Тема урока и ДЗ (rost_lesson_homework). ДЗ пишем в sheet —
            # write() модуля сам создаст/обновит op.assignment (см. /save).
            # rost_lesson_homework может быть не установлен — getattr.
            "topic": sheet.lesson_topic or '',
            "homework": getattr(sheet, 'lesson_homework', '') or '',
            "homework_assignment_id": (
                sheet.homework_assignment_id.id
                if getattr(sheet, 'homework_assignment_id', False) else None),
            # Состояние задания: draft (черновик, учитель ещё не выдал) или
            # publish/finish. Фронт по нему решает: показывать ли поле ввода
            # (черновик) или текст для чтения + кнопку «Редактировать»
            # (выдано). getattr — rost_lesson_homework может не стоять.
            "homework_state": (
                sheet.homework_assignment_id.state
                if getattr(sheet, 'homework_assignment_id', False) else ''),
            # Срок сдачи — считается при публикации («Выдать»), а не при
            # создании черновика. Фронт показывает его в режиме чтения.
            "homework_due": (
                fields.Datetime.to_string(sheet.homework_assignment_id.submission_date)
                if getattr(sheet, 'homework_assignment_id', False)
                and sheet.homework_assignment_id.submission_date else ''),
            # Флаг «Требуется ответ при сдаче» — с задания (источник
            # правды), фолбэк на sheet для несозданных заданий.
            "homework_answer_required": (
                sheet.homework_assignment_id.answer_required
                if getattr(sheet, 'homework_assignment_id', False)
                else getattr(sheet, 'homework_answer_required', False)),
            # Сколько заданий к проверке — для счётчика у кнопки «Проверить»
            # в карточке темы. Считаем задания ЭТОГО урока: тот же факультет,
            # тот же предмет и класс (как фильтр на экране «Задания», и с тем
            # же срезом названия класса — сравниваем по id, а не по строке,
            # тогда двойной пробел в имени не мешает).
            # К проверке = задание опубликовано и есть сдачи в состоянии
            # 'submit' (их учитель ещё не принял) — ровно тот же критерий,
            # что даёт сегмент «Проверить» на странице «Заданий».
            "hw_to_review": hw_to_review,
        }

        # Персональная настройка колонок (вариант B, res.users).
        u = request.env.user
        columns = {
            "grade_1": True,
            "grade_2": bool(u.miniapp_show_grade_2),
            "hw_grade_1": bool(u.miniapp_show_hw_1),
            "hw_grade_2": bool(u.miniapp_show_hw_2),
            "note": bool(u.miniapp_show_note),
            "attendance": True,
        }

        return request.make_json_response({
            "lesson": lesson,
            "attendance_types": attendance_types,
            "students": students,
            "columns": columns,
        })

    @http.route("/rost_max/api/lesson/<int:lesson_id>/save", type="http", auth="public", methods=["POST"], cors="*", csrf=False)
    def api_save_lesson(self, lesson_id, **kw):
        """API: пакетное сохранение ВСЕГО буфера журнала урока за один запрос.

        Фронт накапливает изменения локально (оценки grade_1/2/3 и
        посещаемость по каждому ученику) и шлёт их разом кнопкой "Сохранить".
        ПЕРЕЗАПИСЬ: каждая переданная колонка пишется как есть (0.0/null —
        тоже валидное значение, т.е. ластик-сброс тоже проходит). Это и есть
        механизм явного сохранения после локального редактирования.
        """
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err

        user = request.env.user
        sheet = request.env['op.attendance.sheet'].sudo().browse(lesson_id)
        if not sheet.exists():
            return request.make_json_response({"error": "Урок не найден"}, status=404)

        access_err = _check_lesson_write_access(sheet)
        if access_err:
            return access_err

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response({"error": "Invalid JSON"}, status=400)

        rows = body.get('students') or []
        if not isinstance(rows, list):
            return request.make_json_response({"error": "students должен быть массивом"}, status=400)

        # Проверки ДО любых записей: Response не откатывает транзакцию,
        # поэтому 400 в середине цикла оставил бы уже записанные строки
        # (половина класса сохранена, UI показывает ошибку — ревью 2026-12).
        has_assignment = bool(getattr(sheet, 'homework_assignment_id', False))
        hw_keys = ('hw_grade_1', 'hw_grade_2')
        if not has_assignment and any(hw_key in row for row in rows
                                      for hw_key in hw_keys):
            return request.make_json_response(
                {"error": "Оценка за ДЗ: у урока нет задания"}, status=400)

        # Отменённый урок закрыт для правок целиком. Проверка ДО цикла:
        # раньше стояла после записи строк, и оценки всё же сохранялись
        # (в ответе был success), пока тема/ДЗ отсекались.
        if sheet.state == 'cancel':
            return request.make_json_response(
                {"error": "Урок отменён — правки недоступны"}, status=403)

        # Пакет: одна запись на строку. ДЗ-оценки через _ui-inverse пишутся
        # в sub.line — их пересчёт агрегатов заглушается на время батча
        # (контекст дотекёт в sub.write через inverse), после цикла один
        # прогон по затронутым строкам сдачи (hw_skip_stats_recalc,
        # 2026-12-15: класс в 25 человек не должен давать 25 прогонов
        # агрегатов; сама попытка звать метод на attendance.line была
        # некорректной — он живёт на sub.line).
        Line = request.env['op.attendance.line'].sudo().with_context(
            hw_skip_stats_recalc=True)
        written = 0
        for row in rows:
            sid = row.get('student_id')
            if not sid:
                continue
            line = Line.search([
                ('attendance_id', '=', lesson_id),
                ('student_id', '=', int(sid)),
            ], limit=1)
            if not line:
                continue

            vals = {}
            for gf in ('grade_1', 'grade_2'):
                # Ключ ВСЕГДА прислан фронтом (полный буфер). null/'' = сброс
                # в 0.0 (на чтении /students вернёт ln.grade_1 or None => «-»).
                if gf not in row:
                    continue
                g = row[gf]
                if g is None or g == '':
                    vals[gf] = 0.0
                else:
                    try:
                        vals[gf] = float(g)
                    except (ValueError, TypeError):
                        pass
            # Оценки за ДЗ: пишем в _ui — inverse кладёт значение в строку
            # сдачи (sub.line.marks / marks_2). Задание проверено до цикла.
            for hw_key, ui_field in (('hw_grade_1', 'hw_grade_1_ui'),
                                     ('hw_grade_2', 'hw_grade_2_ui')):
                if hw_key not in row:
                    continue
                hw_val = row[hw_key]
                if hw_val in (None, ''):
                    vals[ui_field] = False
                else:
                    try:
                        v = int(float(hw_val))
                    except (ValueError, TypeError):
                        pass
                    else:
                        if 2 <= v <= 5:
                            vals[ui_field] = str(v)
            # attendance_type_id: ключ может быть прислан явно (в т.ч. null/'' = сброс)
            if 'attendance_type_id' in row:
                att = row['attendance_type_id']
                vals['attendance_type_id'] = (int(att) if att not in (None, '') else False)
            # Примечание (Char 256): null/'' = очистка
            if 'remark' in row:
                vals['remark'] = (row['remark'] or '').strip() or False

            if vals:
                line.write(vals)
                written += 1

        # Один пересчёт агрегатов журнала на батч: строки сдачи, тронутые
        # ДЗ-оценками через _ui-inverse, ищем по заданиям уроков, на которых
        # писали (учеников берём из тех же строк журнала).
        if sheet.homework_assignment_id and rows:
            touched_subs = request.env['op.assignment.sub.line'].sudo().search([
                ('assignment_id', '=', sheet.homework_assignment_id.id),
                ('student_id', 'in',
                 [int(r['student_id']) for r in rows if r.get('student_id')]),
            ])
            touched_subs._rost_recalc_attendance_stats()

        # Тема урока (Char 256) — top-level ключи, пишутся один раз на урок.
        sheet_vals = {}
        if isinstance(body.get('lesson'), dict):
            lv = body['lesson']
            if 'topic' in lv:
                sheet_vals['lesson_topic'] = (lv['topic'] or '').strip() or False

        # ДЗ: пишем ТОЛЬКО если rost_lesson_homework установлен — его write()
        # создаёт op.assignment; без модуля поле отсутствует и писать некуда.
        if isinstance(body.get('lesson'), dict) and 'homework' in body['lesson'] \
                and hasattr(type(sheet), 'lesson_homework'):
            sheet_vals['lesson_homework'] = (body['lesson']['homework'] or '').strip() or False
        # Флаг «Требуется ответ» — на sheet; синк переносит его на задание
        # при создании. Для СУЩЕСТВУЮЩЕГО задания меняем флаг прямо на
        # задании (синк его задним числом не переносит).
        if isinstance(body.get('lesson'), dict) \
                and 'homework_answer_required' in body['lesson'] \
                and hasattr(type(sheet), 'homework_answer_required'):
            flag = bool(body['lesson']['homework_answer_required'])
            sheet_vals['homework_answer_required'] = flag
            if getattr(sheet, 'homework_assignment_id', False):
                sheet.homework_assignment_id.answer_required = flag

        if sheet_vals:
            # Тему и ДЗ можно заполнить до начала и после завершения урока.
            sheet.write(sheet_vals)

        return request.make_json_response({"success": True, "written": written})

    @http.route("/rost_max/api/lesson/<int:lesson_id>/materials",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_lesson_materials(self, lesson_id):
        """API: учитель прикрепляет материалы к ДЗ ПРЯМО ИЗ ЖУРНАЛА УРОКА,
        текст ДЗ не обязателен (фото доски = полноценное ДЗ).

        Задания нет -> создаём через sheet.write({'lesson_homework': ...})
        (тот же проверенный синк: срок «до следующего урока», allocation,
        publish); при пустом тексте — заглушка «Домашнее задание (фото)».
        Права — те же, что у /save (_check_lesson_write_access).
        Материалы доступны до начала и после завершения урока; cancel закрыт.
        """
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        sheet = request.env['op.attendance.sheet'].sudo().browse(lesson_id)
        if not sheet.exists():
            return request.make_json_response(
                {"error": "Урок не найден"}, status=404)

        access_err = _check_lesson_write_access(sheet)
        if access_err:
            return access_err
        if sheet.state == 'cancel':
            return request.make_json_response(
                {"error": "Урок отменён — ДЗ недоступно"}, status=403)

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)

        clean_files, err = _clean_hw_files(body.get('files') or [])
        if err:
            return err
        if not clean_files:
            return request.make_json_response(
                {"error": "Не передано ни одного файла"}, status=400)

        created = False
        if not getattr(sheet, 'homework_assignment_id', False):
            # Проверяем состояние до записи текста-заглушки.
            if sheet.state not in ('confirm', 'start', 'done'):
                return request.make_json_response(
                    {"error": "Урок ещё не утверждён — ДЗ недоступно"}, status=409)
            created = True
            hw = (getattr(sheet, 'lesson_homework', '') or '').strip()
            # Пишем lesson_homework только если текста ещё нет: иначе
            # write() воспримет это как правку и тронет существующее задание.
            # Объявление в канал здесь подавляем — запостим ниже, уже
            # с вложениями (фото доски = содержимое ДЗ).
            sheet.with_context(
                hw_skip_channel_announce=True,
            ).write({'lesson_homework': hw or PHOTO_HW_PLACEHOLDER})
        asg = sheet.homework_assignment_id
        if not asg:
            # Не ожидаемо: синк на start/done/confirm создаёт задание.
            return request.make_json_response(
                {"error": "Не удалось создать задание — обратитесь к администратору"},
                status=409)
        asg._hw_store_attachments(clean_files, replace=False)
        # Объявление в канал не постим: задание в draft, учитель выдаёт
        # его кнопкой «Выдать» (api_lesson_hw_publish) — там же считается
        # срок и уходит пост с вложениями.
        return request.make_json_response({
            "success": True,
            "created": created,
            "assignment_id": asg.id,
            "state": asg.state,
            "materials": asg._hw_material_payload(),
        })

    @http.route("/rost_max/api/lesson/<int:lesson_id>/hw/publish",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_lesson_hw_publish(self, lesson_id):
        """API: «Выдать» — публикация черновика ДЗ из журнала урока.

        Задание создаётся синком в state='draft' (ученики его не видят,
        объявления в канале нет). Здесь оно выдаётся: срок «до следующего
        урока» считается, задание публикуется и один раз постится в канал
        класса/предмета вместе с вложениями.

        Логика выдачи — ОДНА на веб и миниапп: op.assignment.hw_publish()
        (rost_lesson_homework/models/assignment_hw_publish.py). Раньше
        контроллер дублировал её строками, и копии разошлись бы при любой
        правке правила срока или поста в канал.

        Права — те же, что у /save (_check_lesson_write_access).
        Идемпотентно: повторный вызов на publish/finish — 200 без
        действий (кнопка может оказаться нажатой дважды).
        """
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        sheet = request.env['op.attendance.sheet'].sudo().browse(lesson_id)
        if not sheet.exists():
            return request.make_json_response(
                {"error": "Урок не найден"}, status=404)

        access_err = _check_lesson_write_access(sheet)
        if access_err:
            return access_err

        asg = getattr(sheet, 'homework_assignment_id', False)
        if not asg:
            # Кнопка «Выдать» есть на каждом уроке, а задание создаёт
            # сохранение текста. Случай «текст на сервере есть, задания
            # нет» достижим (задание снесли, hw_skip_sync, правка из
            # консоли) — создаём черновик здесь, чтобы кнопка работала
            # всегда, а не требовала лишнего «Сохранить».
            if not (getattr(sheet, 'lesson_homework', '') or '').strip():
                return request.make_json_response(
                    {"error": "Впишите домашнее задание или прикрепите фото"},
                    status=409)
            if sheet.state not in ('confirm', 'start', 'done'):
                return request.make_json_response(
                    {"error": "Урок ещё не утверждён"}, status=409)
            sheet.write({'lesson_homework': sheet.lesson_homework})
            asg = sheet.homework_assignment_id
            if not asg:
                return request.make_json_response(
                    {"error": "Не удалось создать задание"}, status=409)
        if sheet.state not in ('confirm', 'start', 'done'):
            return request.make_json_response(
                {"error": "Урок ещё не утверждён"}, status=409)

        res = asg.hw_publish()
        return request.make_json_response({
            "success": bool(res.get('success')),
            "state": res.get('state') or asg.state,
            "posted": bool(res.get('posted')),
            "recomputed": bool(res.get('recomputed')),
            "submission_date": fields.Datetime.to_string(
                asg.submission_date) if asg.submission_date else None,
        })

    @http.route("/rost_max/api/journal/columns", type="http", auth="public", methods=["GET", "POST"], cors="*", csrf=False)
    def api_journal_columns(self, **kw):
        """GET/POST: персональная настройка колонок журнала (res.users).

        GET  -> {"columns": {...}} (О1 и посещаемость всегда True)
        POST -> {"grade_2": bool, "grade_3": bool, "note": bool}
        Веб-версию Odoo не трогает.
        CSRF: как у /save — системный валидатор Odoo для http-роутов ищет
        токен только в query/form-data, а фронт шлёт его в заголовке
        X-CSRF-Token, поэтому роут с csrf=False + ручная _check_spa_csrf()
        для POST.
        """
        restore_session_if_needed()
        if request.httprequest.method == "POST":
            csrf_err = _check_spa_csrf()
            if csrf_err:
                return csrf_err
        if not request.session.uid:
            return request.make_json_response({"error": "Unauthorized"}, status=401)

        user = request.env.user
        if request.httprequest.method == "POST":
            try:
                body = request.get_json_data()
            except Exception:
                return request.make_json_response({"error": "Invalid JSON"}, status=400)
            vals = {}
            for key, field in (('grade_2', 'miniapp_show_grade_2'),
                               ('hw_grade_1', 'miniapp_show_hw_1'),
                               ('hw_grade_2', 'miniapp_show_hw_2'),
                               ('note', 'miniapp_show_note')):
                if key in body:
                    vals[field] = bool(body[key])
            if vals:
                user.write(vals)

        return request.make_json_response({"columns": {
            "grade_1": True,
            "grade_2": bool(user.miniapp_show_grade_2),
            "hw_grade_1": bool(user.miniapp_show_hw_1),
            "hw_grade_2": bool(user.miniapp_show_hw_2),
            "note": bool(user.miniapp_show_note),
            "attendance": True,
        }})

    @http.route("/rost_max/api/user/info", type="http", auth="public", methods=["GET"])
    def api_user_info(self):
        """API: получение информации о текущем пользователе и его ролях"""
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response({"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')

        is_teacher = bool(request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)
        ], limit=1))

        # Завуч: школьный обзор в «Кого смотрим» (наравне с админом).
        is_deputy = user.has_group('openeducat_timetable.group_op_timetable_manager')

        is_student = bool(request.env['op.student'].sudo().search([
            ('partner_id', '=', user.partner_id.id)
        ], limit=1))

        is_parent = bool(request.env['op.parent'].sudo().search([
            ('partner_id', '=', user.partner_id.id)
        ], limit=1))

        # Аватар: своя фотка из профиля роли (faculty/student), URL только
        # если фото есть (иначе фронт рисует инициалы). /web/image отдаёт
        # только залогиненным — роут auth="public" уже за сессией.
        avatar = ''
        faculty_rec = request.env['op.faculty'].sudo().search(
            [('partner_id', '=', user.partner_id.id)], limit=1) if is_teacher else None
        student_rec = request.env['op.student'].sudo().search(
            [('partner_id', '=', user.partner_id.id)], limit=1) if is_student else None
        if faculty_rec and faculty_rec.image_128:
            avatar = '/web/image/op.faculty/%s/image_512' % faculty_rec.id
        elif student_rec and student_rec.avatar_128:
            avatar = '/web/image/op.student/%s/avatar_1920' % student_rec.id

        # Дети юзера — для переключателя «Мои уроки / Ребёнок» (и для
        # родителя, и для учителя-родителя). Не гейтим по ролям:
        # у учителя-родителя (и у админа-родителя на test4) дети тоже есть,
        # а список пуст у всех, у кого детей нет — свитч просто не рисуется.
        children = []
        for c in _get_user_children(user):
            children.append({
                "id": c.id,
                "name": c.partner_id.name or "",
                "batch": self._batch_short(c.active_batch_id.name),
                "avatar": ('/web/image/op.student/%s/avatar_1920' % c.id)
                          if c.avatar_128 else '',
            })

        # Классы, где юзер классный руководитель (op.batch.homeroom_faculty_ids)
        # — ось «Мой класс» в шторке Расписания (вариант 1, Миши 2026-10-15).
        homeroom_batches = []
        if faculty_rec:
            for b in request.env['op.batch'].sudo().search([
                    ('homeroom_faculty_ids', 'in', faculty_rec.id),
                    ('active', '=', True)], order='name'):
                homeroom_batches.append({"id": b.id, "name": b.name})

        return request.make_json_response({
            "user_name": user.name,
            "avatar": avatar,
            "is_admin": is_admin,
            "is_teacher": is_teacher,
            "is_deputy": is_deputy,
            "is_student": is_student,
            "is_parent": is_parent,
            "children": children,
            "homeroom_batches": homeroom_batches,
        })

    @http.route("/rost_max/api/dashboard_info", type="http", auth="public", methods=["GET"])
    def api_dashboard_info(self, date=None, child_id=None, scope=None,
                           quarter=None, **kw):
        """API: сбор статистики для дашборда с умным поиском даты.

        child_id (режим «ребёнок»): вся главная — данные ребёнка
        (уроки его класса, его оценки/ДЗ). Флаги ответа отражают РЕЖИМ,
        а не роль аккаунта: is_teacher=false, is_student=true — фронт
        рисует ученический вид.
        scope: 'mine' — «Мои уроки» свитча админа-родителя (его
        преподавание + журналы к заполнению), 'school' — обзор всей школы.
        Без scope админ получает 'school' (обратная совместимость).
        """
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response({"error": "Unauthorized"}, status=401)

        user = request.env.user
        child, err = _resolve_child(user, child_id)
        if err:
            return err
        if scope not in (None, 'mine', 'school'):
            scope = None
        is_admin = user.has_group('base.group_system')
        # Школьный ОБЗОР главной (метрики/лента школы) — админская ветка:
        # не-админ (учитель, завуч-не-админ) в «Школе» видит свою
        # преподавательскую главную. Расписание всей школы отдаёт
        # _get_user_timetable (у учителя read не сужен).
        if scope == 'school' and not is_admin:
            scope = 'mine'
        faculty = request.env['op.faculty'].sudo().search([('partner_id', '=', user.partner_id.id)], limit=1)
        student = request.env['op.student'].sudo().search([('partner_id', '=', user.partner_id.id)], limit=1)

        # Родитель без child_id (протухший sessionStorage сброшен фронтом,
        # первый заход): дефолт — первый ребёнок. Без этого у родителя нет
        # ни faculty, ни student — главная не соберётся (регресс 2026-10-14).
        if child is None and not faculty and not student:
            kids = _get_user_children(user)
            if kids:
                child = kids[0]

        if child is not None:
            # Режим «ребёнок»: вид ученика на данных ребёнка. Роль
            # учителя/админа гасим — иначе ветка metrics/feed пойдёт
            # по «своим урокам» и покажет учительские блоки.
            faculty = None
            student = child
            is_admin = False
        elif scope == 'mine':
            if not faculty:
                # Админ без своего преподавания не может «Мои уроки».
                scope = 'school'
            else:
                # «Мои уроки» админа-родителя = вид учителя: его пары,
                # журналы к заполнению, своё ДЗ. Админский обзор гасим.
                is_admin = False

        # 1. Целевая дата: строго та, что попросили (дефолт — сегодня).
        # Никаких подмен: если уроков нет (выходной/каникулы), главная
        # честно показывает пустой день. Раньше здесь был fallback на
        # «последний активный день» — он подсовывал будущую последнюю
        # неделю расписания (напр. 23 октября при открытии в сентябре).
        date_str = date or str(fields.Date.today())
        date_val = fields.Date.from_string(date_str)
        sessions = self._get_user_timetable(user, date_val, child=child,
                                            scope=scope)

        # 2. Расчет показателей на целевую дату
        metrics = {}
        next_lesson = None

        if sessions:
            first_session = sessions[0]  # отсортированы по start_datetime
            # Кабинет читаем через sudo: у ученика нет ACL на op.classroom
            room = first_session.classroom_id.sudo().name if first_session.classroom_id else None
            next_lesson = {
                "id": first_session.id,
                "subject": first_session.subject_id.name if first_session.subject_id else "Урок",
                "batch": first_session.batch_id.name if first_session.batch_id else "",
                "time": first_session.timing or "12:15 - 13:00",
                "room": room or "Кабинет"
            }

        if is_admin:
            # Журналы (листы) нужны админу для статистики посещаемости
            sheets = request.env['op.attendance.sheet'].sudo().search([
                ('session_id', 'in', sessions.ids)])
            lines = sheets.mapped('attendance_line')
            total_lines = len(lines)
            attendance_pct = 100.0
            if total_lines > 0:
                present = len(lines.filtered(lambda l: l.attendance_type_id and 'absent' not in (l.attendance_type_id.name or '').lower() and 'отсутств' not in (l.attendance_type_id.name or '').lower() and 'нет' not in (l.attendance_type_id.name or '').lower()))
                attendance_pct = round((present / total_lines) * 100, 1)

            unfilled = len(sheets.filtered(lambda s: any(not l.attendance_type_id for l in s.attendance_line)))
            metrics = {
                "active_lessons": len(sessions),
                "unfilled_sheets": unfilled,
                "attendance_pct": attendance_pct,
                "total_students": len(lines.mapped('student_id')),
                "pending_substitutes": 0
            }
        elif faculty:
            # Журналы только своих уроков (листы из confirm-сессий)
            sheets = request.env['op.attendance.sheet'].sudo().search([
                ('session_id', 'in', sessions.ids)])
            lines = sheets.mapped('attendance_line')
            total_lines = len(lines)
            attendance_pct = 100.0
            if total_lines > 0:
                present = len(lines.filtered(lambda l: l.attendance_type_id and 'absent' not in (l.attendance_type_id.name or '').lower() and 'отсутств' not in (l.attendance_type_id.name or '').lower() and 'нет' not in (l.attendance_type_id.name or '').lower()))
                attendance_pct = round((present / total_lines) * 100, 1)

            graded = len(lines.filtered(lambda l: l.grade_1 > 0))
            metrics = {
                "total_lessons": len(sessions),
                "completed_lessons": len(sheets.filtered(lambda s: any(l.attendance_type_id for l in s.attendance_line))),
                "attendance_pct": attendance_pct,
                "graded_count": graded
            }
        elif student:
            # Для студента считаем общий GPA за всё время
            all_grades = request.env['op.attendance.line'].sudo().search([
                ('student_id', '=', student.id),
                ('grade_1', '>', 0)
            ]).mapped('grade_1')
            gpa = round(sum(all_grades) / len(all_grades), 2) if all_grades else None
            # pending_homework: publish-задания класса с будущим сроком
            # минус уже сданные (submit/accept).
            now_dt = fields.Datetime.now()
            student_batches = student.mapped('active_batch_id')
            pending_asgs = request.env['op.assignment'].sudo().search([
                ('state', '=', 'publish'),
                ('batch_id', 'in', student_batches.ids),
                ('submission_date', '>=', now_dt),
            ])
            submitted_asg_ids = set(
                request.env['op.assignment.sub.line'].sudo().search([
                    ('assignment_id', 'in', pending_asgs.ids),
                    ('student_id', '=', student.id),
                    ('state', 'in', ['submit', 'accept']),
                ]).mapped('assignment_id').ids
            )
            pending_hw_count = len(
                pending_asgs.filtered(lambda a: a.id not in submitted_asg_ids)
            )
            metrics = {
                "gpa": gpa,
                "pending_homework": pending_hw_count
            }

        return request.make_json_response({
            "is_admin": is_admin,
            "is_teacher": bool(faculty),
            "is_student": bool(student),
            "date": date_str,
            "metrics": metrics,
            "next_lesson": next_lesson,
            **self._dashboard_feed(user, is_admin, faculty, student, sessions,
                                   date_val, child=child,
                                   force_role='teacher' if scope == 'mine'
                                   else None, quarter=quarter),
        })

    # --- ЛЕНТА ДНЯ (вариант A) ---------------------------------------------

    def _dashboard_feed(self, user, is_admin, faculty, student, sessions,
                        date_val, child=None, force_role=None, quarter=None):
        """Лента дня: уроки с бейджами + роль-специфичные блоки.

        Общий агрегат для ученика/родителя, учителя и админа (макеты
        design/dashboard-variants.html и dashboard-teacher-admin.html).
        Все чтения через sudo с жёсткой ролевой фильтрацией (IDOR по
        построению): ученик — только свои оценки/ДЗ своего класса,
        учитель — только свои уроки/задания.

        child (режим «ребёнок»): блоки ученика считаются по выбранному
        ребёнку — роль аккаунта (учитель) не переключает ветку.
        force_role='teacher': у админа-родителя в «Моих уроках» ветка
        учителя, хотя _get_user_students вернул бы 'admin' (админ-проверка
        в нём первая) — иначе лента уехала бы в админские блоки школы.
        """
        now = _school_now()
        role, own_students = _get_user_students(user)
        if child is not None:
            role, own_students = 'student', child
        elif force_role == 'teacher':
            role, own_students = 'teacher', request.env['op.student'].browse()
        # Четверть главной: та же, что на экране «Задания» (текущая, а в
        # каникулы — предыдущая). Один дефолт на все экраны.
        q_map, current_q, home_q, home_term = self._hw_quarter_scope(quarter)
        avatar_map = self._faculty_avatar_map(sessions) if request.session.uid else {}

        # --- Лента уроков (все роли) ---
        sheets_map = {}
        if sessions:
            sheets_map = {
                s.session_id.id: s for s in request.env[
                    'op.attendance.sheet'].sudo().search(
                    [('session_id', 'in', sessions.ids)])
            }
        lessons_feed = []
        numbers = self._lesson_numbers(sessions)
        for l in sessions:
            sheet = sheets_map.get(l.id)
            unfilled = bool(sheet) and any(
                not ln.attendance_type_id for ln in sheet.attendance_line)
            hw = (sheet.lesson_homework or '').strip() if sheet else ''
            lessons_feed.append({
                "id": l.id,
                "sheet_id": sheet.id if sheet else None,
                "subject": l.subject_id.name if l.subject_id else "Урок",
                "batch": self._batch_short(l.batch_id.name) if l.batch_id else "",
                "faculty": self._faculty_name(l.faculty_id),
                "faculty_avatar": avatar_map.get(l.faculty_id.id, ''),
                "room": l.classroom_id.sudo().name if l.classroom_id else "",
                "timing": l.timing or "",
                # Номер пары по сетке звонков (LIN-6) — как в /api/timetable.
                "num": numbers.get(l.id),
                "start": str(l.start_datetime) if l.start_datetime else "",
                "end": str(l.end_datetime) if l.end_datetime else "",
                "is_now": bool(
                    l.start_datetime and l.end_datetime
                    and l.start_datetime <= now <= l.end_datetime
                    and l.state not in ('cancel', 'done')),
                "journal_unfilled": unfilled,
                "homework": hw,
            })

        feed = {"lessons": lessons_feed, "slots": self._bell_slots()}

        # --- Ученик / родитель: последние оценки + ДЗ ---
        # Блок на главной называется «Последние оценки», поэтому берём
        # НЕ только сегодня: иначе после 18:00 блок пустеет, хотя оценки
        # сегодня уже выставлены (жалоба Миши 2026-09-26). Окно — последние
        # 14 дней, порядок «свежие сверху», максимум 5 строк (Миша, 2026-09-26).
        if role in ('student', 'parent') and own_students:
            recent_lines = request.env['op.attendance.line'].sudo().search([
                ('student_id', 'in', own_students.ids),
                ('attendance_date', '>=', date_val - timedelta(days=14)),
                ('attendance_date', '<=', date_val),
            ], order='attendance_date desc, id desc')
            grades_today = []
            for ln in recent_lines:
                grades = [int(g) for g in (ln.grade_1, ln.grade_2)
                          if g and g > 0]
                sub = ln.hw_sub_line_id
                if sub:
                    grades += [int(g) for g in (sub.marks, sub.marks_2)
                               if g and g > 0]
                if not grades:
                    continue
                grades_today.append({
                    "grades": grades,
                    "subject": ln.subject_id.name if ln.subject_id else "",
                    "comment": ln.remark or ln.lesson_topic or "",
                    "date": str(ln.attendance_date),
                })
                if len(grades_today) >= 5:
                    break
            feed["grades_today"] = grades_today
            # Главная живёт в той же четверти, что и «Задания»: текущая,
            # а в каникулы — предыдущая (единый дефолт для всех экранов).
            feed["homework"] = self._student_homework_feed(
                own_students, now, quarter=home_q)

        # --- Учитель/админ: задано моими уроками -------------------------
        # Админ (Макарова) не имеет faculty — role 'admin' из _get_user_students.
        # Решение (утверждено): админ видит ДЗ ВСЕЙ школы (те же поля, плюс
        # имя преподавателя — фронт группирует в аккордеон по учителям);
        # учитель — только свои (фронт группирует по классам).
        if role in ('teacher', 'admin'):
            # «Журналы к заполнению» — только учителю (у админа свой блок
            # «Требует внимания» по всей школе).
            if role == 'teacher':
                to_fill = []
                for l in sessions:
                    sheet = sheets_map.get(l.id)
                    if sheet and any(
                            not ln.attendance_type_id
                            for ln in sheet.attendance_line):
                        to_fill.append({
                            "sheet_id": sheet.id,
                            "subject": l.subject_id.name if l.subject_id else "",
                            "batch": self._batch_short(l.batch_id.name) if l.batch_id else "",
                            "timing": l.timing or "",
                            "room": l.classroom_id.sudo().name or "",
                            "students": len(sheet.attendance_line),
                        })
                feed["journals_to_fill"] = to_fill

        # --- Учитель/админ: сводка ДЗ для табло на главной --------------
        # Полные списки и проверка — на вкладке «Задания»
        # (GET /api/teacher_homework); здесь только счётчики. Сегменты те же,
        # что на вкладке: К проверке / Выдано / Проверено (без «активных»).
        if role in ('teacher', 'admin'):
            asg_domain = [('state', 'in', ('publish', 'finish'))]
            if role == 'teacher':
                asg_domain.append(('faculty_id', '=', faculty.id))
            hw_asgs = request.env['op.assignment'].sudo().search(asg_domain)
            if home_term:
                _sum_numbers = self._hw_quarter_numbers(hw_asgs, q_map)
                hw_asgs = hw_asgs.filtered(
                    lambda a, n=_sum_numbers: n.get(a.id) == home_q)
            # Точная сегментация вкладки «Задания» (TeacherHomeworkPage) —
            # теперь по полю x_hw_state (assignment_hw_stats.py): формула
            # сегментации живёт в модели, одной и той же и для миниаппа, и
            # для ПК-списка из смарт-кнопки журнала.
            review = issued = checked = 0
            for st in hw_asgs.mapped('x_hw_state'):
                if st == 'review':
                    review += 1
                elif st == 'issued':
                    issued += 1
                else:
                    checked += 1
            feed["hw_summary"] = {
                "to_review": review,
                "issued": issued,
                "checked": checked,
            }

        # --- Админ: полоса цифр + требует внимания ---
        if role == 'admin':
            all_sheets = list(sheets_map.values())
            unfilled_sheets = [s for s in all_sheets if any(
                not ln.attendance_type_id for ln in s.attendance_line)]
            morning_passed = sum(
                1 for s in unfilled_sheets
                if s.session_id.end_datetime and s.session_id.end_datetime < now)
            alerts = []
            if unfilled_sheets:
                alerts.append({
                    "kind": "journals",
                    "count": len(unfilled_sheets),
                    "morning_passed": morning_passed,
                })
            feed["admin_stats"] = {
                "lessons_today": len(sessions),
                "batches_today": len(sessions.mapped('batch_id')),
                "journals_unfilled": len(unfilled_sheets),
            }
            feed["alerts"] = alerts

        # Мета четвертей для шторки фильтров главной — тот же контракт,
        # что у «Заданий» и «Оценок».
        feed["quarter"] = home_q
        feed["current_quarter"] = current_q
        feed["quarters"] = [{"q": i, "name": q_map[i].name}
                            for i in sorted(q_map)]
        return feed

    def _hw_quarter_scope(self, quarter=None):
        """(q_map, current_q, chosen_q, term) для ленты заданий.

        q_map — {1..4: op.academic.term} текущего учебного года (логика
        _get_quarter_terms). quarter=None/'': берём текущую четверть (как в
        «Оценках»). Мусорное/чужое значение тоже сводим к текущей.
        """
        q_map = self._get_quarter_terms()
        if not q_map:
            return {}, None, None, None
        current_q = self._get_current_quarter(q_map)
        # 'all' — явный запрос «без фильтра по четверти» (вход в список из
        # журнала урока: ДЗ урока может быть в прошлой четверти).
        if quarter in ('all', '0'):
            return q_map, current_q, None, None
        try:
            chosen = int(quarter) if quarter not in (None, '') else current_q
        except (TypeError, ValueError):
            chosen = current_q
        if chosen not in q_map:
            chosen = current_q
        return q_map, current_q, chosen, q_map[chosen]

    def _hw_quarter_numbers(self, asgs, q_map, sheets=None):
        """{assignment.id: номер четверти или None}.

        Основной источник — четверть листа журнала (term_id), из которого
        задание выдано. Задания, созданные вне журнала (ПК-форма), размечаем
        по сроку сдачи; если срок попал в каникулы между четвертями — по
        дате создания.
        """
        if not asgs:
            return {}
        if sheets is None:
            sheets = request.env['op.attendance.sheet'].sudo().search(
                [('homework_assignment_id', 'in', asgs.ids)])
        term_to_q = {term.id: q for q, term in q_map.items()}
        sheet_q = {}
        for sheet in sheets:
            if sheet.term_id and sheet.term_id.id in term_to_q:
                sheet_q.setdefault(
                    sheet.homework_assignment_id.id, term_to_q[sheet.term_id.id])
        numbers = {}
        for a in asgs:
            if a.id in sheet_q:
                numbers[a.id] = sheet_q[a.id]
                continue
            ref = a.submission_date or a.create_date
            if not ref:
                numbers[a.id] = None
                continue
            d = ref.date()
            q = next(
                (q for q, term in q_map.items()
                 if term.term_start_date <= d <= term.term_end_date), None)
            if q is None:
                # Каникулы между четвертями (и всё, что после последней):
                # относим к последней НАЧАВШЕЙСЯ — иначе задание не видно
                # ни в одной четверти. Логика как в _get_current_quarter.
                started = [n for n, term in q_map.items()
                           if term.term_start_date <= d]
                q = max(started) if started else min(q_map)
            numbers[a.id] = q
        return numbers

    def _student_homework_feed(self, own_students, now, quarter=None):
        """ДЗ ученика/родителя: опубликованные задания его классов с
        состоянием сдачи. Используется в ленте главной и вкладке «Задания».
        Без временного окна (решено 2026-09-19): лента фильтруется по смыслу
        статуса, а не по дате — несданное висит, пока не сдано.

        quarter — номер четверти (1..4): вкладка «Задания» открывается на
        текущей четверти (фильтр с 2026-11). None = без фильтра (лента
        главной показывает всё, как раньше).

        now — школьный момент (naive datetime).
        """
        batches = own_students.mapped('active_batch_id')
        now_server = fields.Datetime.now()
        # submission_date хранится в UTC: просрочку считаем по UTC-«сейчас»,
        # а не по школьному Moscow-naive now (иначе просрочка на 3 ч раньше).
        domain = [
            ('state', '=', 'publish'),
            ('batch_id', 'in', batches.ids),
        ]
        asgs = request.env['op.assignment'].sudo().search(
            domain, order='submission_date asc')
        # Журналы нужны дважды: для четверти задания и для темы урока.
        # Один поиск на оба использования (раньше sheets искались дважды,
        # второй перезаписывал переменную после фильтра).
        sheets = request.env['op.attendance.sheet'].sudo().search([
            ('homework_assignment_id', 'in', asgs.ids)])
        if quarter:
            q_map, _current_q, chosen_q, term = self._hw_quarter_scope(quarter)
        else:
            q_map, chosen_q, term = {}, None, None
        if term:
            numbers = self._hw_quarter_numbers(asgs, q_map, sheets)
            asgs = asgs.filtered(lambda a, n=numbers: n.get(a.id) == chosen_q)
            sheets = sheets.filtered(
                lambda s: s.homework_assignment_id in asgs)
        topic_map = {s.homework_assignment_id.id: s.lesson_topic for s in sheets}
        subs = request.env['op.assignment.sub.line'].sudo().search([
            ('assignment_id', 'in', asgs.ids),
            ('student_id', 'in', own_students.ids),
        ])
        sub_map = {s.assignment_id.id: s for s in subs}
        # can_submit: ученик из allocation (родитель сдаёт false).
        hw_items = []
        for a in asgs:
            hw_items.append(self._hw_item_payload(
                a, sub_map.get(a.id), topic_map.get(a.id, ''), now_server))
        return hw_items

    @staticmethod
    def _hw_item_payload(a, sub, topic, now_server):
        """Один элемент ленты ДЗ — общий формат вкладки «Заданий»,
        ленты главной и экрана одного задания. sub — строка сдачи
        ученика (или None), topic — тема урока из журнала."""
        return {
                "id": a.id,
                "subject": a.subject_id.name if a.subject_id else "",
                # Тема урока из журнала, создавшего задание.
                "topic": topic,
                # Дата выдачи — issued_date из linked grading_assignment.
                "issued_at": str(a.grading_assignment_id.issued_date)
                             if a.grading_assignment_id and a.grading_assignment_id.issued_date else "",
                # Цвет предмета (пастель) — Integer из op.subject, тот же,
                # что использует web-календарь расписания (color="color").
                "subject_color": a.subject_id.color if a.subject_id else 0,
                "task": tools.html2plaintext(a.description) or a.name,
                "due": str(a.submission_date) if a.submission_date else "",
                # Просрочка по UTC now_server, не по Moscow-naive now.
                "overdue": bool(a.submission_date and a.submission_date < now_server),
                "answer_required": a.answer_required,
                "state": sub.state if sub else 'none',
                "answer": (sub.note or '') if sub else '',
                "mark": (int(sub.marks) if sub and sub.marks else None),
                "mark_2": (int(sub.marks_2) if sub and sub.marks_2 else None),
                "teacher_note": (sub.teacher_note or '') if sub else '',
                # id строки сдачи — эндпоинт чата переписки по сдаче.
                "sub_id": sub.id if sub else None,
                "submitted_at": str(sub.submission_date) if sub else '',
                "late": bool(sub and a.submission_date
                             and sub.submission_date > a.submission_date),
                # Материалы задания (вложения учителя) с одноразовыми
                # ссылками (24 ч) — как вложения сдач в /submissions.
                "materials": a._hw_material_payload(),
        }

    @http.route("/rost_max/api/homework", type="http", auth="public", methods=["GET"])
    def api_homework_list(self, child_id=None, quarter=None, **kw):
        """API: вкладка «Задания» — ученику/родителю его ДЗ со статусами
        сдачи (тот же формат элементов, что homework в ленте главной).

        child_id (режим «ребёнок»): ДЗ выбранного ребёнка; доступно и
        учителю-родителю.

        quarter: номер четверти; без параметра открывается текущая
        (фильтр по четвертям на экране «Задания»).
        """
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response({"error": "Unauthorized"}, status=401)

        user = request.env.user
        child, err = _resolve_child(user, child_id)
        if err:
            return err
        role, own_students = _get_user_students(user)
        if child is not None:
            own_students = child
        elif role not in ('student', 'parent') or not own_students:
            return request.make_json_response(
                {"error": "Доступно только ученику и родителю"}, status=403)

        q_map, current_q, chosen_q, _term = self._hw_quarter_scope(quarter)
        return request.make_json_response({
            "homework": self._student_homework_feed(
                own_students, _school_now(), quarter=chosen_q),
            "quarter": chosen_q,
            "current_quarter": current_q,
            "quarters": [{"q": i, "name": q_map[i].name}
                         for i in sorted(q_map)],
        })

    @http.route("/rost_max/api/homework/<int:assignment_id>",
                type="http", auth="public", methods=["GET"])
    def api_homework_one(self, assignment_id, child_id=None, **kw):
        """API: одно задание по id — тот же формат элемента, что в ленте
        «Заданий». Экран «Оценки -> тап по строке ДЗ»: карточка задания
        открывается прямо в детализации, без прыжка на вкладку.

        Доступ тот же, что у списка: ученик/родитель (+ режим «ребёнок»),
        задание — опубликованное и из класса ученика, иначе 404.
        """
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response({"error": "Unauthorized"}, status=401)

        user = request.env.user
        child, err = _resolve_child(user, child_id)
        if err:
            return err
        role, own_students = _get_user_students(user)
        if child is not None:
            own_students = child
        elif role not in ('student', 'parent') or not own_students:
            return request.make_json_response(
                {"error": "Доступно только ученику и родителю"}, status=403)

        a = request.env['op.assignment'].sudo().browse(assignment_id)
        if not a.exists() or a.state != 'publish':
            return request.make_json_response({"error": "Not found"}, status=404)
        # Задание обязано быть из класса ученика: id-энумерация чужих
        # классов не должна раскрывать содержимое.
        if a.batch_id.id not in own_students.mapped('active_batch_id').ids:
            return request.make_json_response({"error": "Not found"}, status=404)

        sub = request.env['op.assignment.sub.line'].sudo().search([
            ('assignment_id', '=', a.id),
            ('student_id', 'in', own_students.ids),
        ], limit=1)
        sheet = request.env['op.attendance.sheet'].sudo().search([
            ('homework_assignment_id', '=', a.id)], limit=1)
        item = self._hw_item_payload(
            a, sub, sheet.lesson_topic or '', fields.Datetime.now())
        return request.make_json_response({"homework": item})

    @staticmethod
    def _batch_short(name):
        """«5А  2026/2027» -> «5А»: отбрасываем учебный год в имени класса."""
        return re.sub(r'\s*\d{4}/\d{4}\s*$', '', name or '').strip()

    @staticmethod
    def _faculty_name(f):
        if not f:
            return ""
        return f"{f.last_name or ''} {f.first_name or ''} {f.middle_name or ''}".strip()


    # --- ДЗ: сдача ученика + проверка учителем -----------------------------

    @http.route("/rost_max/api/homework/<int:assignment_id>/submit",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_homework_submit(self, assignment_id, **kw):
        """API: ученик сдаёт ДЗ -> op.assignment.sub.line в state submit.

        Строка сдачи ОДНА на задание: повторная сдача (доработка после
        change/reject) обновляет ту же строку и возвращает её в submit.
        Родителям сдача запрещена (та же семантика, что в core). Ответ
        обязателен, если у задания флаг answer_required.
        """
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        role, own_students = _get_user_students(user)
        if role != 'student' or not own_students:
            return request.make_json_response(
                {"error": "Сдавать может только ученик"}, status=403)
        student = own_students[0]

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)

        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists() or asg.state != 'publish':
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)

        # IDOR-защита: сдавать может только ученик из allocation задания
        if student not in asg.allocation_ids:
            return request.make_json_response(
                {"error": "Вам не назначено это задание"}, status=403)

        answer = (body.get('answer') or '').strip()
        if asg.answer_required and not answer:
            return request.make_json_response(
                {"error": "Ответ обязателен"}, status=400)

        # Вложения: base64 в JSON — валидация в общем хелпере _clean_hw_files.
        clean_files, err = _clean_hw_files(body.get('files') or [])
        if err:
            return err

        sub = request.env['op.assignment.sub.line'].sudo().search([
            ('assignment_id', '=', asg.id),
            ('student_id', '=', student.id),
        ], limit=1)
        vals = {
            'state': 'submit',
            'submission_date': fields.Datetime.now(),
        }
        if answer:
            # Char, не Html: plain text, экранирование не требуется
            vals['note'] = answer
        if sub:
            sub.write(vals)
        else:
            sub = request.env['op.assignment.sub.line'].sudo().create(dict(
                vals, assignment_id=asg.id, student_id=student.id))
        if clean_files:
            sub._hw_store_attachments(clean_files)
        # Ответ — сообщение ученика в чате сдачи (в мокапе C это первый
        # пузырь справа). note остаётся в поле для журналов/отчётов.
        # Файлы сдачи линкуем к сообщению: Chatter на ПК и лента миниаппа
        # показывают их настоящими превью (many2many_binary умеет только
        # иконку mime-типа).
        if answer or clean_files:
            hw_atts = request.env['ir.attachment'].sudo().search([
                ('res_model', '=', sub._name),
                ('res_id', '=', sub.id),
                ('res_field', '=', 'hw_attachment'),
            ], order='id asc')
            _hw_post_chat(sub, answer,
                          attachment_ids=hw_atts.ids)

        return request.make_json_response({"success": True})

    @http.route("/rost_max/api/homework/<int:assignment_id>/materials",
                type="http", auth="public", methods=["GET"])
    def api_homework_materials(self, assignment_id):
        """API: материалы задания (вложения учителя) — ученику/родителю
        из allocation, автору и админу."""
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists():
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)

        is_admin = user.has_group('base.group_system')
        role, own_students = _get_user_students(user)
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)
        allowed = is_admin or (faculty and asg.faculty_id == faculty) or (
            role in ('student', 'parent') and own_students
            and own_students & asg.allocation_ids)
        if not allowed:
            return request.make_json_response(
                {"error": "Нет доступа к заданию"}, status=403)

        return request.make_json_response({
            "materials": asg._hw_material_payload(),
        })

    @http.route("/rost_max/api/homework/<int:assignment_id>/materials",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_homework_materials_set(self, assignment_id):
        """API: учитель прикрепляет материалы задания (замена пачкой).

        Тот же формат files, что в /submit; пишет только автор задания
        или админ. Материалы видны ученикам задания в миниаппе.
        """
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)

        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists():
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)
        if not is_admin and (not faculty or asg.faculty_id != faculty):
            return request.make_json_response(
                {"error": "Доступно только автору задания"}, status=403)

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)

        clean_files, err = _clean_hw_files(body.get('files') or [])
        if err:
            return err
        # append: фронт шлёт только новые файлы — замена набора затирала бы
        # ранее загруженные.
        asg._hw_store_attachments(clean_files, replace=False)
        return request.make_json_response({
            "success": True,
            "materials": asg._hw_material_payload(),
        })

    @http.route("/rost_max/api/homework/<int:assignment_id>/materials/delete",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_homework_materials_delete(self, assignment_id):
        """API: удалить ОДИН материал задания (ошибочно загруженный файл).

        Права те же, что у прикрепления: автор задания или админ — иначе
        учитель чужого задания (или ученик) снёс бы чужие материалы.
        Вложение обязано принадлежать ИМЕННО этому заданию: иначе по
        переданному id можно было бы удалить файл из чужого задания,
        зная его id. Само вложение удаляется физически (unlink), а не
        просто убирается из many2many — иначе файл остался бы в БД сиротой.
        """
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)

        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists():
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)
        if not is_admin and (not faculty or asg.faculty_id != faculty):
            return request.make_json_response(
                {"error": "Доступно только автору задания"}, status=403)

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)

        att_id = body.get('attachment_id')
        try:
            att_id = int(att_id)
        except (TypeError, ValueError):
            return request.make_json_response(
                {"error": "Не указан файл"}, status=400)

        att = asg.material_ids.filtered(lambda a: a.id == att_id)
        if not att:
            # Нет среди материалов этого задания — либо опечатка, либо
            # попытка удалить чужое вложение. Отвечаем 404, разницы
            # пользователю знать не нужно.
            return request.make_json_response(
                {"error": "Файл не найден среди материалов задания"}, status=404)

        # Токены на удалённое вложение cascade-ятся (ondelete='cascade'),
        # так что «протухшие» ссылки на него перестают работать.
        att.sudo().unlink()

        # Удалён ПОСЛЕДНИЙ материал фоточного ДЗ — задание становится
        # пустым мусором, а на уроке остаётся заглушка «Домашнее задание
        # (фото)», которую никто не писал. Правило сноса живёт в модели
        # (hw_drop_empty_photo_assignment) — там его и проверяют. Собственный
        # текст учителя не трогаем: удаление фото не отменяет ДЗ с описанием.
        empty_assignment = False
        if not asg.material_ids:
            sheet = request.env['op.attendance.sheet'].sudo().search([
                ('homework_assignment_id', '=', asg.id)], limit=1)
            if sheet and hasattr(
                    type(sheet), 'hw_drop_empty_photo_assignment'):
                empty_assignment = sheet.hw_drop_empty_photo_assignment()
            elif not sheet:
                # Задание без журнала (создано вне урока) — просто сносим.
                empty_assignment = True
                asg.unlink()

        return request.make_json_response({
            "success": True,
            "materials": asg._hw_material_payload() if asg.exists() else [],
            "assignment_removed": empty_assignment,
        })

    @http.route("/rost_max/api/homework/<int:assignment_id>/submissions",
                type="http", auth="public", methods=["GET"])
    def api_homework_submissions(self, assignment_id, **kw):
        """API: сдачи класса по заданию — только автору задания и админу."""
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)

        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists():
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)
        if not is_admin and (not faculty or asg.faculty_id != faculty):
            return request.make_json_response(
                {"error": "Доступно только автору задания"}, status=403)

        students = []
        for st in asg.allocation_ids:
            sub = request.env['op.assignment.sub.line'].sudo().search([
                ('assignment_id', '=', asg.id),
                ('student_id', '=', st.id),
            ], limit=1)
            # Вложения: одноразовые токены на скачивание. Ссылка
            # /rost_max/hw_att/<token> отдаёт файл только владельцу
            # токена в таблице; токен живёт 24 часа.
            attachments = []
            if sub:
                atts = request.env['ir.attachment'].sudo().search([
                    ('res_model', '=', 'op.assignment.sub.line'),
                    ('res_id', '=', sub.id),
                    ('res_field', '=', 'hw_attachment'),
                ], order='id asc')
                for att in atts:
                    token = request.env['hw.attachment.token'].sudo().create({
                        'attachment_id': att.id,
                    })
                    attachments.append({
                        'name': att.name or 'attachment',
                        'mimetype': att.mimetype or '',
                        'url': '/rost_max/hw_att/%s' % token.token,
                    })
            name = ("%s %s" % (
                st.last_name or '', st.first_name or '')).strip()
            # Фото ученика: image_128 stored (в domain годится только он),
            # ссылка — avatar_1920, как в журнале урока. Нет фото — '' (инициал).
            avatar = ('/web/image/op.student/%s/avatar_1920' % st.id) if st.image_128 else ''
            students.append({
                "avatar": avatar,
                # id строки сдачи (op.assignment.sub.line) — именно его
                # принимает /review в <sub_id>. НЕ путать с student_id!
                "sub_id": sub.id if sub else None,
                "student_id": st.id,
                "name": name,
                "state": sub.state if sub else 'none',
                "answer": (sub.note or '') if sub else '',
                "mark": (int(sub.marks) if sub and sub.marks else None),
                "mark_2": (int(sub.marks_2) if sub and sub.marks_2 else None),
                "submitted_at": str(sub.submission_date) if sub else '',
                "late": bool(sub and asg.submission_date
                             and sub.submission_date > asg.submission_date),
                "teacher_note": (sub.teacher_note or '') if sub else '',
                "attachments": attachments,
            })
        # Несдавшие — в конец списка
        students.sort(key=lambda s: (
            s['state'] == 'none', s['name']))
        # История сдачи из mail-трекинга sub.line (state tracking=True):
        # последовательность переходов с таймстампами. Метки совпадают с
        # фронтовыми STATE_LABEL.
        sub_ids = [s['sub_id'] for s in students if s['sub_id']]
        messages = request.env['mail.message'].sudo().search_read(
            [('model', '=', 'op.assignment.sub.line'),
             ('res_id', 'in', sub_ids)],
            fields=['res_id', 'date'], order='date asc')
        tracking = request.env['mail.tracking.value'].sudo().search_read(
            [('mail_message_id', 'in', [m['id'] for m in messages])],
            fields=['mail_message_id', 'field_id', 'old_value_char',
                    'new_value_char'])
        # field_id -> имя поля (field_info пуст у core-трекинга)
        field_ids = list({t['field_id'][0] for t in tracking if t['field_id']})
        field_names = {
            f['id']: f['name']
            for f in request.env['ir.model.fields'].sudo().browse(field_ids)
        } if field_ids else {}
        track_by_msg = {}
        for t in tracking:
            fname = field_names.get(t['field_id'][0]) if t['field_id'] else None
            if fname == 'state':
                # search_read отдаёт M2O как (id, display_name) — берём [0]
                track_by_msg.setdefault(t['mail_message_id'][0], []).append(t)
        # Русские метки состояний из core-Selection (old/new_value_char
        # хранит уже переведённые лейблы).
        for s in students:
            history = []
            if s['sub_id']:
                for m in messages:
                    if m['res_id'] != s['sub_id']:
                        continue
                    for t in track_by_msg.get(m['id'], []):
                        new_label = t['new_value_char']
                        if not history or history[-1]['label'] != new_label:
                            history.append({
                                # search_read отдаёт date как datetime — приводим к 'YYYY-MM-DD'
                                'date': str(m['date'])[:10],
                                'label': new_label,
                            })
                        break
            s['history'] = history
        return request.make_json_response({
            "assignment": {
                "id": asg.id,
                "subject": asg.subject_id.name or '',
                "task": tools.html2plaintext(asg.description) or asg.name,
                "due": str(asg.submission_date) if asg.submission_date else '',
                "answer_required": asg.answer_required,
            },
            "students": students,
        })

    @http.route("/rost_max/api/homework/submission/<int:sub_id>/messages",
                type="http", auth="public", methods=["GET"])
    def api_hw_sub_messages(self, sub_id, child_id=None, **kw):
        """API: лента чата сдачи (сообщения + статус-события)."""
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)
        sub = request.env['op.assignment.sub.line'].sudo().browse(sub_id)
        if not sub.exists():
            return request.make_json_response(
                {"error": "Сдача не найдена"}, status=404)
        err, _side = _hw_sub_access(sub, want_post=False)
        if err:
            return err
        user = request.env.user
        child, cerr = _resolve_child(user, child_id)
        if cerr:
            return cerr
        role, own_students = _get_user_students(user)
        # viewer: чьи сообщения в чате «свои» (справа). В режиме ребёнка —
        # выбранный ребёнок, не сам родитель.
        viewer = (child.id if child is not None
                  else own_students[:1].id or None)
        return request.make_json_response({
            "sub_id": sub.id,
            "can_post": role in ('student', 'admin', 'teacher'),
            "feed": _hw_sub_feed(sub, viewer),
        })

    @http.route("/rost_max/api/homework/submission/<int:sub_id>/messages",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_hw_sub_message_post(self, sub_id, **kw):
        """API: сообщение в чат сдачи (текст и/или вложения base64,
        те же лимиты, что у сдач: ≤5 файлов, ≤10 МБ, фото/PDF)."""
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)
        sub = request.env['op.assignment.sub.line'].sudo().browse(sub_id)
        if not sub.exists():
            return request.make_json_response(
                {"error": "Сдача не найдена"}, status=404)
        err, _side = _hw_sub_access(sub, want_post=True)
        if err:
            return err
        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)
        text = (body.get('text') or '').strip()
        raw_files = body.get('files') or []
        clean_files, ferr = _clean_hw_files(raw_files)
        if ferr:
            return ferr
        if not text and not clean_files:
            # files был, но после валидации пуст (нет b64 / битые записи) —
            # сообщаем об ошибке явно, а не молча отправляя только текст.
            if raw_files:
                return request.make_json_response(
                    {"error": "Не удалось прочитать вложение"}, status=400)
            return request.make_json_response(
                {"error": "Пустое сообщение"}, status=400)
        _hw_post_chat(sub, text, clean_files)
        role, own_students = _get_user_students(request.env.user)
        viewer = own_students[:1].id or None
        return request.make_json_response({
            "success": True,
            "feed": _hw_sub_feed(sub, viewer),
        })

    @http.route("/rost_max/api/homework/submission/<int:sub_id>/review",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_homework_review(self, sub_id, **kw):
        """API: учитель принимает (accept) или возвращает на доработку
        (change) конкретную сдачу. Пишет только автор задания/админ."""
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)

        sub = request.env['op.assignment.sub.line'].sudo().browse(sub_id)
        if not sub.exists():
            return request.make_json_response(
                {"error": "Сдача не найдена"}, status=404)
        if not is_admin and (not faculty
                             or sub.assignment_id.faculty_id != faculty):
            return request.make_json_response(
                {"error": "Доступно только автору задания"}, status=403)

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)
        action = body.get('action')
        if action not in ('accept', 'change'):
            return request.make_json_response(
                {"error": "action должен быть accept|change"}, status=400)

        vals = {'state': 'accept' if action == 'accept' else 'change'}
        # Комментарий затирается только ЯВНОЙ очисткой: пустое поле в
        # запросе (фронт всегда шлёт teacher_note) не должно стирать
        # ранее написанный текст при повторном «Принять» (кейс Макаровой
        # 2026-10-21: комментарий потерялся после второго accept).
        # teacher_note_clear=1 — явная очистка (кнопка «Очистить
        # комментарий»): стирает поле, даже если teacher_note не прислали.
        # Ключ teacher_note в теле может отсутствовать: фронт шлёт
        # undefined, а JSON.stringify такие значения выбрасывает.
        note_val = (body.get('teacher_note') or '').strip()
        if body.get('teacher_note_clear'):
            vals['teacher_note'] = False
        elif note_val:
            vals['teacher_note'] = note_val
        for key, field in (('mark', 'marks'), ('mark_2', 'marks_2')):
            val, err = _hw_parse_mark(body, key)
            if err:
                return request.make_json_response({"error": err}, status=400)
            if val is not None:
                vals[field] = val
        sub.write(vals)
        # Комментарий учителя дублируем в чат сдачи: в мокапе C он живёт
        # пузырём учителя, а не отдельной строкой под лентой.
        note = vals.get('teacher_note')
        if note:
            _hw_post_chat(sub, note)
        return request.make_json_response({"success": True})

    @http.route("/rost_max/api/homework/<int:assignment_id>/review_student",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_homework_review_student(self, assignment_id, **kw):
        """API: приём ДЗ БЕЗ сдачи (ответ устно / в тетради на уроке).
        Создаёт строку сдачи сразу с итоговым состоянием (или правит
        существующую). Пишет только автор задания/админ."""
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)

        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists():
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)
        if not is_admin and (not faculty or asg.faculty_id != faculty):
            return request.make_json_response(
                {"error": "Доступно только автору задания"}, status=403)

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)
        action = body.get('action')
        if action not in ('accept', 'change'):
            return request.make_json_response(
                {"error": "action должен быть accept|change"}, status=400)

        student = request.env['op.student'].sudo().browse(
            body.get('student_id'))
        if not student.exists() or student not in asg.allocation_ids:
            return request.make_json_response(
                {"error": "Ученик не назначен на задание"}, status=403)

        sub = request.env['op.assignment.sub.line'].sudo().search([
            ('assignment_id', '=', asg.id),
            ('student_id', '=', student.id),
        ], limit=1)

        vals = {'state': 'accept' if action == 'accept' else 'change'}
        # Как в /review: пустой teacher_note не стирает ранее написанный
        # комментарий — только явный teacher_note_clear.
        note_val = (body.get('teacher_note') or '').strip()
        if body.get('teacher_note_clear'):
            vals['teacher_note'] = False
        elif note_val:
            vals['teacher_note'] = note_val
        for key, field in (('mark', 'marks'), ('mark_2', 'marks_2')):
            val, err = _hw_parse_mark(body, key)
            if err:
                return request.make_json_response({"error": err}, status=400)
            if val is not None:
                vals[field] = val
        if sub:
            sub.write(vals)
        else:
            # Приём без сдачи: дата сдачи = сейчас, answer_required не
            # соблюдается намеренно (ответ был устно/в тетради).
            request.env['op.assignment.sub.line'].sudo().create(dict(
                vals, assignment_id=asg.id, student_id=student.id,
                submission_date=fields.Datetime.now()))
            sub = request.env['op.assignment.sub.line'].sudo().search([
                ('assignment_id', '=', asg.id),
                ('student_id', '=', student.id)], limit=1)
        note = vals.get('teacher_note')
        if note and sub:
            _hw_post_chat(sub, note)
        return request.make_json_response({"success": True})

    @http.route("/rost_max/api/homework/<int:assignment_id>/review_bulk",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_homework_review_bulk(self, assignment_id, **kw):
        """API: массовый приём — «Принять всем» из шторки. Логика на строку
        та же, что в /review_student (создание сдачи при приёме без сдачи).
        overwrite=False: строки с state=accept не трогаем. mark не задан —
        оценку не пишем и существующую не стираем."""
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)

        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists():
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)
        if not is_admin and (not faculty or asg.faculty_id != faculty):
            return request.make_json_response(
                {"error": "Доступно только автору задания"}, status=403)

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)

        overwrite = bool(body.get('overwrite'))
        clear = bool(body.get('clear'))
        note = (body.get('teacher_note') or '').strip()
        marks_vals = {}
        for key, field in (('mark', 'marks'), ('mark_2', 'marks_2')):
            val, err = _hw_parse_mark(body, key)
            if err:
                return request.make_json_response({"error": err}, status=400)
            if val is not None:
                marks_vals[field] = val

        SubLine = request.env['op.assignment.sub.line'].sudo().with_context(
            hw_skip_stats_recalc=True)
        done = 0
        if clear:
            subs = SubLine.search([
                ('assignment_id', '=', asg.id),
                ('student_id', 'in', asg.allocation_ids.ids),
            ])
            if subs:
                subs.write({'marks': 0, 'marks_2': 0, 'teacher_note': False})
                done = len(subs)
            # Один пересчёт агрегатов на весь батч (см. hw_skip_stats_recalc).
            subs._rost_recalc_attendance_stats()
            return request.make_json_response({"success": True, "updated": done})

        written_subs = SubLine.browse()
        for st in asg.allocation_ids:
            sub = SubLine.search([
                ('assignment_id', '=', asg.id),
                ('student_id', '=', st.id),
            ], limit=1)
            if sub.state == 'accept' and not overwrite:
                continue
            vals = {'state': 'accept'}
            vals.update(marks_vals)
            if note:
                vals['teacher_note'] = note
            if sub:
                sub.write(vals)
                written_subs |= sub
            else:
                written_subs |= SubLine.create(dict(
                    vals, assignment_id=asg.id, student_id=st.id,
                    submission_date=fields.Datetime.now()))
            done += 1
        # Один пересчёт агрегатов на весь батч (см. hw_skip_stats_recalc).
        written_subs._rost_recalc_attendance_stats()
        return request.make_json_response({"success": True, "updated": done})

    @http.route("/rost_max/api/homework/<int:assignment_id>/save_marks",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_homework_save_marks(self, assignment_id, **kw):
        """API: пакетное сохранение оценок ДЗ — одна кнопка «Сохранить»
        в экране проверки (буфер правок как в журнале урока). Принимает
        marks: [{sub_id, mark, mark_2}] и пишет ТОЛЬКО оценки: состояние
        (accept/change) здесь не трогается, комментарии не дублируются
        в чат — всё это действия кнопок «Принять»/«На доработку», они
        остаются на одиночном /review. Пишет только автору задания/админу."""
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)

        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists():
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)
        if not is_admin and (not faculty or asg.faculty_id != faculty):
            return request.make_json_response(
                {"error": "Доступно только автору задания"}, status=403)

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)
        rows = body.get('marks') or []
        if not isinstance(rows, list):
            return request.make_json_response(
                {"error": "marks должен быть списком"}, status=400)

        SubLine = request.env['op.assignment.sub.line'].sudo().with_context(
            hw_skip_stats_recalc=True)
        saved = 0
        # Разбор ДО любых записей: ошибка валидации не должна оставлять
        # полузаписанный класс.
        writes = {}     # {sub_id: vals} — существующие сдачи, пишем оценки
        creates = {}    # {student_id: vals} — оценки без сдачи
        for row in rows:
            sub_id = row.get('sub_id')
            if sub_id not in (None, '', 0, False):
                try:
                    sub_id = int(sub_id)
                except (TypeError, ValueError):
                    return request.make_json_response(
                        {"error": "Некорректный sub_id"}, status=400)
            else:
                sub_id = None
            # mark/mark_2 обязательны ключами: пустое значение = сброс (0.0),
            # как в _hw_parse_mark — иначе массовое сохранение стёрло бы
            # оценку, которую тапнули только у половины класса.
            for key in ('mark', 'mark_2'):
                if key not in row:
                    return request.make_json_response(
                        {"error": "В строке нет %s" % key}, status=400)
            vals = {}
            for key, field in (('mark', 'marks'), ('mark_2', 'marks_2')):
                val, err = _hw_parse_mark(row, key)
                if err:
                    return request.make_json_response({"error": err}, status=400)
                vals[field] = val
            if sub_id:
                if sub_id in writes:
                    return request.make_json_response(
                        {"error": "Дубликат sub_id в marks"}, status=400)
                writes[sub_id] = vals
            else:
                # Пустая оценка несдавшему — нечего сохранять: создавать
                # сдачу state=accept с нулями нельзя (ложное «принято»).
                if not vals.get('marks') and not vals.get('marks_2'):
                    continue
                # Оценка ученику БЕЗ строки сдачи: хранить её негде, кроме
                # как создав сдачу. Поступаем как кнопка «Принять» у
                # несдавшего (ответ устно/в тетради): строка создаётся
                # сразу state=accept.
                student_id = row.get('student_id')
                if not student_id:
                    return request.make_json_response(
                        {"error": "Не задан student_id (у строки нет sub_id)"},
                        status=400)
                if student_id in creates:
                    return request.make_json_response(
                        {"error": "Дубликат student_id в marks"}, status=400)
                creates[student_id] = vals

        # Валидация ДО записей: чужая сдача / чужой ученик — ошибка целиком.
        subs = SubLine.browse(list(writes.keys())).exists()
        if any(sub.assignment_id != asg for sub in subs):
            return request.make_json_response(
                {"error": "Сдача из другого задания"}, status=403)
        allocation_ids = {st.id for st in asg.allocation_ids}
        if any(st_id not in allocation_ids for st_id in creates):
            return request.make_json_response(
                {"error": "Ученик не назначен на задание"}, status=403)

        for sub in subs:
            sub.write(writes[sub.id])
            saved += 1
        touched = subs.browse(())
        for student_id, vals in creates.items():
            sub = SubLine.search([
                ('assignment_id', '=', asg.id),
                ('student_id', '=', student_id),
            ], limit=1)
            if sub:
                # Строка появилась после загрузки фронта — дописываем оценку.
                sub.write(vals)
            else:
                # Приём без сдачи: дата сдачи = сейчас (как в /review_student).
                sub = SubLine.create(dict(
                    vals, state='accept',
                    assignment_id=asg.id, student_id=student_id,
                    submission_date=fields.Datetime.now()))
            touched |= sub
            saved += 1
        # Один пересчёт агрегатов на весь батч (см. hw_skip_stats_recalc).
        (subs | touched)._rost_recalc_attendance_stats()
        return request.make_json_response({"success": True, "updated": saved})

    @http.route("/rost_max/api/teacher_homework", type="http",
                auth="public", methods=["GET"])
    def api_teacher_homework(self, quarter=None, **kw):
        """API: вкладка «Задания» учителя/админа — ПОЛНЫЙ список своих
        заданий (админ — все задания школы) без временного окна, со
        статусами publish/finish. Фильтрация по статусу — на фронте
        (сегменты «К проверке / Активные / Завершённые»).

        quarter: номер четверти, без параметра — текущая. Четверть задания
        берётся из листа журнала (term_id), иначе по сроку сдачи."""
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)
        if not is_admin and not faculty:
            return request.make_json_response(
                {"error": "Доступно только учителю и админу"}, status=403)

        domain = [('state', 'in', ('publish', 'finish'))]
        if not is_admin:
            domain.append(('faculty_id', '=', faculty.id))
        # Свежие сверху: срок сдачи DESC, id DESC как тайбрейк — без него
        # задания с пустым submission_date (срок не задан) шли в произвольном
        # порядке и «прыгали» между открытиями ленты. По сроку DESC нужна
        # в том числе для входа из журнала урока: «ДЗ прошлого урока» должно
        # быть вверху списка, а не внизу.
        asgs = request.env['op.assignment'].sudo().search(
            domain, order='submission_date desc, id desc')

        # Счётчики — поля на задании (assignment_hw_stats.py), единая
        # формула с журналом и сводкой; раньше — три read_group по строкам.
        # submission_date в UTC — просрочка по UTC now, не по Moscow-naive.
        now = fields.Datetime.now()
        # Тема урока: журналы, создавшие задания (один батч-поиск).
        hw_sheets = request.env['op.attendance.sheet'].sudo().search(
            [('homework_assignment_id', 'in', asgs.ids)])
        # Фильтр по четверти: вкладка открывается на текущей.
        q_map, current_q, chosen_q, term = self._hw_quarter_scope(quarter)
        if term:
            numbers = self._hw_quarter_numbers(asgs, q_map, hw_sheets)
            asgs = asgs.filtered(lambda a, n=numbers: n.get(a.id) == chosen_q)
            hw_sheets = hw_sheets.filtered(
                lambda s: s.homework_assignment_id in asgs)
        topic_map = {s.homework_assignment_id.id: s.lesson_topic
                     for s in hw_sheets}
        sheet_map = {s.homework_assignment_id.id: s.id for s in hw_sheets}
        return request.make_json_response({"homework": [{
            "id": a.id,
            "state": a.state,
            "subject": a.subject_id.name if a.subject_id else "",
            # Пастель квадрата предмета (как в карточках ученика).
            "subject_color": a.subject_id.color if a.subject_id else 0,
            "topic": topic_map.get(a.id, ''),
            "issued_at": str(a.grading_assignment_id.issued_date)
                         if a.grading_assignment_id and a.grading_assignment_id.issued_date else "",
            "batch": self._batch_short(a.batch_id.name) if a.batch_id else "",
            "task": tools.html2plaintext(a.description) or a.name,
            "due": str(a.submission_date) if a.submission_date else "",
            "overdue": bool(a.state == 'publish' and a.submission_date
                            and a.submission_date < now),
            "submitted": a.x_hw_submitted,
            "total": a.x_hw_total,
            "to_review": a.x_hw_to_review,
            "accepted": a.x_hw_accepted,
            "answer_required": a.answer_required,
            # Счётчик материалов — по rel-таблице. _hw_material_payload()
            # здесь НЕ годится: на каждый материал создаётся токен
            # hw.attachment.token, то есть записи на чтение при каждом
            # открытии вкладки (сами файлы учитель открывает через
            # GET /materials, где токены создаются по делу).
            "materials_count": len(a.material_ids),
            # Источник в журнале (для правки текста через синк); бывает
            # не у всех заданий (созданных вне журнала) — тогда правка
            # текста из вкладки недоступна. Из уже загруженной пачки
            # hw_sheets: раньше здесь был search на каждое задание.
            "sheet_id": sheet_map.get(a.id),
            # Админ: имя преподавателя (чей журнал породил задание).
            "faculty": self._faculty_name(a.faculty_id),
        } for a in asgs],
            "quarter": chosen_q,
            "current_quarter": current_q,
            "quarters": [{"q": i, "name": q_map[i].name}
                         for i in sorted(q_map)]})

    @http.route("/rost_max/api/homework/<int:assignment_id>/edit",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_homework_edit(self, assignment_id, **kw):
        """API: правка задания учителем из вкладки «Задания».

        Есть задания из журнала урока и задания, созданные на ПК
        (родной модуль OpenEduCat) — у них нет листа. Раньше правка текста
        работала ТОЛЬКО через журнал (sheet.lesson_homework), потому что синк
        заодно перезаписывает пост в канале. Из-за этого задание без
        журнала было невозможно поправить из миниаппа.

        Теперь: если лист есть — пишем в него (синк обновит задание и
        пост в канале, как раньше); если листа нет — пишем прямо в
        grading_assignment.name и op.assignment.description. Пост в канале
        в этом случае не трогаем: задание из ПК обычно и не постилось, а
        искать пост по тексту в теле сообщения — хрупко.

        Тема урока осталась только через журнал: lesson_topic — это поле
        листа, у задания без урока темы просто нет.
        Срок и answer_required — прямая запись на задание в обоих случаях.
        """
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)

        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists():
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)
        if not is_admin and (not faculty or asg.faculty_id != faculty):
            return request.make_json_response(
                {"error": "Доступно только автору задания"}, status=403)
        if asg.state not in ('publish', 'finish'):
            return request.make_json_response(
                {"error": "Задание отменено — правка недоступна"}, status=409)

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)

        # Сначала валидация всего запроса: ответ 400/409 не откатывает write.
        sheet_vals = {}
        assignment_vals = {}
        # Лист ищем ОДИН раз на весь запрос — и тема, и текст относятся к
        # журналу урока.
        sheet = request.env['op.attendance.sheet'].sudo().search(
            [('homework_assignment_id', '=', assignment_id)], limit=1)

        # --- Тема урока: только через журнал ----------------------------
        if 'topic' in body:
            topic = (body.get('topic') or '').strip()
            if not sheet:
                return request.make_json_response(
                    {"error": "Задание создано вне журнала урока — "
                              "тема есть только у урока, правится в ПК-форме"},
                    status=409)
            if sheet.state not in ('confirm', 'start', 'done'):
                return request.make_json_response(
                    {"error": "Журнал урока не активен — правка недоступна"},
                    status=409)
            sheet_vals['lesson_topic'] = topic

        # --- Текст: через журнал, а если его нет — прямо в задание -----
        if 'task' in body:
            task = (body.get('task') or '').strip()
            if not task:
                return request.make_json_response(
                    {"error": "Текст задания не может быть пустым"},
                    status=400)
            if sheet:
                # Задание из журнала — пишем в лист, дальше сработает синк:
                # он обновит задание и перезапишет пост в канале класса.
                if sheet.state not in ('confirm', 'start', 'done'):
                    return request.make_json_response(
                        {"error": "Журнал урока не активен — правка недоступна"},
                        status=409)
                sheet_vals['lesson_homework'] = task
            else:
                # Задание создано на ПК (родной модуль OpenEduCat), журнала
                # урока нет — пишем прямо в задание. Запись идёт через
                # hw_set_text(): это единственная точка записи текста ДЗ,
                # она сама экранирует текст под HTML-поле description.
                # Раньше здесь был свой код с Markup, который со временем
                # разошёлся бы с методом модели (уже разошёлся: striptags
                # съедал куски вида «<стр. 5-10>»).
                if hasattr(asg, 'hw_set_text'):
                    asg.hw_set_text(task)
                else:
                    # rost_lesson_homework не установлен — пишем как есть.
                    asg.grading_assignment_id.name = task
                    assignment_vals['description'] = Markup('<p>%s</p>') % task

        # --- Срок ------------------------------------------------------
        if 'due' in body:
            due_raw = (body.get('due') or '').strip()
            if not due_raw:
                return request.make_json_response(
                    {"error": "Срок обязателен"}, status=400)
            try:
                due_dt = fields.Datetime.from_string(due_raw)
            except ValueError:
                return request.make_json_response(
                    {"error": "Некорректный формат срока"}, status=400)
            if due_dt < asg.issued_date:
                return request.make_json_response(
                    {"error": "Срок не может быть раньше даты выдачи"},
                    status=400)
            assignment_vals['submission_date'] = due_dt

        # --- Флаг «требуется ответ» ------------------------------------
        if 'answer_required' in body:
            assignment_vals['answer_required'] = bool(body.get('answer_required'))

        # Все проверки завершены; ошибки ORM откатят транзакцию запроса.
        if assignment_vals:
            asg.write(assignment_vals)
        if sheet_vals:
            sheet.write(sheet_vals)
        # Пост в канале перезаписывает СИНК листа (write lesson_homework
        # -> _homework_sync -> _hw_channel_announce('edited')). Раньше
        # здесь был ручной hw_update_channel_post ДО sheet.write: пост
        # перезаписывался старым текстом, затем синк — новым (ревью 2026-12).
        # Заданиям без листа синка нет, но там и канала нет: объявления
        # постятся только из журнала.
        return request.make_json_response({"success": True})

    @http.route("/rost_max/api/homework/<int:assignment_id>/finish",
                type="http", auth="public", methods=["POST"], cors="*",
                csrf=False)
    def api_homework_finish(self, assignment_id, **kw):
        """API: завершить приём сдач (op.assignment act_finish) или
        возобновить (обратно в publish). Только автор задания/админ."""
        restore_session_if_needed()
        csrf_err = _check_spa_csrf()
        if csrf_err:
            return csrf_err
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)

        asg = request.env['op.assignment'].sudo().browse(assignment_id)
        if not asg.exists():
            return request.make_json_response(
                {"error": "Задание не найдено"}, status=404)
        if not is_admin and (not faculty or asg.faculty_id != faculty):
            return request.make_json_response(
                {"error": "Доступно только автору задания"}, status=403)

        try:
            body = request.get_json_data()
        except Exception:
            return request.make_json_response(
                {"error": "Invalid JSON"}, status=400)
        action = body.get('action')
        if action == 'finish':
            if asg.state != 'publish':
                return request.make_json_response(
                    {"error": "Завершить можно только активное задание"},
                    status=409)
            asg.act_finish()
        elif action == 'resume':
            if asg.state != 'finish':
                return request.make_json_response(
                    {"error": "Возобновить можно только завершённое задание"},
                    status=409)
            # finish -> draft -> publish (как act_cancel/act_set_to_draft
            # в синке журнала).
            asg.act_set_to_draft()
            asg.act_publish()
        else:
            return request.make_json_response(
                {"error": "action должен быть finish|resume"}, status=400)
        return request.make_json_response({"success": True})

    @http.route("/rost_max/hw_att/<string:token>", type="http",
                methods=["GET"], readonly=True)
    def hw_attachment_download(self, token):
        """Скачивание вложения сдачи по одноразовому токену (24 ч).

        Токен сам является секретом: ссылка живёт в ответе /submissions
        сутки, вложение приватное (public=False). Прощелкать чужой токен
        нельзя — 128 бит энтропии. Просроченный токен удаляется при
        обращении. Отдача через ir.binary (как /web/content).
        """
        att = request.env['hw.attachment.token'].sudo().get_valid(token)
        if not att:
            return request.make_response(
                'Ссылка устарела. Откройте сдачу заново.',
                status=410,
                headers=[('Content-Type', 'text/plain; charset=utf-8')])
        stream = request.env['ir.binary']._get_stream_from(
            att, 'raw', att.name, 'name', att.mimetype)
        return stream.get_response(as_attachment=True)

    @http.route("/rost_max/api/faculties", type="http", auth="public", methods=["GET"])
    def api_faculties(self):
        """API: список учителей (только для админа)"""
        restore_session_if_needed()
        user = request.env.user
        if not user.has_group('base.group_system'):
            return request.make_json_response({"faculties": []})

        faculties = request.env['op.faculty'].search([], order='last_name,first_name')
        return request.make_json_response({
            "faculties": [
                {
                    "id": f.id,
                    "name": f"{f.last_name or ''} {f.first_name or ''} {f.middle_name or ''}".strip()
                }
                for f in faculties
            ]
        })

    @http.route("/rost_max/api/batches", type="http", auth="public", methods=["GET"])
    def api_batches(self):
        """API: список классов (только для админа)"""
        restore_session_if_needed()
        user = request.env.user
        if not user.has_group('base.group_system'):
            return request.make_json_response({"batches": []})

        # Только классы ТЕКУЩЕГО учебного года: без фильтра в списке
        # задвоенные «2А» из прошлого года (батчи живут год, потом заводят
        # новые на новый набор). Логика та же, что в _get_quarter_terms.
        today = fields.Date.today()
        year = request.env['op.academic.year'].sudo().search([
            ('start_date', '<=', today), ('end_date', '>=', today)
        ], limit=1)
        domain = []
        if year:
            domain.append(('end_date', '>=', year.start_date))
            domain.append(('start_date', '<=', year.end_date))

        batches = request.env['op.batch'].search(domain, order='sequence, name')
        # Из имени класса убираем учебный год («5А 2026/2027» -> «5А»):
        # год дублирует информацию и ломает компактный бейдж в списке уроков.
        year_re = re.compile(r'\s*\d{4}[/\-–]\d{4}\s*')
        return request.make_json_response({
            "batches": [
                {"id": b.id, "name": year_re.sub(' ', b.name).strip()}
                for b in batches
            ]
        })

    # --- УСПЕВАЕМОСТЬ (ученик / родитель) ---

    def _get_quarter_terms(self):
        """Четверти: {1..4: op.academic.term} ТЕКУЩЕГО учебного года.
        Логика как в op.subject.grades._compute_line_ids — четверти это
        дочерние термины (parent_term != False), номер = цифра в названии.
        Обязательный фильтр по году: «1 четверть» существует у каждого
        op.academic.year, без него q_map[1] ловит первый попавшийся (вчерашний).
        Год определяется по дате (образец: op.session._compute_academic_year).
        """
        today = fields.Date.today()
        year = request.env['op.academic.year'].sudo().search([
            ('start_date', '<=', today), ('end_date', '>=', today)
        ], limit=1)
        domain = [('parent_term', '!=', False)]
        if year:
            domain.append(('academic_year_id', '=', year.id))
        terms = request.env['op.academic.term'].sudo().search(domain)
        q_map = {}
        for i in range(1, 5):
            t = terms.filtered(lambda x, n=i: str(n) in (x.name or ''))
            if t:
                q_map[i] = t[0]
        return q_map

    def _get_current_quarter(self, q_map):
        """Номер текущей четверти по дате (как _get_current_q_code в модели)."""
        today = fields.Date.today()
        for i in sorted(q_map):
            term = q_map[i]
            if term.term_start_date <= today <= term.term_end_date:
                return i
        started = [i for i in sorted(q_map) if q_map[i].term_start_date <= today]
        return started[-1] if started else 1

    def _sheet_quarter(self, sheet, q_map=None):
        """Номер четверти листа журнала (1..4) или None.

        Источник тот же, что у _hw_quarter_numbers: term_id листа (журнал
        ведётся в четверти), иначе дата урока; каникулы между четвертями
        относим к последней начавшейся — иначе урок не попал бы ни в одну.

        Зачем: кнопка «Проверить» в журнале ведёт в «Задания», и фильтр
        четверти там должен открываться на четверти ЭТОГО урока. Раньше вход
        шёл с quarter=all и секция четверти была скрыта — учитель не видел,
        по какому периоду смотрит.
        """
        if q_map is None:
            q_map = self._get_quarter_terms()
        if not q_map:
            return None
        term_to_q = {term.id: q for q, term in q_map.items()}
        term = sheet.term_id
        if term and term.id in term_to_q:
            return term_to_q[term.id]
        d = sheet.attendance_date
        if not d:
            return None
        q = next((n for n, t in q_map.items()
                  if t.term_start_date <= d <= t.term_end_date), None)
        if q is None:
            started = [n for n, t in q_map.items() if t.term_start_date <= d]
            q = max(started) if started else min(q_map)
        return q

    @staticmethod
    def _line_payload(ln):
        """Сериализация op.attendance.line для read-only экранов.

        Оценки урока (О1/О2) и ДЗ отдаются РАЗДЕЛЬНО: grades — только за
        работу на уроке, hw_grades — оценки за домашнее задание с
        assignment_id и названием (Миша, 2026-10-20: в «Оценках» должно
        быть ясно, какая оценка за ДЗ; строка ДЗ на карточке дня тапом
        открывает задание). Раньше всё валилось в один список grades и
        визуально оценки не различались.
        """
        grades = [int(g) for g in (ln.grade_1, ln.grade_2) if g and g > 0]
        sub = ln.hw_sub_line_id
        hw_grades = []
        if sub:
            for mark in (sub.marks, sub.marks_2):
                if mark and mark > 0:
                    asg = sub.assignment_id
                    hw_grades.append({
                        "grade": int(mark),
                        # id задания для тапа «оценка -> задание».
                        "assignment_id": asg.id if asg else None,
                        # Название — как в ленте «Заданий» (task).
                        "task": (tools.html2plaintext(asg.description)
                                 or asg.name) if asg else "",
                    })
        return {
            "line_id": ln.id,
            "date": str(ln.attendance_date) if ln.attendance_date else '',
            "subject_id": ln.subject_id.id if ln.subject_id else None,
            "subject": ln.subject_id.name if ln.subject_id else '',
            "grades": grades,
            "hw_grades": hw_grades,
            "attendance_type_id": ln.attendance_type_id.id if ln.attendance_type_id else None,
            "attendance": ln.attendance_type_id.name if ln.attendance_type_id else None,
            "remark": ln.remark or '',
            "topic": ln.lesson_topic or '',
        }

    @http.route("/rost_max/api/my/subjects", type="http", auth="public", methods=["GET"])
    def api_my_subjects(self, quarter=None, child_id=None):
        """API: предметы с оценками/посещаемостью для ученика и родителя.

        Считается НА ЛЕТУ из op.attendance.line (не из stored-компутов
        op.subject.grades), чтобы успеваемость всегда совпадала с журналом.
        Доступ жёстко ограничен своими учениками (IDOR по построению).
        child_id (режим «ребёнок»): успеваемость выбранного ребёнка —
        доступно и учителю-родителю.
        """
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response({"error": "Unauthorized"}, status=401)

        user = request.env.user
        child, err = _resolve_child(user, child_id)
        if err:
            return err
        role, own_students = _get_user_students(user)
        if child is not None:
            own_students = child
        elif role not in ('student', 'parent') or not own_students:
            return request.make_json_response(
                {"error": "Доступно только ученикам и родителям"}, status=403)

        q_map = self._get_quarter_terms()
        current_q = self._get_current_quarter(q_map)
        try:
            q = int(quarter) if quarter else current_q
        except ValueError:
            q = current_q
        if q not in q_map:
            return request.make_json_response(
                {"error": "Четверть не найдена"}, status=404)

        term = q_map[q]
        lines = request.env['op.attendance.line'].sudo().search([
            ('student_id', 'in', own_students.ids),
            ('attendance_date', '>=', term.term_start_date),
            ('attendance_date', '<=', term.term_end_date),
        ])

        # Группируем ученик x предмет, статистика через движок get_stats_from_lines
        students_payload = []
        stat_obj = request.env['op.attendance.line'].sudo()
        for st in own_students:
            st_lines = request.env['op.attendance.line'].sudo().search([
                ('student_id', '=', st.id),
                ('attendance_date', '>=', term.term_start_date),
                ('attendance_date', '<=', term.term_end_date),
            ])
            by_subject = {}
            for ln in st_lines:
                by_subject.setdefault(ln.subject_id.id, []).append(ln.id)
            by_subject = {
                subject_id: request.env['op.attendance.line'].sudo().browse(line_ids)
                for subject_id, line_ids in by_subject.items()
            }

            subjects = []
            for subj_id, subj_lines in by_subject.items():
                subj = request.env['op.subject'].sudo().browse(subj_id)
                if not subj:
                    continue
                stats = stat_obj.get_stats_from_lines(subj_lines)
                latest_grades = []
                for line in subj_lines.sorted('attendance_date', reverse=True):
                    payload = self._line_payload(line)
                    # grades теперь ТОЛЬКО оценки урока: ДЗ-оценки в hw_grades.
                    # На чипах учителя их не различаем (задача только для
                    # ученика), но терять их из «последних оценок» нельзя —
                    # дописываем с тем же форматом {grade, date}.
                    for grade in payload['grades']:
                        latest_grades.append({"grade": grade, "date": payload['date']})
                    for hw in payload['hw_grades']:
                        latest_grades.append(
                            {"grade": hw['grade'], "date": payload['date']})
                subjects.append({
                    "subject_id": subj.id,
                    "name": subj.name,
                    "subject_color": subj.color or 0,
                    "latest_grades": latest_grades,
                    "average_mark": stats['avg'],
                    "attendance_rate": stats['rate'],
                    "total_classes": stats['total'],
                    "present_classes": stats['present'],
                    "last_remark": stats['last_remark'],
                    "counts": {str(k): v for k, v in stats['counts'].items()},
                })
            subjects.sort(key=lambda s: s['name'])
            students_payload.append({
                "student_id": st.id,
                "name": ("%s %s %s" % (st.last_name or '', st.first_name or '', st.middle_name or '')).strip(),
                "subjects": subjects,
            })

        all_counts = [
            (int(mark), int(count))
            for student in students_payload
            for subject in student['subjects']
            for mark, count in subject['counts'].items()
            if int(count) > 0
        ]
        total_marks = sum(count for _, count in all_counts)
        overall_average = round(
            sum(mark * count for mark, count in all_counts) / total_marks, 2
        ) if total_marks else 0.0

        return request.make_json_response({
            "quarter": q,
            "current_quarter": current_q,
            "overall_average": overall_average,
            "quarters": [{"q": i, "name": q_map[i].name} for i in sorted(q_map)],
            "students": students_payload,
        })

    @http.route("/rost_max/api/my/grades/<int:subject_id>", type="http", auth="public", methods=["GET"])
    def api_my_grades(self, subject_id, quarter=None, student_id=None,
                      child_id=None, **kw):
        """API: хронология оценок/посещаемости ученика по предмету за четверть.

        student_id передаёт учитель/админ (вкладка «Оценки»): смотрим чужого
        ученика, но ТОЛЬКО по своему предмету. Ученик/родитель параметр не
        принимает — его домен всегда «мои ученики».
        child_id (режим «ребёнок»): учитель-родитель/родитель смотрит
        оценки своего ребёнка по ЛЮБОМУ предмету (как родитель).
        """
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response({"error": "Unauthorized"}, status=401)

        user = request.env.user
        role, own_students = _get_user_students(user)
        target = own_students
        student_name = ''
        child, err = _resolve_child(user, child_id)
        if err:
            return err
        if child is not None:
            target = child
            student_name = child.partner_id.name or ""
        elif role in ('teacher', 'admin') and student_id:
            t_role, t_faculty = self._teacher_scope(user)
            if not t_role:
                return request.make_json_response(
                    {"error": "Доступно только учителю и админу"}, status=403)
            stu = request.env['op.student'].sudo().browse(int(student_id)).exists()
            if not stu:
                return request.make_json_response(
                    {"error": "Ученик не найден"}, status=404)
            # Учитель открывает только свой предмет: ищем пару «класс+предмет»
            # в его сессиях. Админу доступно всё.
            if t_role == 'teacher':
                mine = request.env['op.session'].sudo().search_count([
                    ('faculty_id', '=', t_faculty.id),
                    ('subject_id', '=', int(subject_id)),
                    ('batch_id', '=', stu.active_batch_id.id if stu.active_batch_id else 0),
                    ('state', 'not in', ('cancel', 'draft')),
                ])
                if not mine:
                    return request.make_json_response(
                        {"error": "Это не ваш предмет"}, status=403)
            target = stu
            student_name = stu.partner_id.name or ""
        elif role not in ('student', 'parent') or not own_students:
            return request.make_json_response(
                {"error": "Доступно только ученикам и родителям"}, status=403)

        q_map = self._get_quarter_terms()
        current_q = self._get_current_quarter(q_map)
        try:
            q = int(quarter) if quarter else current_q
        except ValueError:
            q = current_q
        if q not in q_map:
            return request.make_json_response(
                {"error": "Четверть не найдена"}, status=404)

        term = q_map[q]
        lines = request.env['op.attendance.line'].sudo().search([
            # target: у ученика/родителя — его ученики, у учителя —
            # выбранный ученик (own_students у него пуст).
            ('student_id', 'in', target.ids),
            ('subject_id', '=', subject_id),
            ('attendance_date', '>=', term.term_start_date),
            ('attendance_date', '<=', term.term_end_date),
        ], order='attendance_date desc')

        stats = request.env['op.attendance.line'].sudo().get_stats_from_lines(lines)
        subject = request.env['op.subject'].sudo().browse(subject_id).exists()
        return request.make_json_response({
            "quarter": q,
            "subject_id": subject_id,
            # Цвет предмета для иконки в шапке (палитра Odoo, как в карточках ДЗ).
            "subject_color": subject.color or 0,
            # Кого смотрим: у ученика — себя, у учителя — выбранного ученика.
            "student_id": target.id if student_name else None,
            "student_name": student_name,
            "summary": {
                "average_mark": stats['avg'],
                "attendance_rate": stats['rate'],
                "total_classes": stats['total'],
                "present_classes": stats['present'],
                "counts": {str(k): v for k, v in stats['counts'].items()},
                "last_remark": stats['last_remark'],
            },
            "lines": [self._line_payload(ln) for ln in lines],
        })

    # --- ОЦЕНКИ УЧИТЕЛЯ / АДМИНА -----------------------------------------

    def _teacher_scope(self, user):
        """(role, faculty) для экранов учителя. Админ — faculty пустой.

        Учитель видит ТОЛЬКО свои предметы (сессии своего faculty_id) —
        так же, как в /api/teacher_homework и расписании.
        """
        is_admin = user.has_group('base.group_system')
        faculty = request.env['op.faculty'].sudo().search([
            ('partner_id', '=', user.partner_id.id)], limit=1)
        if not is_admin and not faculty:
            return None, None
        return ('admin' if is_admin else 'teacher'), faculty

    def _pair_domain(self, role, faculty, batch_id=None, subject_id=None):
        """Домен op.session за четверть для пары «класс + предмет».

        Источник — op.session (уроки), а не attendance.line: у пары может
        не быть ни одного заполненного журнала, но пара существует и её
        надо показать с нулями. Учитель — свои сессии, админ — все.
        """
        domain = [('state', 'not in', ('cancel', 'draft'))]
        if role == 'teacher':
            domain.append(('faculty_id', '=', faculty.id))
        if batch_id:
            domain.append(('batch_id', '=', int(batch_id)))
        if subject_id:
            domain.append(('subject_id', '=', int(subject_id)))
        return domain

    def _pair_stats(self, sessions, term=None):
        """Агрегаты пары: уроки, посещаемость, средний балл, счётчики 5/4/3/2.

        Статистика берётся движком get_stats_from_lines по строкам
        ЖУРНАЛОВ этих сессий за четверть — тот же источник, что у ученика
        на /api/my/grades, поэтому числа сходятся.
        """
        sheets = request.env['op.attendance.sheet'].sudo().search(
            [('session_id', 'in', sessions.ids)])
        line_domain = [('attendance_id', 'in', sheets.ids)]
        if term:
            line_domain += [
                ('attendance_date', '>=', term.term_start_date),
                ('attendance_date', '<=', term.term_end_date),
            ]
        lines = request.env['op.attendance.line'].sudo().search(
            line_domain, order='attendance_date desc')
        stats = request.env['op.attendance.line'].sudo().get_stats_from_lines(lines)
        # Последние оценки пары — те же чипы, что у ученика. Счётчики
        # 5/4/3/2 убраны по решению Миши: детали смотрим внутри.
        latest = []
        for ln in lines:
            # ДЗ-оценки тоже, как их считает get_stats_from_lines
            # (override в rost_lesson_homework), иначе среднее 5,00
            # шло бы в паре без единой оценки в списке.
            sub = getattr(ln, 'hw_sub_line_id', None)
            for g in (ln.grade_1, ln.grade_2,
                      sub.marks if sub else 0.0,
                      sub.marks_2 if sub else 0.0):
                if g and 2 <= g <= 5:
                    latest.append({
                        "grade": int(g),
                        "date": str(ln.attendance_date),
                    })
        return {
            "total_classes": stats['total'],
            "attendance_rate": round(stats['rate'], 1),
            "average_mark": round(stats['avg'], 2) if stats['avg'] else 0.0,
            "latest_grades": latest[:6],
        }

    @http.route("/rost_max/api/teacher/grades", type="http", auth="public",
                methods=["GET"])
    def api_teacher_grades(self, quarter=None, batch_id=None, subject_id=None,
                           student_id=None, **kw):
        """API: вкладка «Оценки» учителя/админа (мокап
        design/teacher-grades-mockup.html).

        Один эндпоинт на три экрана — режим по наличию параметров:
          1. без параметров   -> СПИСОК ПАР (свои предметы; админ — вся школа)
          2. batch_id+subject_id -> УЧЕНИКИ ПАРЫ
          3. student_id          -> КАРТОЧКА УЧЕНИКА

        Карточка ученика: учителю-ведящему — только его предметы, классному
        руководителю — все предметы своего класса. Правка оценок отсюда
        недоступна обоим: оценки ставятся только в своём журнале урока.
        """
        restore_session_if_needed()
        if not request.session.uid:
            return request.make_json_response(
                {"error": "Unauthorized"}, status=401)

        user = request.env.user
        role, faculty = self._teacher_scope(user)
        if not role:
            return request.make_json_response(
                {"error": "Доступно только учителю и админу"}, status=403)

        q_map = self._get_quarter_terms()
        current_q = self._get_current_quarter(q_map)
        try:
            q = int(quarter) if quarter else current_q
        except ValueError:
            q = current_q
        if q not in q_map:
            return request.make_json_response(
                {"error": "Четверть не найдена"}, status=404)
        term = q_map[q]
        quarters = [{"q": i, "name": q_map[i].name} for i in sorted(q_map)]

        # --- 3. Карточка ученика: все его предметы за четверть -----------
        if student_id:
            stu = request.env['op.student'].sudo().browse(int(student_id)).exists()
            if not stu:
                return request.make_json_response(
                    {"error": "Ученик не найден"}, status=404)
            # «Свой предмет» = пара (КЛАСС ученика + предмет), которую
            # учитель ведёт. Проверять надо по паре, а не по предмету:
            # иначе учитель, ведущий алгебру в 10 А, считает «своим»
            # алгебру ученика из 7 А и получает 403 на детализации.
            my_subjects = set()
            stu_batch = stu.active_batch_id
            is_homeroom = False
            if faculty and stu_batch:
                # Границы четверти отсекаем в Python, как в списке пар:
                # term_*_date — это date, а start_datetime — datetime,
                # и их нельзя смешивать в домене.
                my_sessions = request.env['op.session'].sudo().search([
                    ('faculty_id', '=', faculty.id),
                    ('state', 'not in', ('cancel', 'draft')),
                ]).filtered(
                    lambda s: s.start_datetime
                    and term.term_start_date
                    <= s.start_datetime.date() <= term.term_end_date
                )
                my_subjects = set(my_sessions.filtered(
                    lambda s: s.batch_id == stu_batch
                ).mapped('subject_id').ids)
                is_homeroom = stu_batch in faculty.current_homeroom_batch_ids
            # Карточку ученика открывает только тот, кто его ведёт
            # (хотя бы один предмет в его классе) ИЛИ классный руководитель.
            # Иначе перебор student_id в URL выгружал бы весь школьный
            # дневник: sudo() отключает rule 615 «Faculty: Edit Own
            # Attendance Lines Only», так что сверяться больше не с чем.
            teaches_here = bool(my_subjects)
            if role != 'admin' and not (teaches_here or is_homeroom):
                _logger.warning(
                    "Security read violation: User %s (ID %s) attempted to read "
                    "grades of unauthorized student ID %s",
                    user.login, user.id, stu.id,
                )
                return request.make_json_response(
                    {"error": "Нет доступа к оценкам этого ученика"}, status=403)
            # Чужие предметы не отдаём: обычный учитель в разделе «Оценки»
            # видит только те, что ведёт, а классный руководитель — все
            # предметы своего класса. Правки нигде не отдаём: оценки ставятся
            # только в своём журнале урока (см. _check_lesson_write_access).
            see_all_subjects = role == 'admin' or is_homeroom
            line_domain = [
                ('student_id', '=', stu.id),
                ('attendance_date', '>=', term.term_start_date),
                ('attendance_date', '<=', term.term_end_date),
            ]
            if not see_all_subjects:
                line_domain.append(('subject_id', 'in', list(my_subjects)))
            lines = request.env['op.attendance.line'].sudo().search(line_domain)
            by_subject = {}
            for ln in lines:
                # id, а не записи: browse() ниже принимает только id
                # (записи -> «can't adapt type 'op.attendance.line'»).
                by_subject.setdefault(ln.subject_id.id, []).append(ln.id)
            line_model = request.env['op.attendance.line'].sudo()
            subjects = []
            for sid, lids in by_subject.items():
                subj = request.env['op.subject'].sudo().browse(sid)
                subj_lines = line_model.browse(lids)
                stats = line_model.get_stats_from_lines(subj_lines)
                latest = []
                for ln in subj_lines.sorted('attendance_date', reverse=True):
                    sub = getattr(ln, 'hw_sub_line_id', None)
                    for g in (ln.grade_1, ln.grade_2,
                              sub.marks if sub else 0.0,
                              sub.marks_2 if sub else 0.0):
                        if g and 2 <= g <= 5:
                            latest.append({
                                "grade": int(g),
                                "date": str(ln.attendance_date),
                            })
                subjects.append({
                    "subject_id": subj.id,
                    "name": subj.name,
                    "subject_color": subj.color or 0,
                    "average_mark": round(stats['avg'], 2) if stats['avg'] else 0.0,
                    "attendance_rate": round(stats['rate'], 1),
                    "total_classes": stats['total'],
                    "latest_grades": latest[:6],
                    # Свой предмет учителя? Только тогда карточка кликабельна.
                    "mine": role == 'admin' or subj.id in my_subjects,
                })
            subjects.sort(key=lambda s: (not s['mine'], -(s['average_mark'] or 0)))
            return request.make_json_response({
                "quarter": q, "current_quarter": current_q, "quarters": quarters,
                "student": {
                    "id": stu.id,
                    "name": stu.partner_id.name or "",
                    "batch": self._batch_short(
                        stu.active_batch_id.name) if stu.active_batch_id else "",
                },
                "subjects": subjects,
            })

        base_domain = self._pair_domain(role, faculty, batch_id, subject_id)
        # --- 2. Ученики пары ---------------------------------------------
        if batch_id and subject_id:
            sessions = request.env['op.session'].sudo().search(
                base_domain, order='start_datetime')
            if not sessions:
                return request.make_json_response(
                    {"error": "Пара не найдена"}, status=404)
            sheets = request.env['op.attendance.sheet'].sudo().search(
                [('session_id', 'in', sessions.ids)])
            lines = request.env['op.attendance.line'].sudo().search([
                ('attendance_id', 'in', sheets.ids),
                ('attendance_date', '>=', term.term_start_date),
                ('attendance_date', '<=', term.term_end_date),
            ])
            by_student = {}
            for ln in lines:
                # Собираем id, а не записи: browse() принимает только id.
                by_student.setdefault(ln.student_id.id, []).append(ln.id)
            line_model = request.env['op.attendance.line'].sudo()
            students = []
            for stid, lids in by_student.items():
                stu = request.env['op.student'].sudo().browse(stid)
                stu_lines = line_model.browse(lids)
                stats = line_model.get_stats_from_lines(stu_lines)
                latest = []
                for ln in stu_lines.sorted('attendance_date', reverse=True):
                    sub = getattr(ln, 'hw_sub_line_id', None)
                    for g in (ln.grade_1, ln.grade_2,
                              sub.marks if sub else 0.0,
                              sub.marks_2 if sub else 0.0):
                        if g and 2 <= g <= 5:
                            latest.append(int(g))
                students.append({
                    "id": stu.id,
                    # «Фамилия Имя» без отчества (как в /submissions).
                    "name": " ".join((stu.partner_id.name or "").split(" ")[:2]),
                    "average_mark": round(stats['avg'], 2) if stats['avg'] else 0.0,
                    "attendance_rate": round(stats['rate'], 1),
                    "total_classes": stats['total'],
                    "latest_grades": latest[:6],
                })
            students.sort(key=lambda s: (s['average_mark'] or 0, s['name']))
            pair = self._pair_stats(sessions, term)
            subj = request.env['op.subject'].sudo().browse(int(subject_id))
            return request.make_json_response({
                "quarter": q, "current_quarter": current_q, "quarters": quarters,
                "pair": {
                    "subject_id": subj.id,
                    "subject": subj.name,
                    "subject_color": subj.color or 0,
                    "batch": self._batch_short(
                        sessions[0].batch_id.name) if sessions[0].batch_id else "",
                    "faculty": self._faculty_name(sessions[0].faculty_id),
                    **pair,
                },
                "students": students,
            })

        # --- 1. Список пар ------------------------------------------------
        sessions = request.env['op.session'].sudo().search(
            base_domain, order='batch_id, subject_id, start_datetime')
        sessions = sessions.filtered(
            lambda s: s.start_datetime
            and term.term_start_date <= s.start_datetime.date() <= term.term_end_date)
        pairs = {}
        for s in sessions:
            key = (s.batch_id.id, s.subject_id.id)
            entry = pairs.setdefault(key, {
                "batch_id": s.batch_id.id,
                "subject_id": s.subject_id.id,
                "subject": s.subject_id.name if s.subject_id else "",
                "subject_color": s.subject_id.color if s.subject_id else 0,
                "batch": self._batch_short(s.batch_id.name) if s.batch_id else "",
                "faculty": self._faculty_name(s.faculty_id),
                "_sessions": [],
            })
            entry["_sessions"].append(s.id)
        result = []
        for entry in pairs.values():
            sess = request.env['op.session'].sudo().browse(entry.pop("_sessions"))
            result.append({**entry, **self._pair_stats(sess, term)})
        result.sort(key=lambda p: (p['batch'], p['subject']))
        return request.make_json_response({
            "quarter": q, "current_quarter": current_q, "quarters": quarters,
            "role": role, "pairs": result,
        })
