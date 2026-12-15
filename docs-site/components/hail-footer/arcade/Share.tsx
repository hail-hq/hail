"use client";

import { useEffect, useState, useSyncExternalStore } from "react";
import { ARCADE_TELEMETRY, arcadeImagePath, arcadeSharePath, getArcadeContext, getArcadeSource, type ArcadeView, type GameId } from "./catalog";
import styles from "./arcade.module.css";

type Props = { game: GameId; view: ArcadeView; target: string; text: string; score?: number };
const subscribe = () => () => {};
const LIVE_ORIGIN = "https://hail.so";

export function ArcadeShare({ game, view, target, text, score }: Props) {
  const canShare = useSyncExternalStore(subscribe, () => typeof navigator.share === "function", () => false);
  const [attachment, setAttachment] = useState<File | null>(null);
  const [status, setStatus] = useState("");
  const [showLink, setShowLink] = useState(false);
  const origin = useSyncExternalStore(subscribe, () => {
    const { hostname, origin } = window.location;
    const sameSite = getArcadeSource() === "website" || hostname === "127.0.0.1" || hostname === "localhost";
    return sameSite ? origin : LIVE_ORIGIN;
  }, () => LIVE_ORIGIN);
  const postImage = arcadeImagePath(target, "post", score);
  const storyImage = arcadeImagePath(target, "story", score);

  useEffect(() => {
    if (!canShare || !navigator.canShare?.({ files: [new File([], "hail-score.png", { type: "image/png" })] })) return;
    const controller = new AbortController();
    void fetch(postImage, { signal: controller.signal })
      .then(async (response) => {
        if (response.ok) setAttachment(new File([await response.blob()], `hail-${game}.png`, { type: "image/png" }));
      }).catch(() => {});
    return () => controller.abort();
  }, [canShare, game, postImage]);

  const url = new URL(arcadeSharePath(view), origin).href;
  const x = new URL("https://x.com/intent/tweet");
  x.searchParams.set("url", url);
  x.searchParams.set("text", text);

  function record() {
    void fetch(ARCADE_TELEMETRY, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "share", game, ...getArcadeContext() }), keepalive: true,
    }).catch(() => {});
  }

  async function copyLink() {
    try {
      await navigator.clipboard.writeText(url);
      setStatus("Link copied.");
      record();
    } catch {
      setShowLink(true);
      setStatus("Copy the link below.");
    }
  }

  async function share() {
    let payload: ShareData = { title: "Hail footer games", text, url };
    if (attachment) {
      const files = [attachment];
      if (navigator.canShare?.({ ...payload, files })) payload = { ...payload, files };
      else {
        const textWithLink = { files, text: `${text}\n${url}` };
        if (navigator.canShare?.(textWithLink)) payload = textWithLink;
        else if (navigator.canShare?.({ files })) payload = { files };
      }
    }
    try {
      await navigator.share(payload);
      record();
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      setStatus("Share on X, or save the image and post it from your device.");
    }
  }

  return (
    <>
      <div className={styles.share}>
        {canShare && <button type="button" className={styles.primary} onClick={share}>Share {view.kind === "score" ? "score" : "leaderboard"}</button>}
        <a className={styles.secondary} href={x.href} target="_blank" rel="noopener noreferrer" onClick={record}>Share on X</a>
        <button type="button" className={styles.secondary} onClick={copyLink}>Copy link</button>
        <a className={styles.secondary} href={`${postImage}&download=1`} download onClick={record}>Save post image</a>
        <a className={styles.secondary} href={`${storyImage}&download=1`} download onClick={record}>Save Story image</a>
      </div>
      {showLink && <label className={styles.shareLink}>Share link <input value={url} readOnly onFocus={(e) => e.currentTarget.select()} /></label>}
      {status && <p className={styles.note} role="status">{status}</p>}
    </>
  );
}
