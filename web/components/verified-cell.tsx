'use client';

import { isStale, daysSince, STALE_AFTER_DAYS } from '@/lib/staleness';
import { useAsOf } from './render-time';

/** "Stale 32d" when a price was last checked too long ago, else nothing. */
export function StalePill({ date, asOf }: { date: string; asOf?: Date }) {
  const now = useAsOf();
  const at = asOf ?? now;
  return isStale(date, STALE_AFTER_DAYS, at) ? (
    <span className="stale-pill">Stale {daysSince(date, at)}d</span>
  ) : null;
}

export function VerifiedCell({ date }: { date: string }) {
  return (
    <span>
      <span style={{ fontFamily: 'var(--font-mono)', fontSize: 11, color: 'var(--color-mute)' }}>
        {date}
      </span>
      <StalePill date={date} />
    </span>
  );
}
