import type { LLMRow, STTRow, TTSRow } from "@/lib/types";
import { CopyableCode } from "./copyable-code";
import { isStale, daysSince, STALE_AFTER_DAYS } from "@/lib/staleness";
import {
  formatCloning,
  langs,
  priceLabel,
  rowPrice,
  ttsPrice,
} from "@/lib/format";
import { compareHrefRemove } from "@/lib/url";
import { TableWrap } from "./table-wrap";
import {
  comparisonKey,
  type ComparisonCategory,
  type ComparisonModel,
} from "@/lib/comparison-key";

type Cell = React.ReactNode;
type CompareRow = { label: string; cells: Cell[]; emphasis?: boolean };

function StaleMaybe({ date, asOf }: { date: string; asOf?: Date }) {
  return isStale(date, STALE_AFTER_DAYS, asOf) ? (
    <span className="stale-pill">Stale {daysSince(date, asOf)}d</span>
  ) : null;
}

function CompareGrid({
  category,
  models,
  currentIds,
  rows,
  removable = true,
}: {
  category: ComparisonCategory;
  models: (ComparisonModel & { api_endpoint?: string })[];
  currentIds: string[];
  rows: CompareRow[];
  removable?: boolean;
}) {
  return (
    <TableWrap>
      <table className="compare-table">
        <thead>
          <tr>
            <th className="compare-attr"> </th>
            {models.map((m) => (
              <th
                key={comparisonKey(category, m)}
                className="compare-model-head"
              >
                <div className="compare-model-head-inner">
                  <div className="compare-model-prov">{m.provider}</div>
                  <div className="compare-model-name">{m.display_name}</div>
                  {m.api_endpoint ? (
                    <code>{new URL(m.api_endpoint).pathname}</code>
                  ) : (
                    <CopyableCode value={m.model_id} />
                  )}
                  {removable && (
                    <a
                      href={compareHrefRemove(
                        currentIds,
                        comparisonKey(category, m),
                      )}
                      className="compare-remove"
                      rel="nofollow"
                      title={`Remove ${m.display_name}`}
                      aria-label={`Remove ${m.display_name} from comparison`}
                    >
                      ×
                    </a>
                  )}
                </div>
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr
              key={r.label}
              className={r.emphasis ? "compare-row-emphasis" : undefined}
            >
              <th className="compare-attr-label">{r.label}</th>
              {r.cells.map((c, j) => (
                <td key={models[j] ? comparisonKey(category, models[j]) : j}>
                  {c}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </TableWrap>
  );
}

export function LLMCompareTable({
  models,
  currentIds,
  removable = true,
  asOf,
}: {
  models: LLMRow[];
  currentIds: string[];
  removable?: boolean;
  asOf?: Date;
}) {
  const rows: CompareRow[] = [
    {
      label: priceLabel(models, "Output $/MTok", "Output /MTok"),
      cells: models.map((m) => rowPrice(m, "output_per_mtok_usd", 2)),
      emphasis: true,
    },
    {
      label: priceLabel(models, "Input $/MTok", "Input /MTok"),
      cells: models.map((m) => rowPrice(m, "input_per_mtok_usd", 2)),
    },
    {
      label: priceLabel(models, "Cached input $/MTok", "Cached input /MTok"),
      cells: models.map((m) => rowPrice(m, "cache_read_per_mtok_usd", 4)),
    },
    {
      label: "Context window",
      cells: models.map((m) => m.context_window.toLocaleString("en-US")),
    },
    {
      label: "Output cap",
      cells: models.map((m) => m.max_output_tokens.toLocaleString("en-US")),
    },
    {
      label: "Modalities",
      cells: models.map(
        (m) =>
          `in: ${m.modalities.input.join(", ")} / out: ${m.modalities.output.join(", ")}`,
      ),
    },
    {
      label: "Tool use",
      cells: models.map((m) => (m.supports_tool_use ? "✓" : "—")),
    },
    {
      label: "Structured output",
      cells: models.map((m) => (m.structured_output ? "✓" : "—")),
    },
    { label: "Family", cells: models.map((m) => m.model_family ?? "—") },
    {
      label: "Knowledge cutoff",
      cells: models.map((m) => m.knowledge_cutoff ?? "—"),
    },
    {
      label: "Verified",
      cells: models.map((m) => (
        <span>
          <span className="compare-verified-date">{m.last_verified}</span>
          <StaleMaybe date={m.last_verified} asOf={asOf} />
        </span>
      )),
    },
    {
      label: "Source",
      cells: models.map((m) => (
        <a className="compare-source" href={m.source_url} rel="noopener">
          provider page ↗
        </a>
      )),
    },
  ];
  return (
    <CompareGrid
      category="llm"
      models={models}
      currentIds={currentIds}
      rows={rows}
      removable={removable}
    />
  );
}

export function STTCompareTable({
  models,
  currentIds,
  removable = true,
  asOf,
}: {
  models: STTRow[];
  currentIds: string[];
  removable?: boolean;
  asOf?: Date;
}) {
  const rows: CompareRow[] = [
    {
      label: priceLabel(models, "$/min", "Price/min"),
      cells: models.map((m) => rowPrice(m, "price_per_minute_usd", 6)),
      emphasis: true,
    },
    {
      label: priceLabel(models, "$/min batch", "Price/min batch"),
      cells: models.map((m) => rowPrice(m, "price_per_minute_batch_usd", 6)),
    },
    { label: "Streaming", cells: models.map((m) => (m.streaming ? "✓" : "—")) },
    { label: "Realtime", cells: models.map((m) => (m.realtime ? "✓" : "—")) },
    { label: "Languages", cells: models.map((m) => langs(m.languages)) },
    { label: "Diarization", cells: models.map((m) => m.diarization ?? "—") },
    {
      label: "TTFW",
      cells: models.map((m) =>
        m.time_to_first_word_ms !== undefined
          ? `${m.time_to_first_word_ms}ms`
          : "—",
      ),
    },
    {
      label: "Verified",
      cells: models.map((m) => (
        <span>
          <span className="compare-verified-date">{m.last_verified}</span>
          <StaleMaybe date={m.last_verified} asOf={asOf} />
        </span>
      )),
    },
    {
      label: "Source",
      cells: models.map((m) => (
        <a className="compare-source" href={m.source_url} rel="noopener">
          provider page ↗
        </a>
      )),
    },
  ];
  return (
    <CompareGrid
      category="stt"
      models={models}
      currentIds={currentIds}
      rows={rows}
      removable={removable}
    />
  );
}

export function TTSCompareTable({
  models,
  currentIds,
  removable = true,
  asOf,
}: {
  models: TTSRow[];
  currentIds: string[];
  removable?: boolean;
  asOf?: Date;
}) {
  const rows: CompareRow[] = [
    {
      label: "Price",
      cells: models.map(ttsPrice),
      emphasis: true,
    },
    { label: "Voice quality", cells: models.map((m) => m.voice_quality) },
    {
      label: "Voice cloning",
      cells: models.map((m) => formatCloning(m.voice_cloning, "✓ included")),
    },
    {
      label: "Voice count",
      cells: models.map((m) => {
        const c = m.voices_count ?? m.voice_count;
        return c !== undefined ? c.toLocaleString("en-US") : "—";
      }),
    },
    { label: "Languages", cells: models.map((m) => langs(m.languages)) },
    {
      label: "SSML support",
      cells: models.map((m) => (m.ssml_supported ? "✓" : "—")),
    },
    {
      label: "TTFB",
      cells: models.map((m) =>
        m.time_to_first_byte_ms !== undefined
          ? `${m.time_to_first_byte_ms}ms`
          : "—",
      ),
    },
    {
      label: "Output formats",
      cells: models.map((m) =>
        m.output_formats ? m.output_formats.join(", ") : "—",
      ),
    },
    {
      label: "Verified",
      cells: models.map((m) => (
        <span>
          <span className="compare-verified-date">{m.last_verified}</span>
          <StaleMaybe date={m.last_verified} asOf={asOf} />
        </span>
      )),
    },
    {
      label: "Source",
      cells: models.map((m) => (
        <a className="compare-source" href={m.source_url} rel="noopener">
          provider page ↗
        </a>
      )),
    },
  ];
  return (
    <CompareGrid
      category="tts"
      models={models}
      currentIds={currentIds}
      rows={rows}
      removable={removable}
    />
  );
}
