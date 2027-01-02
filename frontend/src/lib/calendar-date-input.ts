import {bindRovingOptions} from './roving-options';
import AirDatepicker from 'air-datepicker';
import englishLocale from 'air-datepicker/locale/en';
import type {AirDatepickerLocale} from 'air-datepicker';
import {calendarDate, dateInputPlaceholder, formatDate, localToday, parseDateInput} from './date-time';
import {dismiss, reveal} from './ui-motion';

// The picker works in local calendar dates; never interpret ISO dates as UTC timestamps.
const pickerDate = (iso: string) => new Date(`${iso}T12:00:00`);
// The locale is published as CommonJS; Vite dev and production can unwrap it differently.
const localeEn: AirDatepickerLocale = 'default' in englishLocale
  ? (englishLocale as unknown as {default:AirDatepickerLocale}).default : englishLocale;

export type SharedCalendarOptions = {
  signal: AbortSignal;
  value?: string | null;
  releaseDate?: string | null;
  maxDate?: string | null;
  onSelect: (iso: string) => void;
  onViewChange?: () => void;
};

export type SharedCalendarHandle = {
  setValue: (iso: string | null | undefined) => void;
  setReleaseDate: (iso: string | null | undefined) => void;
  setMaxDate: (iso: string | null | undefined) => void;
  openView: (iso?: string | null) => void;
  refresh: () => void;
  destroy: () => void;
};

const monthKey = (year: number, month: number) => year * 12 + month;
const validIso = (raw: string | null | undefined): string => {
  const trimmed = raw?.trim().slice(0, 10) || '';
  return trimmed && calendarDate(trimmed) ? trimmed : '';
};
const isoYearMonth = (iso: string) => {
  const [y, m] = iso.split('-').map(Number);
  return { year: y, month: m - 1 };
};

export function createSharedCalendar(container: HTMLElement, options: SharedCalendarOptions): SharedCalendarHandle {
  const { signal, onSelect, onViewChange } = options;
  let selectedIso = validIso(options.value);
  let releaseIso = validIso(options.releaseDate);
  let maxIso = validIso(options.maxDate);

  const header = document.createElement('div');
  header.className = 'calendar-navigation';
  header.innerHTML = '<button type="button" data-calendar-shift="-12" aria-label="Previous year">«</button><button type="button" data-calendar-shift="-1" aria-label="Previous month">‹</button><button type="button" data-calendar-year aria-label="Choose year"></button><button type="button" data-calendar-month aria-label="Choose month"></button><button type="button" data-calendar-shift="1" aria-label="Next month">›</button><button type="button" data-calendar-shift="12" aria-label="Next year">»</button>';

  const host = document.createElement('div');

  const footer = document.createElement('div');
  footer.className = 'calendar-footer';
  footer.innerHTML =
    '<button type="button" class="calendar-footer-action calendar-footer-release" data-calendar-release hidden>' +
      '<span class="calendar-indicator-dot" data-release-dot aria-hidden="true"></span>' +
      '<span class="calendar-indicator-arrow" data-release-arrow aria-hidden="true" hidden></span>' +
      '<span class="calendar-footer-label">Release · <strong data-release-text></strong></span>' +
    '</button>' +
    '<button type="button" class="calendar-footer-action calendar-footer-today" data-calendar-today>' +
      '<span class="calendar-indicator-arrow" data-today-arrow-left aria-hidden="true" hidden>←</span>' +
      '<span class="calendar-indicator-dot" data-today-dot aria-hidden="true"></span>' +
      '<span class="calendar-footer-label">Today</span>' +
      '<span class="calendar-indicator-arrow" data-today-arrow-right aria-hidden="true" hidden>→</span>' +
    '</button>';

  container.replaceChildren(header, host, footer);

  const releaseBtn = footer.querySelector<HTMLButtonElement>('[data-calendar-release]')!;
  const releaseDot = footer.querySelector<HTMLElement>('[data-release-dot]')!;
  const releaseArrow = footer.querySelector<HTMLElement>('[data-release-arrow]')!;
  const releaseText = footer.querySelector<HTMLElement>('[data-release-text]')!;
  const todayBtn = footer.querySelector<HTMLButtonElement>('[data-calendar-today]')!;
  const todayDot = footer.querySelector<HTMLElement>('[data-today-dot]')!;
  const todayArrowLeft = footer.querySelector<HTMLElement>('[data-today-arrow-left]')!;
  const todayArrowRight = footer.querySelector<HTMLElement>('[data-today-arrow-right]')!;

  bindRovingOptions(host, '.air-datepicker-cell', signal);

  let picker: AirDatepicker<HTMLElement>;

  const updateFooter = () => {
    const todayIso = localToday();
    const viewY = picker.viewDate.getFullYear();
    const viewM = picker.viewDate.getMonth();
    const viewK = monthKey(viewY, viewM);

    const todayParts = isoYearMonth(todayIso);
    const todayK = monthKey(todayParts.year, todayParts.month);
    const todayInView = picker.currentView === 'days' && viewK === todayK;
    todayDot.hidden = !todayInView;
    todayArrowLeft.hidden = todayInView || todayK > viewK;
    todayArrowRight.hidden = todayInView || todayK < viewK;
    todayBtn.dataset.inView = String(todayInView);

    if (releaseIso) {
      const relParts = isoYearMonth(releaseIso);
      const relK = monthKey(relParts.year, relParts.month);
      const relInView = picker.currentView === 'days' && viewK === relK;
      const isFuture = releaseIso > todayIso;
      releaseBtn.hidden = false;
      releaseBtn.dataset.releaseState = isFuture ? 'future' : 'past';
      releaseBtn.dataset.inView = String(relInView);
      releaseText.textContent = formatDate(releaseIso);
      releaseDot.hidden = !relInView;
      releaseArrow.hidden = relInView;
      if (!relInView) releaseArrow.textContent = relK < viewK ? '←' : '→';
    } else {
      releaseBtn.hidden = true;
    }
  };

  const updateHeader = () => {
    const year = picker.viewDate.getFullYear();
    header.querySelector('[data-calendar-year]')!.textContent = picker.currentView === 'years'
      ? `${Math.floor(year / 10) * 10}–${Math.floor(year / 10) * 10 + 9}` : String(year);
    const month = header.querySelector<HTMLButtonElement>('[data-calendar-month]')!;
    month.textContent = localeEn.months[picker.viewDate.getMonth()];
    month.hidden = picker.currentView !== 'days';
    updateFooter();
    onViewChange?.();
    queueMicrotask(() => {
      if (signal.aborted || !container.isConnected) return;
      const cells = [...container.querySelectorAll<HTMLElement>('.air-datepicker-cell:not(.-disabled-)')];
      const active = cells.find(cell => cell === document.activeElement)
        || cells.find(cell => cell.tabIndex === 0)
        || cells.find(cell => cell.classList.contains('-current-'))
        || cells[0];
      cells.forEach(cell => { cell.tabIndex = cell === active ? 0 : -1; });
    });
  };

  picker = new AirDatepicker(host, {
    inline: true,
    locale: { ...localeEn, daysMin: localeEn.daysShort },
    firstDay: 0,
    fixedHeight: true,
    toggleSelected: false,
    maxDate: maxIso ? pickerDate(maxIso) : false,
    onChangeViewDate: updateHeader,
    onChangeView: updateHeader,
    onRenderCell: ({ date, cellType }) => {
      const iso = localToday(date);
      const attrs: Record<string, string> = {
        tabindex: iso === (selectedIso || localToday()) ? '0' : '-1',
        role: 'button',
        'aria-pressed': String(cellType === 'day' && iso === selectedIso),
        'aria-label': cellType === 'day'
          ? formatDate(iso)
          : cellType === 'month'
            ? localeEn.months[date.getMonth()]
            : String(date.getFullYear()),
      };
      if (cellType === 'day' && releaseIso && iso === releaseIso) {
        attrs['data-calendar-release-day'] = releaseIso > localToday() ? 'future' : 'past';
      }
      return { attrs };
    },
    onSelect: ({ date }) => {
      if (!(date instanceof Date)) return;
      const iso = localToday(date);
      if (maxIso && iso > maxIso) return;
      selectedIso = iso;
      onSelect(iso);
    },
  });

  header.addEventListener('click', event => {
    const button = (event.target as Element).closest<HTMLButtonElement>('button');
    if (!button) return;
    if (button.hasAttribute('data-calendar-year')) picker.setCurrentView('years');
    else if (button.hasAttribute('data-calendar-month')) picker.setCurrentView('months');
    else {
      const amount = Number(button.dataset.calendarShift);
      if (Math.abs(amount) === 1 && picker.currentView !== 'days') amount < 0 ? picker.prev() : picker.next();
      else {
        const date = new Date(picker.viewDate);
        date.setDate(1);
        date.setMonth(date.getMonth() + amount);
        picker.setViewDate(date);
      }
    }
    updateHeader();
  }, { signal });

  releaseBtn.addEventListener('click', () => {
    if (!releaseIso) return;
    const target = pickerDate(releaseIso);
    picker.setCurrentView('days');
    picker.setViewDate(target);
    if (!maxIso || releaseIso <= maxIso) {
      selectedIso = releaseIso;
      void picker.selectDate(target, { silent: true });
      updateHeader();
      onSelect(releaseIso);
    } else {
      updateHeader();
    }
  }, { signal });

  todayBtn.addEventListener('click', () => {
    const todayIso = localToday();
    const target = pickerDate(todayIso);
    picker.setCurrentView('days');
    picker.setViewDate(target);
    if (!maxIso || todayIso <= maxIso) {
      selectedIso = todayIso;
      void picker.selectDate(target, { silent: true });
      updateHeader();
      onSelect(todayIso);
    } else {
      updateHeader();
    }
  }, { signal });

  container.addEventListener('keydown', event => {
    const cell = (event.target as Element).closest<HTMLElement>('.air-datepicker-cell');
    if (!cell) return;
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault();
      cell.click();
    } else if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(event.key)) {
      event.preventDefault();
      const cells = Array.from(cell.parentElement!.querySelectorAll<HTMLElement>('.air-datepicker-cell:not(.-disabled-)'));
      const columns = picker.currentView === 'days' ? 7 : picker.currentView === 'months' ? 3 : 4;
      const delta = event.key === 'ArrowLeft' ? -1 : event.key === 'ArrowRight' ? 1 : event.key === 'ArrowUp' ? -columns : columns;
      cells[(cells.indexOf(cell) + delta + cells.length) % cells.length]?.focus();
    }
  }, { signal });

  const syncSelection = () => {
    picker.clear({ silent: true });
    if (selectedIso) {
      const target = pickerDate(selectedIso);
      void picker.selectDate(target, { silent: true });
      picker.setViewDate(target);
    }
    updateHeader();
  };

  syncSelection();

  const destroy = () => {
    picker.destroy();
    header.remove();
    host.remove();
    footer.remove();
  };
  signal.addEventListener('abort', destroy, { once: true });

  return {
    setValue(iso) {
      selectedIso = validIso(iso);
      syncSelection();
    },
    setReleaseDate(iso) {
      const next = validIso(iso);
      if (next === releaseIso) return;
      releaseIso = next;
      picker.update({});
      updateHeader();
    },
    setMaxDate(iso) {
      const next = validIso(iso);
      if (next === maxIso) return;
      maxIso = next;
      picker.update({ maxDate: maxIso ? pickerDate(maxIso) : false });
      updateHeader();
    },
    openView(iso) {
      picker.setCurrentView('days');
      const target = validIso(iso) || selectedIso || localToday();
      picker.setViewDate(pickerDate(target));
      updateHeader();
    },
    refresh() {
      picker.update({});
      updateHeader();
    },
    destroy,
  };
}

export function setupCalendarDateInputs(root: ParentNode, signal: AbortSignal, options: {returnFocus?: 'display' | 'trigger'} = {}) {
  const refreshers: Array<() => void> = [];
  const android = /Android/i.test(navigator.userAgent);
  root.querySelectorAll<HTMLElement>('[data-calendar-input]').forEach(control => {
    const input = control.querySelector<HTMLInputElement>('[data-date-iso]')!;
    const display = control.querySelector<HTMLInputElement>('[data-date-display]')!;
    const trigger = control.querySelector<HTMLButtonElement>('[data-date-picker]')!;
    const returnFocus = () => (options.returnFocus === 'trigger' ? trigger : display).focus({preventScroll:true});
    const readReleaseDate = () => control.closest<HTMLElement>('[data-calendar-release-date]')?.dataset.calendarReleaseDate || '';
    let calendar: SharedCalendarHandle | undefined;
    let panel: HTMLDivElement | undefined;
    let opened = false;
    let generation = 0;
    const valid = (message = '') => {
      display.setCustomValidity(message);
      display.setAttribute('aria-invalid', String(Boolean(message)));
    };
    const syncCalendar = () => {
      if (!calendar) return;
      calendar.setReleaseDate(readReleaseDate());
      calendar.setValue(input.value);
    };
    const refresh = () => {
      display.value = formatDate(input.value);
      display.removeAttribute('placeholder');
      valid();
      syncCalendar();
    };
    const close = async (immediate = false) => {
      if (!panel || !opened) return;
      opened = false;
      const token = ++generation;
      display.setAttribute('aria-expanded', 'false');
      trigger.setAttribute('aria-expanded', 'false');
      if (!immediate) await dismiss(panel);
      if (generation === token && panel.matches(':popover-open')) panel.hidePopover();
    };
    const position = () => {
      if (!panel || !opened) return;
      const rect = control.getBoundingClientRect();
      const viewport = window.visualViewport;
      const left = viewport?.offsetLeft ?? 0;
      const top = viewport?.offsetTop ?? 0;
      const width = viewport?.width ?? innerWidth;
      const height = viewport?.height ?? innerHeight;
      panel.style.left = `${Math.max(left + 8, Math.min(rect.left, left + width - panel.offsetWidth - 8))}px`;
      const below = rect.bottom + 6;
      panel.style.top = `${Math.max(top + 8, Math.min(below + panel.offsetHeight <= top + height - 8 ? below : rect.top - panel.offsetHeight - 6, top + height - panel.offsetHeight - 8))}px`;
    };
    const open = () => {
      if (input.disabled || display.disabled) return;
      if (android) {
        if (typeof input.showPicker === 'function') input.showPicker();
        return;
      }
      if (opened) return;
      if (!panel) {
        panel = document.createElement('div');
        panel.className = 'calendar-popover';
        panel.id = `${display.id}-calendar`;
        panel.popover = 'manual';
        panel.setAttribute('role', 'dialog');
        panel.setAttribute('aria-label', trigger.getAttribute('aria-label')!);
        // Stay inside the modal's active subtree, but escape its scroll clipping via top layer.
        control.append(panel);
        calendar = createSharedCalendar(panel, {
          signal,
          value: input.value,
          releaseDate: readReleaseDate(),
          onViewChange: position,
          onSelect: iso => {
            input.value = iso;
            display.value = formatDate(iso);
            valid();
            input.dispatchEvent(new Event('change', {bubbles:true}));
            void close();
            returnFocus();
          },
        });
        for (const element of [display, trigger]) {
          element.setAttribute('aria-controls', panel.id);
          element.setAttribute('aria-haspopup', 'dialog');
        }
      }
      generation++;
      opened = true;
      calendar!.setReleaseDate(readReleaseDate());
      calendar!.setValue(input.value);
      calendar!.openView(input.value || localToday());
      panel.showPopover();
      position();
      reveal(panel);
      display.setAttribute('aria-expanded', 'true');
      trigger.setAttribute('aria-expanded', 'true');
    };
    refreshers.push(() => { void close(true); refresh(); });
    display.addEventListener('input', () => {
      const raw = display.value.trim();
      const iso = raw ? parseDateInput(raw) : '';
      valid(iso === null ? `Enter a date in the format ${dateInputPlaceholder()}.` : '');
      if (iso !== null) { input.value = iso; syncCalendar(); }
    }, {signal});
    display.addEventListener('blur', event => {
      if (display.validity.valid) refresh();
      if (!control.contains(event.relatedTarget as Node)) void close();
    }, {signal});
    input.addEventListener('change', refresh, {signal});
    control.addEventListener('click', event => {
      if (!panel?.contains(event.target as Node)) open();
    }, {signal});
    display.addEventListener('keydown', event => {
      if (event.key === 'ArrowDown') {
        event.preventDefault();
        open();
        const cell = panel?.querySelector<HTMLElement>('.air-datepicker-cell.-selected-')
          ?? panel?.querySelector<HTMLElement>('.air-datepicker-cell.-current-')
          ?? panel?.querySelector<HTMLElement>('.air-datepicker-cell');
        cell?.focus();
      }
    }, {signal});
    document.addEventListener('pointerdown', event => {
      if (!control.contains(event.target as Node)) void close();
    }, {signal, capture:true});
    document.addEventListener('keydown', event => {
      if (opened && event.key === 'Escape') {
        event.preventDefault(); event.stopImmediatePropagation();
        void close(); returnFocus();
      }
    }, {signal, capture:true});
    document.addEventListener('focusin', event => {
      if (!control.contains(event.target as Node)) void close();
    }, {signal});
    window.addEventListener('resize', position, {signal});
    window.visualViewport?.addEventListener('resize', position, {signal});
    document.addEventListener('scroll', position, {signal, capture:true});
    const dialog = control.closest('dialog');
    dialog?.addEventListener('close', () => { void close(true); }, {signal});
    const observer = new MutationObserver(() => { if (dialog?.hasAttribute('data-motion-closing')) void close(true); });
    if (dialog) observer.observe(dialog, {attributes:true, attributeFilter:['data-motion-closing']});
    input.form?.addEventListener('reset', () => queueMicrotask(() => { if (!signal.aborted) { void close(true); refresh(); } }), {signal});
    signal.addEventListener('abort', () => { observer.disconnect(); void close(true); calendar?.destroy(); panel?.remove(); }, {once:true});
  });
  const refresh = () => refreshers.forEach(callback => callback());
  document.addEventListener('anylist:date-region-change', refresh, {signal});
  window.addEventListener('languagechange', refresh, {signal});
  refresh();
  return refresh;
}
