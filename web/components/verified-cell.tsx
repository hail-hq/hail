import { isStale, daysSince, STALE_AFTER_DAYS } from '@/lib/staleness';
import { useAsOf } from './render-time';

export function VerifiedCell({ date }: { date: string }) {
  const asOf = useAsOf();
  return (
    <span>
      <span style={{ fontFamily: 'var(--font-mono)', fontSize: 11, color: 'var(--color-mute)' }}>
        {date}
      </span>
      {isStale(date, STALE_AFTER_DAYS, asOf) && <span className="stale-pill">Stale {daysSince(date, asOf)}d</span>}
    </span>
  );
}
