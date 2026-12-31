/** Run independent items with bounded concurrency while retaining input order. */
export async function runWithConcurrency(items, concurrency, worker) {
  if (!Number.isInteger(concurrency) || concurrency < 1) throw new Error('Concurrency must be a positive integer.');
  const results = new Array(items.length);
  let nextIndex = 0;
  let firstError;
  async function consume() {
    while (true) {
      const index = nextIndex++;
      if (index >= items.length) return;
      try {
        results[index] = await worker(items[index], index);
      } catch (error) {
        firstError ||= error;
      }
    }
  }
  await Promise.all(Array.from({length: Math.min(concurrency, items.length)}, consume));
  if (firstError) throw firstError;
  return results;
}
