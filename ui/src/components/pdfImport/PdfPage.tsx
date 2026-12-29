import { useEffect, useRef, useState } from "react";
import type { PDFDocumentProxy } from "pdfjs-dist";

// iOS draws nothing on a bigger canvas.
const MAX_PIXELS = 16_000_000;

/** One page of a PDF, as wide as its place. It is drawn when it comes near the view, and again when its size changes. */
export default function PdfPage({ doc, page, size, alt }: {
  doc: PDFDocumentProxy; page: number; size: { width: number; height: number }; alt: string;
}) {
  const host = useRef<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(0);
  const [near, setNear] = useState(false);

  useEffect(() => {
    const el = host.current!;
    const resized = new ResizeObserver(() => setWidth(el.clientWidth));
    const seen = new IntersectionObserver((entries) => setNear(entries[entries.length - 1].isIntersecting), { rootMargin: "600px" });
    resized.observe(el);
    seen.observe(el);
    return () => {
      resized.disconnect();
      seen.disconnect();
    };
  }, []);

  useEffect(() => {
    if (!near || !width) return;
    let cancelled = false;
    let cancel = () => undefined as void;
    void (async () => {
      const sheet = await doc.getPage(page);
      if (cancelled) return;
      const sharp = (width * window.devicePixelRatio) / size.width;
      const scale = Math.min(sharp, Math.sqrt(MAX_PIXELS / (size.width * size.height)));
      const viewport = sheet.getViewport({ scale });
      const canvas = document.createElement("canvas");
      canvas.width = Math.round(viewport.width);
      canvas.height = Math.round(viewport.height);
      const task = sheet.render({ canvas, viewport });
      cancel = () => task.cancel();
      await task.promise;
      // The old drawing stays, stretched, until the new one is ready.
      if (!cancelled) host.current?.replaceChildren(canvas);
    })().catch((error) => {
      if (!cancelled) console.warn("pdf page not drawn", error);
    });
    return () => {
      cancelled = true;
      cancel();
    };
  }, [doc, page, size.width, size.height, width, near]);

  const label = alt ? { role: "img", "aria-label": alt } : { "aria-hidden": true };
  return <div ref={host} className="pdf-paper" style={{ aspectRatio: `${size.width} / ${size.height}` }} {...label} />;
}
