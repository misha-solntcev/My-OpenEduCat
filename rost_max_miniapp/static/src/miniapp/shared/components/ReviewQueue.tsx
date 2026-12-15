/**
 * Очередь проверки сдач — вариант C (design/hw-chat-variants.html).
 * Сегмент «Проверить / На доработке / Проверено» — рабочие фильтры: каждый
 * показывает свой список; сдача из «Проверить» раскрыта (чат переписки +
 * Принять/На доработку), тап по строке переключает раскрытие. Оценки
 * (ДЗ 1 и ДЗ 2, тап по кругу) стоят в самой строке ученика — видны и у
 * закрытой строки. «На доработке» и «Проверено» — компактные строки.
 *
 * Компонент презентационный: буфер оценок (marks/marks2) живёт в
 * AssignmentDetail — тап только правит его, серверу оценки уходят одним
 * POST /save_marks по кнопке «Сохранить» или баннеру выхода (механика
 * журнала урока). «Принять»/«На доработку» по-прежнему шлют /review сразу.
 */
import React from 'react';
import { Avatar, Button, Caption, Text } from '@vkontakte/vkui';
import { initialsOf } from '@/shared/lib/initials';
import { AccentSegmentedControl } from '@/shared/components/AccentSegmentedControl';
import {
  Icon24ChevronRight,
} from '@vkontakte/icons';
import { JournalButton } from '@/shared/components/JournalButton';
import { HwChat, HwChatHandle } from '@/shared/components/HwChat';
import { fmtSubmitted } from '@/shared/lib/datetime';
import type { HomeworkSubmissionsResponse, HomeworkSubmissionStudent } from '@/shared/lib/types';

/* янтарная плашка «На доработке» (AmberChip: warning-тинта текста нет в VKUI 8) */
const amberPill: React.CSSProperties = {
  fontSize: 11, fontWeight: 600, padding: '4px 8px', borderRadius: 8,
  whiteSpace: 'nowrap', flexShrink: 0,
  background: 'var(--vkui--color_background_warning)',
  border: '1px solid var(--vkui--color_icon_warning)',
  color: 'var(--vkui--color_text_primary)',
};
const grayPill: React.CSSProperties = {
  fontSize: 11, fontWeight: 600, padding: '4px 8px', borderRadius: 8,
  whiteSpace: 'nowrap', flexShrink: 0,
  background: 'var(--vkui--color_background_secondary)',
  color: 'var(--vkui--color_text_secondary)',
};

type SegKey = 'submit' | 'change' | 'checked';

const SEG_TITLES: Record<SegKey, string> = {
  submit: 'Проверить',
  change: 'На доработке',
  checked: 'Проверено',
};

interface ReviewQueueProps {
  submission: HomeworkSubmissionsResponse;
  /** Локальный буфер оценок (владелец — AssignmentDetail). */
  marks: Record<number, number | null>;
  marks2: Record<number, number | null>;
  /** Тап по оценке — правка буфера родителя, без запроса. */
  onMarkChange: (studentId: number, which: 1 | 2, next: number | null) => void;
  // subId === null значит «сдачи нет» — caller шлёт student_id на
  // /homework/<id>/review_student (приём без сдачи).
  // clearNote=true — явная очистка комментария учителя (teacher_note_clear).
  onReview: (subId: number | null, action: 'accept' | 'change', note: string | undefined, mark: number | null, studentId: number, mark2: number | null, clearNote?: boolean) => Promise<string | null>;
}

export const ReviewQueue: React.FC<ReviewQueueProps> = ({
  submission, marks, marks2, onMarkChange, onReview,
}) => {
  // Черновики комментариев по сдачам: переживают remount строки при
  // accept/change (строка переезжает между сегментами) и перезагрузку
  // данных. Ключ — sub_id (кейс «хорошая работа», 2026-12-15).
  const drafts = React.useMemo(() => new Map<number, string>(), []);
  const chatRef = React.useRef<HwChatHandle | null>(null);
  const { students } = submission;
  const [seg, setSeg] = React.useState<SegKey>('submit');
  const [busyId, setBusyId] = React.useState<number | null>(null);

  // undefined = юзер ещё не тапал (авто-раскрыта первая строка),
  // null = закрыл руками, число = открытая строка.
  const [expanded, setExpanded] = React.useState<number | null | undefined>(undefined);

  // «Проверить» = ждущие проверки (submit); не сдавшие показываются в этом
  // же списке ниже, серым «Не сдано». Сдача на доработке — только в
  // «На доработке», принятая — только в «Проверено» (непересекающиеся).
  const bySeg = React.useMemo(() => ({
    submit: [
      ...students.filter(s => s.state === 'submit'),
      ...students.filter(s => s.state === 'none' || s.state === 'draft'),
    ],
    change: students.filter(s => s.state === 'change'),
    checked: students.filter(s => s.state === 'accept' || s.state === 'reject'),
  }), [students]);

  const rows = bySeg[seg];

  // при смене сегмента возвращаем авто-раскрытие первой строки
  React.useEffect(() => { setExpanded(undefined); }, [seg]);

  const review = async (s: HomeworkSubmissionStudent, action: 'accept' | 'change') => {
    setBusyId(s.student_id);
    // Набранный в чате, но не отправленный комментарий уходит СНАЧАЛА:
    // после accept строка переезжает в другой сегмент, HwChat remount-ится,
    // и черновик без этой отправки пропадал бы (кейс «хорошая работа»,
    // 2026-12-15). Раскрытой может быть только одна строка — ref валиден.
    if (expanded === s.student_id) {
      await chatRef.current?.sendNow();
    }
    // Оценка — кнопкой журнала (цикл — → 5 → 4 → 3 → 2 → —), только при «Принять».
    const mark = action === 'accept' ? (marks[s.student_id] ?? null) : null;
    const mark2 = action === 'accept' ? (marks2[s.student_id] ?? null) : null;
    const err = await onReview(s.sub_id ?? null, action,
      undefined, mark, s.student_id, mark2);
    setBusyId(null);
    return err;
  };

  // Явная очистка комментария учителя. Комментарий — легаси-поле
  // op.assignment.sub.line.teacher_note (учительский комментарий живёт
  // в чате, но старые сдачи показывают поле синтезированным сообщением).
  // Без явного флага очистки его нечем стереть: пустой teacher_note
  // бэкенд намеренно игнорирует, чтобы повторное «Принять» не затирало
  // ранее написанный текст (кейс Макаровой 2026-10-21).
  const clearNote = async (s: HomeworkSubmissionStudent) => {
    setBusyId(s.student_id);
    const err = await onReview(s.sub_id ?? null, 'accept',
      undefined, null, s.student_id, null, true);
    setBusyId(null);
    return err;
  };

  return (
    <div style={{ paddingInline: 8 }}>
      {/* сегмент-фильтры (общий AccentSegmentedControl). */}
      <AccentSegmentedControl
        aria-label="Состояния сдач"
        value={seg}
        onChange={setSeg}
        style={{ margin: '10px 0 10px' }}
        options={(Object.keys(SEG_TITLES) as SegKey[]).map(key => ({
          value: key, title: SEG_TITLES[key], count: bySeg[key].length,
        }))}
      />

      <div style={{
        background: 'var(--vkui--color_background_content)',
        borderRadius: 'var(--vkui--size_card_border_radius--regular)',
        boxShadow: 'var(--vkui--elevation1)', margin: '6px 0 8px', overflow: 'hidden',
      }}>
        {rows.length === 0 && (
          <Caption style={{ display: 'block', padding: '16px 12px', color: 'var(--vkui--color_text_secondary)' }}>
            Здесь пока пусто
          </Caption>
        )}

        {rows.map((s, idx) => {
          const subId = s.student_id;
          // тап раскрывает детали сдачи: в «Проверить» — ждущие и несдавшие
          // (несдавшему можно принять без сдачи: устно/в тетради), в
          // «На доработке» — все строки.
          const tapOpen = seg === 'change'
            || s.state === 'submit' || s.state === 'accept' || s.state === 'reject'
            || s.state === 'none' || s.state === 'draft';
          const open = tapOpen
            && (expanded === undefined
              ? idx === rows.findIndex(_r => tapOpen)
              : expanded === subId);
          const chevron = tapOpen ? (
            <span style={{ color: 'var(--vkui--color_text_secondary)', flexShrink: 0, display: 'flex' }}>
              <Icon24ChevronRight
                style={{ transform: open ? 'rotate(90deg)' : undefined, transition: 'transform .15s' }}
              />
            </span>
          ) : null;
          return (
            <React.Fragment key={s.student_id}>
              {/* строка ученика */}
              <div
                role={tapOpen ? 'button' : undefined}
                tabIndex={tapOpen ? 0 : undefined}
                onClick={tapOpen ? () => setExpanded(open ? null : subId) : undefined}
                onKeyDown={tapOpen ? (e => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault();
                    setExpanded(open ? null : subId);
                  }
                }) : undefined}
                style={{
                  display: 'flex', alignItems: 'center', gap: 10,
                  padding: '10px 12px', cursor: tapOpen ? 'pointer' : 'default',
                  borderTop: idx > 0 ? '1px solid var(--vkui--color_separator_primary)' : undefined,
                }}
              >
                <Avatar
                  size={40}
                  initials={initialsOf(s.name)}
                  src={s.avatar || undefined}
                  objectPosition="center top"
                  style={{ borderRadius: 8, flexShrink: 0 }}
                />
                <div style={{ flex: 1, minWidth: 0 }}>
                  <Text weight="2" style={{
                    fontSize: 15, lineHeight: '20px',
                    whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis',
                  }}>
                    {s.name}
                  </Text>
                  <Caption style={{
                    display: 'block', fontSize: 12, color: 'var(--vkui--color_text_secondary)',
                    whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis',
                  }}>
                    {s.state === 'submit' && fmtSubmitted(s.submitted_at)}
                    {s.state === 'change' && (s.teacher_note
                      ? `ваш комментарий: «${s.teacher_note}»` : 'отправлен на доработку')}
                    {s.state === 'accept' && (s.mark || s.mark_2 ? `принято${s.submitted_at ? ` · ${fmtSubmitted(s.submitted_at, false)}` : ''}` : 'принято')}
                    {s.state === 'reject' && 'отклонено'}
                    {(s.state === 'none' || s.state === 'draft') && 'Не сдано'}
                  </Caption>
                </div>
                {/* Оценки в строке ученика — видны и у закрытой строки
                    (Миша: «чтобы её было видно, когда строка закрыта»).
                    Тап у ЛЮБОЙ строки правит только локальный буфер родителя:
                    у принятой работы сохранение — по «Сохранить»/баннеру
                    выхода (один POST, как в журнале урока), у не принятой —
                    оценка уйдёт на сервер по кнопке «Принять». */}
                <span
                  style={{ display: 'inline-flex', gap: 4, flexShrink: 0 }}
                  onClick={e => e.stopPropagation()}
                >
                  <JournalButton
                    kind="grade"
                    size="l"
                    value={marks[subId] ?? null}
                    onCycle={next => onMarkChange(subId, 1, next)}
                    title="Оценка 1 за домашнее задание"
                  />
                  <JournalButton
                    kind="grade"
                    size="l"
                    value={marks2[subId] ?? null}
                    onCycle={next => onMarkChange(subId, 2, next)}
                    title="Оценка 2 за домашнее задание"
                  />
                </span>
                {s.state === 'submit' && <span style={grayPill}>На проверке</span>}
                {s.state === 'change' && <span style={amberPill}>На доработке</span>}
                {s.state === 'reject' && (
                  <span style={{
                    ...grayPill,
                    background: 'var(--vkui--color_background_negative_tint)',
                    border: '1px solid var(--vkui--color_stroke_negative)',
                  }}>Отклонено</span>
                )}
                {chevron}
              </div>

              {/* раскрытая проверка (мокап C): лента переписки одной
                  сдачи + кнопки решения. Блок «Ответ», плитки вложений и
                  поле комментария больше не нужны — всё это живёт в чате. */}
              {open && s.sub_id !== null && (
                <div style={{
                  borderTop: '1px solid var(--vkui--color_separator_primary)',
                  padding: '10px 12px',
                  background: 'var(--vkui--color_background_secondary)',
                }}>
                  <HwChat subId={s.sub_id} canPost
                          ref={chatRef} draftStore={drafts} />
                  <div style={{ display: 'flex', gap: 8, marginTop: 8, alignItems: 'center' }}>
                    {/* Комментарий учителя (легаси-поле teacher_note) —
                        стирается только явной кнопкой: пустой teacher_note
                        бэкенд игнорирует, чтобы повторное «Принять» не
                        затирало ранее написанный текст. */}
                    {s.teacher_note && (
                      <Button
                        size="s" mode="outline" stretched
                        disabled={busyId === subId}
                        onClick={() => clearNote(s)}
                      >
                        Очистить комментарий
                      </Button>
                    )}
                    <Button
                      size="s" stretched
                      loading={busyId === subId}
                      onClick={() => review(s, 'accept')}
                    >
                      Принять
                    </Button>
                    {/* «На доработку» только у сдавших: нечего возвращать
                        без ответа. Несдавшему — приём без сдачи (устно/в
                        тетради): создаётся сдача сразу state=accept. */}
                    {s.state !== 'none' && s.state !== 'draft' && (
                      <Button
                        size="s" mode="outline" stretched
                        disabled={busyId === subId}
                        style={{
                          color: 'var(--vkui--color_icon_warning)',
                          border: '1px solid var(--vkui--color_icon_warning)',
                        }}
                        onClick={() => review(s, 'change')}
                      >
                        На доработку
                      </Button>
                    )}
                  </div>
                </div>
              )}
            </React.Fragment>
          );
        })}
      </div>
    </div>
  );
};
