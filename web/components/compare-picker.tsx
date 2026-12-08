"use client";

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import posthog from "posthog-js";
import {
  LLMCompareTable,
  STTCompareTable,
  TTSCompareTable,
} from "./compare-table";
import { MAX_COMPARE, compareHref } from "@/lib/url";
import type { LLMRow, STTRow, TTSRow } from "@/lib/types";
import {
  comparisonKey,
  type ComparisonCategory,
  type ComparisonModel,
} from "@/lib/comparison-key";

type Props = {
  llm: LLMRow[];
  stt: STTRow[];
  tts: TTSRow[];
  renderedAt: number;
};

const noSubscription = () => () => {};
const readLinkedModels = () =>
  new URLSearchParams(window.location.search).get("m") ?? "";
const STT_MODES = [
  "batch-standard",
  "batch-realtime",
  "streaming-standard",
  "streaming-realtime",
];

function parseIds(raw: string | null, knownIds: Map<string, string>): string[] {
  const filtered = (raw ?? "")
    .split(",")
    .map((s) => knownIds.get(s.trim()))
    .filter((id): id is string => id !== undefined);
  return [...new Set(filtered)].slice(0, MAX_COMPARE);
}

export function CompareModels({ llm, stt, tts, renderedAt }: Props) {
  // Deep-linked ?m= ids are validated against the real catalog before they
  // ever reach state, so a garbage id can never occupy one of the
  // MAX_COMPARE slots and silently block later adds.
  const knownIds = useMemo(() => {
    const known = new Map<string, string>();
    const singleProducts = new Map<string, string | null>();
    const groups: [ComparisonCategory, ComparisonModel[]][] = [
      ["llm", llm],
      ["stt", stt],
      ["tts", tts],
    ];
    for (const [category, models] of groups)
      for (const model of models) {
        const key = comparisonKey(category, model);
        known.set(key, key);
        // Existing bare-ID links keep selecting the original first catalog match.
        if (!known.has(model.model_id)) known.set(model.model_id, key);
        if (category === "stt") {
          const product = key.slice(0, key.lastIndexOf(":"));
          singleProducts.set(product, singleProducts.has(product) ? null : key);
        }
      }
    // Capability corrections can change a mode. Reuse older keys only
    // when the provider and model ID identify a single catalog product.
    for (const [product, key] of singleProducts) {
      if (!key) continue;
      for (const mode of STT_MODES) known.set(`${product}:${mode}`, key);
    }
    return known;
  }, [llm, stt, tts]);
  // The CDN's first HTML is shared by all query strings.
  const linked = useSyncExternalStore(
    noSubscription,
    readLinkedModels,
    () => null,
  );
  const linkedIds = useMemo(
    () => parseIds(linked, knownIds),
    [linked, knownIds],
  );
  const [selection, setIds] = useState<string[] | null>(null);
  const ids = selection ?? linkedIds;
  const capturedArrival = useRef(false);

  const selectedLLM = ids
    .map((id) => llm.find((m) => comparisonKey("llm", m) === id))
    .filter(Boolean) as LLMRow[];
  const selectedSTT = ids
    .map((id) => stt.find((m) => comparisonKey("stt", m) === id))
    .filter(Boolean) as STTRow[];
  const selectedTTS = ids
    .map((id) => tts.find((m) => comparisonKey("tts", m) === id))
    .filter(Boolean) as TTSRow[];
  const total = selectedLLM.length + selectedSTT.length + selectedTTS.length;
  const currentIds = ids;

  // Keep the URL shareable without triggering a navigation or a server render.
  useEffect(() => {
    if (linked === null) return;
    const href = compareHref(ids);
    if (window.location.pathname + window.location.search !== href) {
      window.history.replaceState(null, "", href);
    }
  }, [ids, linked]);

  // One event per arrival with a selection.
  useEffect(() => {
    if (linked === null || capturedArrival.current) return;
    capturedArrival.current = true;
    if (ids.length === 0) return;
    posthog.capture("compare_viewed", {
      model_count: ids.length,
      llm_count: selectedLLM.length,
      stt_count: selectedSTT.length,
      tts_count: selectedTTS.length,
      model_ids: [...selectedLLM, ...selectedSTT, ...selectedTTS].map(
        (model) => model.model_id,
      ),
      model_keys: ids,
    });
  }, [ids, linked, selectedLLM, selectedSTT, selectedTTS]);

  const add = useCallback(
    (id: string) => {
      setIds((previous) => {
        const current = previous ?? linkedIds;
        return current.includes(id) || current.length >= MAX_COMPARE
          ? current
          : [...current, id];
      });
    },
    [linkedIds],
  );

  const clear = useCallback(() => {
    posthog.capture("compare_cleared");
    setIds([]);
  }, []);

  // Match the static response during hydration, then use the browser clock.
  const asOf = linked === null ? new Date(renderedAt) : new Date();
  const today = asOf.toISOString().slice(0, 10);

  return (
    <>
      <div className="dispatch-tape">
        <div className="wrap row">
          <div className="left">
            <span className="dot">●</span> hail.so / dispatch · {today} ·
            compare
          </div>
          <div className="right">
            file: <b>compare</b> · {total} of {MAX_COMPARE} slots
          </div>
        </div>
      </div>

      <div className="wrap costs-compare-summary">
        <aside className="filed-panel">
          <b>Compare</b>
          <span>Up to {MAX_COMPARE} models, side-by-side.</span>
          <dl>
            <dt>Selected</dt>
            <dd>{total}</dd>
            <dt>LLM</dt>
            <dd>{selectedLLM.length}</dd>
            <dt>STT</dt>
            <dd>{selectedSTT.length}</dd>
            <dt>TTS</dt>
            <dd>{selectedTTS.length}</dd>
          </dl>
        </aside>
      </div>

      <div className="toolbar">
        <div className="wrap row">
          <a href="/costs" className="btn btn-outline">
            ← All costs
          </a>
          {total > 0 && (
            <button type="button" className="btn btn-outline" onClick={clear}>
              Clear
            </button>
          )}
          <div className="anchors costs-compare-anchors">
            {selectedLLM.length > 0 && <a href="#cmp-llm">LLM</a>}
            {selectedSTT.length > 0 && <a href="#cmp-stt">STT</a>}
            {selectedTTS.length > 0 && <a href="#cmp-tts">TTS</a>}
          </div>
        </div>
      </div>

      {selectedLLM.length > 0 && (
        <section className="cat" id="cmp-llm">
          <div className="wrap">
            <div className="cat-bar">
              <span className="num">01</span>
              <h2>Large language models</h2>
              <span className="count">
                {selectedLLM.length}{" "}
                {selectedLLM.length === 1 ? "model" : "models"}
              </span>
            </div>
            <LLMCompareTable
              models={selectedLLM}
              currentIds={currentIds}
              asOf={asOf}
            />
          </div>
        </section>
      )}

      {selectedSTT.length > 0 && (
        <section className="cat" id="cmp-stt">
          <div className="wrap">
            <div className="cat-bar">
              <span className="num">02</span>
              <h2>Speech to text</h2>
              <span className="count">
                {selectedSTT.length}{" "}
                {selectedSTT.length === 1 ? "model" : "models"}
              </span>
            </div>
            <STTCompareTable
              models={selectedSTT}
              currentIds={currentIds}
              asOf={asOf}
            />
          </div>
        </section>
      )}

      {selectedTTS.length > 0 && (
        <section className="cat" id="cmp-tts">
          <div className="wrap">
            <div className="cat-bar">
              <span className="num">03</span>
              <h2>Text to speech</h2>
              <span className="count">
                {selectedTTS.length}{" "}
                {selectedTTS.length === 1 ? "model" : "models"}
              </span>
            </div>
            <TTSCompareTable
              models={selectedTTS}
              currentIds={currentIds}
              asOf={asOf}
            />
          </div>
        </section>
      )}

      <section className="costs-model-picker" id="cmp-add">
        <div className="wrap">
          {total === 0 && (
            <div className="costs-compare-empty">
              <strong>No models selected</strong>
              <p>Pick at least two models below to see them side-by-side.</p>
            </div>
          )}

          <h2>{total === 0 ? "Available models" : "Add another model"}</h2>
          <ModelGroup
            category="llm"
            label="LLMs"
            models={llm}
            currentIds={currentIds}
            disabled={linked === null}
            onAdd={add}
          />
          <ModelGroup
            category="stt"
            label="Speech-to-Text"
            models={stt}
            currentIds={currentIds}
            disabled={linked === null}
            onAdd={add}
          />
          <ModelGroup
            category="tts"
            label="Text-to-Speech"
            models={tts}
            currentIds={currentIds}
            disabled={linked === null}
            onAdd={add}
          />
        </div>
      </section>
    </>
  );
}

function ModelGroup({
  category,
  label,
  models,
  currentIds,
  disabled,
  onAdd,
}: {
  category: ComparisonCategory;
  label: string;
  models: ComparisonModel[];
  currentIds: string[];
  disabled: boolean;
  onAdd: (id: string) => void;
}) {
  const available = models.filter(
    (m) => !currentIds.includes(comparisonKey(category, m)),
  );
  if (available.length === 0) return null;
  return (
    <div className="costs-model-group">
      <h3>{label}</h3>
      <div className="costs-model-options">
        {available.map((m) => (
          <button
            key={comparisonKey(category, m)}
            data-model-key={comparisonKey(category, m)}
            type="button"
            className="add-pill"
            disabled={disabled || currentIds.length >= MAX_COMPARE}
            onClick={() => {
              posthog.capture("model_added_to_compare", {
                model_id: m.model_id,
                model_key: comparisonKey(category, m),
                provider: m.provider,
                category: label,
              });
              onAdd(comparisonKey(category, m));
            }}
          >
            <span className="add-pill-plus">+</span>
            <span>
              <span className="add-pill-prov">{m.provider}</span>{" "}
              {m.display_name}
            </span>
          </button>
        ))}
      </div>
    </div>
  );
}
