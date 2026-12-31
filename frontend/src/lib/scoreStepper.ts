export function nextStepperValue(value: number, direction: 1 | -1, increment: number, min: number, max: number): number {
  const steps = (Number.isFinite(value) ? value : min) / increment;
  const next = direction > 0 ? Math.floor(steps + 1e-9) + 1 : Math.ceil(steps - 1e-9) - 1;
  return Math.max(min, Math.min(max, Number((next * increment).toFixed(10))));
}

const bindings = new WeakMap<HTMLInputElement, AbortController>();

/** Parse a manually entered score, accepting `.` or `,` and truncating beyond X.Y. */
export function truncateScoreValue(raw: string): number {
  const normalized = raw.trim().replace(',', '.');
  if (!normalized) return 0;
  const match = normalized.match(/^(\d+)(?:\.(\d*))?$/);
  let num: number;
  if (match) {
    const whole = Number(match[1]);
    const tenth = match[2] ? Number(match[2][0]) : 0;
    num = whole + tenth / 10;
  } else {
    const parsed = Number(normalized);
    if (!Number.isFinite(parsed) || parsed <= 0) return 0;
    num = Math.trunc((parsed + 1e-9) * 10) / 10;
  }
  if (!Number.isFinite(num) || num <= 0) return 0;
  if (num >= 10) return 10;
  return Number(num.toFixed(1));
}

export function formatScoreInput(value: number): string {
  if (!Number.isFinite(value) || value <= 0) return '0';
  return Number(Math.min(10, value).toFixed(1)).toString();
}

/** Normalize a manually entered score for display/submission (max 1 decimal place). */
export function normalizeScoreInput(raw: string): string {
  if (raw.trim() === '') return '';
  return formatScoreInput(truncateScoreValue(raw));
}

/** Apply the live field maximum before native validity checks or draft updates. */
export function capNumberInput(input: HTMLInputElement): void {
  if (input.disabled || input.readOnly || input.max === '') return;
  if (input.valueAsNumber > Number(input.max)) input.value = input.max;
}

/** Score controls step in 0.5 increments via buttons while manual input truncates to 0.1. */
export function setupScoreSteppers(root: ParentNode, signal?: AbortSignal): void {
  root.querySelectorAll<HTMLElement>('[data-score-stepper], [data-number-stepper]').forEach(stepper => {
    const isScore = stepper.hasAttribute('data-score-stepper');
    const input = stepper.querySelector<HTMLInputElement>(isScore ? 'input' : 'input[type="number"]');
    if (!input) return;
    bindings.get(input)?.abort();
    const controller = new AbortController();
    bindings.set(input, controller);
    signal?.addEventListener('abort', () => controller.abort(), {once:true, signal:controller.signal});

    if (isScore) {
      const normalizeField = () => {
        if (input.disabled || input.readOnly) return;
        const normalized = normalizeScoreInput(input.value);
        if (input.value !== normalized) input.value = normalized;
      };
      input.addEventListener('change', normalizeField, {signal:controller.signal});
      input.addEventListener('blur', normalizeField, {signal:controller.signal});
    } else {
      const capValue = () => capNumberInput(input);
      input.addEventListener('input', capValue, {signal:controller.signal});
      input.addEventListener('change', capValue, {signal:controller.signal});
    }

    const step = (direction: 1 | -1) => {
      if (input.disabled || input.readOnly) return;
      const min = input.min === '' ? 0 : Number(input.min);
      const max = input.max === '' ? Infinity : Number(input.max);
      const offset = Number(stepper.dataset.stepIncrement);
      if (isScore) {
        const increment = offset || 0.5;
        const current = truncateScoreValue(input.value);
        const next = Math.max(min, Math.min(max, Number((current + direction * increment).toFixed(1))));
        input.value = formatScoreInput(next);
      } else {
        const increment = Number(input.step) || 1;
        const current = input.valueAsNumber;
        const next = offset
          ? Math.max(min, Math.min(max, Number(((Number.isFinite(current) ? current : min) + direction * offset).toFixed(10))))
          : nextStepperValue(current, direction, increment, min, max);
        input.value = String(next);
      }
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.dispatchEvent(new Event('change', { bubbles: true }));
    };

    input.addEventListener('keydown', event => {
      if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return;
      event.preventDefault();
      step(event.key === 'ArrowUp' ? 1 : -1);
    }, {signal:controller.signal});
    stepper.querySelectorAll<HTMLButtonElement>('[data-score-step]').forEach(button => {
      button.addEventListener('click', () => step(button.dataset.scoreStep === 'up' ? 1 : -1), {signal:controller.signal});
    });
  });
}
