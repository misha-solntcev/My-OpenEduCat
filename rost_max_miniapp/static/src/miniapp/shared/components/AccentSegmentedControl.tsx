/**
 * SegmentedControl с акцентным слайдером и счётчиками — единый
 * сегмент-контрол приложения (страницы «Задания» ученика и учителя,
 * очередь проверки ReviewQueue).
 *
 * Механика: фон слайдера в VKUI — токен --vkui--color_segmented_control.
 * Пропа для его перекраски нет, поэтому токен переопределяется на хосте —
 * CSS-переменная каскадом доходит до .slider. ЭТО НЕЗАДОКУМЕНТИРОВАННЫЙ
 * ПУТЬ: если после обновления VKUI слайдер перестанет брать цвет из
 * каскада, чинить нужно только здесь.
 *
 * Вкладки по контенту, а не равные доли: VKUI делает вкладки flex 1 1 0
 * (равные колонки). Ширина колонки = max-content самой широкой метки,
 * поэтому у неё отступ до края плашки нулевой, а у коротких — 10-14px:
 * «Н» в «На доработке» прилипает к краю, остальные выглядят с отступом.
 * Здесь вкладка — flex 1 1 auto: база = ширина контента, а свободное
 * место делится поровну (flex-grow 1 у всех), т.е. каждая вкладка
 * получает ОДИН И ТОТ ЖЕ прирост. Отступ текста от края плашки у всех
 * вкладок одинаков: (вкладка - метка) / 2 + паддинг метки.
 *
 * Ширина хоста: width: max-content + min-width: 100% — при избытке места
 * контрол растянут на контейнер (свободное место уходит во вкладки), при
 * нехватке — сжат по контенту, и обёртка скроллит его целиком (фон плашки
 * не обрезается).
 *
 * Слайдер: у VKUI он считается от равных долей (inline-size: 100% / N;
 * translateX: index * 100%), для вкладок по контенту это неверно. Поэтому
 * useLayoutEffect измеряет активную вкладку и отдаёт её offset/ширину в
 * CSS-переменные, а правило ниже подставляет их в слайдер. Координаты
 * совпадают: offsetParent и у вкладки, и у слайдера — один и тот же .in
 * (position: relative). Только LTR (приложение русскоязычное).
 *
 * Узкие экраны: обёртка с overflow-x: auto — при нехватке ширины
 * переключатель скроллится, текст не переносится (перенос ломал слайдер
 * и читаемость: скриншот «На / доработке» в две строки).
 *
 * Активная опция: белый текст + контрастный (белый на синем) счётчик.
 * Неактивные: обычный текст + синяя цифра без заливки.
 */
import React from 'react';
import { SegmentedControl, Counter } from '@vkontakte/vkui';

export interface AccentSegmentOption<T extends string> {
  value: T;
  title: string;
  count?: number | undefined;
}

interface Props<T extends string> {
  value: T;
  onChange: (v: T) => void;
  options: AccentSegmentOption<T>[];
  style?: React.CSSProperties | undefined;
  'aria-label'?: string | undefined;
}

const SCROLL_CLASS = 'accent-seg-scroll';
/** Паддинг метки: минимальный отступ текста от края плашки на узком
 *  экране, где свободного места нет и flex-grow нечего делить. */
const LABEL_PADDING_PX = 4;
/** Зазор «метка — счётчик». */
const LABEL_GAP_PX = 3;
/** Переменные, через которые измеренная геометрия активной вкладки
 *  попадает в правило слайдера (см. шапку). */
const SLIDER_X_VAR = '--accent-seg-slider-x';
const SLIDER_W_VAR = '--accent-seg-slider-w';

export const AccentSegmentedControl = <T extends string>({
  value, onChange, options, style, ...rest
}: Props<T>): React.ReactNode => {
  const wrapRef = React.useRef<HTMLDivElement | null>(null);
  // ключ пересборки = состав подписей/счётчиков: ширина вкладок зависит от них
  const contentKey = options.map(o => `${o.title}\u0000${o.count ?? ''}`).join('\u0001');

  React.useLayoutEffect(() => {
    const wrap = wrapRef.current;
    const host = wrap?.firstElementChild as HTMLElement | null;
    if (!host) return;

    const sync = () => {
      const tab = host.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]');
      if (!tab?.parentElement) return;
      const base = tab.parentElement.getBoundingClientRect().left;
      const rect = tab.getBoundingClientRect();
      host.style.setProperty(SLIDER_X_VAR, `${rect.left - base}px`);
      host.style.setProperty(SLIDER_W_VAR, `${rect.width}px`);
    };

    sync();
    // шрифты дозагружаются после первого замера — метки меняют ширину
    let alive = true;
    document.fonts?.ready.then(() => { if (alive) sync(); });
    // ширина контейнера (поворот/ресайз) меняет ширину вкладок
    const ro = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(sync) : null;
    ro?.observe(host);
    return () => { alive = false; ro?.disconnect(); };
  }, [value, contentKey]);

  return (
    <>
      <style>{`.${SCROLL_CLASS}::-webkit-scrollbar{display:none}` +
        // вкладки: база — контент, свободное место делится поровну
        `.${SCROLL_CLASS} .vkuiSegmentedControlOption__host{flex:1 1 auto}` +
        // слайдер: измеренная ширина/смещение активной вкладки вместо
        // равных долей VKUI. Физический width, а не inline-size: VKUI в
        // собранном CSS задаёт width, и логическое свойство проигрывает
        // этой паре (проверено — inline-size не применялся). content-box →
        // рамка 1px не уводит на 2px за шаг.
        `.${SCROLL_CLASS} .vkuiSegmentedControl__slider{box-sizing:border-box;` +
        `width:var(${SLIDER_W_VAR},calc(100% / var(--vkui_internal--SegmentedControl_options)));` +
        `transform:translateX(var(${SLIDER_X_VAR},calc(var(--vkui_internal--SegmentedControl_actual_index) * 100%)));` +
        'transition:transform 150ms,width 150ms}'}</style>
      <div
        ref={wrapRef}
        className={SCROLL_CLASS}
        style={{
          overflowX: 'auto',
          overflowY: 'hidden',
          WebkitOverflowScrolling: 'touch',
          scrollbarWidth: 'none',
          msOverflowStyle: 'none',
          minWidth: 0,
          maxWidth: '100%',
        }}
      >
        <SegmentedControl
          role="tablist"
          value={value}
          onChange={v => onChange(v as T)}
          style={{
            ...style,
            width: 'max-content',
            minWidth: '100%',
            // каскадная переменная для цвета слайдера (VKUI undocumented)
            '--vkui--color_segmented_control': 'var(--vkui--color_background_accent)',
          } as React.CSSProperties}
          options={options.map(opt => ({
            label: (
              <span style={{
                display: 'inline-flex',
                alignItems: 'center',
                paddingInline: LABEL_PADDING_PX,
                gap: LABEL_GAP_PX,
                color: opt.value === value ? 'var(--vkui--color_text_contrast)' : undefined,
                whiteSpace: 'nowrap',
              }}>
                {opt.title}
                {opt.count != null && (
                  <Counter
                    size="s"
                    mode={opt.value === value ? 'contrast' : 'tertiary'}
                    appearance="accent"
                  >
                    {opt.count}
                  </Counter>
                )}
              </span>
            ),
            value: opt.value,
          }))}
          {...rest}
        />
      </div>
    </>
  );
};
