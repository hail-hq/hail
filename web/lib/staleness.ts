const MS_PER_DAY = 1000 * 60 * 60 * 24;
/** A price not checked for this many days shows a Stale pill. */
export const STALE_AFTER_DAYS = 30;

export function isStale(lastVerified: string, maxAgeDays = STALE_AFTER_DAYS, now = new Date()): boolean {
  const verifiedMs = new Date(lastVerified + 'T00:00:00Z').getTime();
  return now.getTime() - verifiedMs > maxAgeDays * MS_PER_DAY;
}

export function daysSince(lastVerified: string, now = new Date()): number {
  const verifiedMs = new Date(lastVerified + 'T00:00:00Z').getTime();
  return Math.floor((now.getTime() - verifiedMs) / MS_PER_DAY);
}
