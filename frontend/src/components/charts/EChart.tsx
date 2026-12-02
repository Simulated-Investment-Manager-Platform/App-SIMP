"use client";

/** Apache ECharts wrapper: themed from the design tokens, resizes with its container,
 * re-themes on light/dark switch. Charts never animate numbers people are reading. */
import type { EChartsOption } from "echarts";
import * as echarts from "echarts";
import { createContext, type ReactNode, useCallback, useContext, useEffect, useRef, useState } from "react";

import { currentTheme, INK, type Theme } from "@/lib/colors";
import { cn } from "@/lib/cn";

/** Charts inside get box zoom, as in Plotly: drag over an area to zoom into it (repeatable), double-click or
 * "Reset zoom" to see it all again. Charts elsewhere are unchanged. */
const ChartZoomContext = createContext(false);
export function ZoomableCharts({ children }: { children: ReactNode }) {
  return <ChartZoomContext.Provider value={true}>{children}</ChartZoomContext.Provider>;
}

/** ECharts' own box zoom lives in its toolbox, which must be rendered for it to work: its icons are invisible here
 * and the mode is switched on in code, so a drag zooms without clicking anything first. */
function zoomToolbox(t: Theme) {
  return {
    show: true,
    showTitle: false,
    itemSize: 1,
    itemGap: 0,
    right: 0,
    top: 0,
    iconStyle: { opacity: 0, borderWidth: 0 },
    emphasis: { iconStyle: { opacity: 0, borderWidth: 0 } },
    feature: {
      dataZoom: {
        filterMode: "none" as const, // keep every point: lines run to the edge and are clipped there
        brushStyle: { color: t === "dark" ? "rgba(255,255,255,0.08)" : "rgba(0,0,0,0.06)", borderColor: INK[t].muted, borderWidth: 1 },
      },
    },
  };
}

export function useTheme(): Theme {
  const [t, setT] = useState<Theme>("dark");
  useEffect(() => {
    setT(currentTheme());
    const obs = new MutationObserver(() => setT(currentTheme()));
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => obs.disconnect();
  }, []);
  return t;
}

export function baseOption(t: Theme): EChartsOption {
  const ink = INK[t];
  return {
    animation: false,
    backgroundColor: "transparent",
    textStyle: { color: ink.secondary, fontFamily: "system-ui, -apple-system, Segoe UI, sans-serif", fontSize: 11 },
    grid: { left: 56, right: 16, top: 28, bottom: 32, containLabel: false },
    tooltip: {
      backgroundColor: t === "dark" ? "#222220" : "#ffffff",
      borderColor: ink.grid,
      textStyle: { color: ink.primary, fontSize: 12 },
      extraCssText: "box-shadow: 0 8px 24px -12px rgba(0,0,0,.45); border-radius: 6px;",
    },
    legend: { textStyle: { color: ink.secondary }, icon: "roundRect", itemWidth: 10, itemHeight: 10, top: 0, right: 0 },
  };
}

export function axisStyle(t: Theme) {
  const ink = INK[t];
  return {
    axisLine: { lineStyle: { color: ink.axis } },
    axisTick: { show: false },
    axisLabel: { color: ink.muted, fontSize: 11 },
    splitLine: { lineStyle: { color: ink.grid, width: 1 } },
    nameTextStyle: { color: ink.muted, fontSize: 11 },
  };
}

export function EChart({
  option,
  className,
  height = 280,
  onClick,
  ariaLabel,
  zoom,
}: {
  option: (t: Theme) => EChartsOption;
  className?: string;
  height?: number;
  onClick?: (p: any) => void;
  ariaLabel: string;
  /** Box zoom (drag to zoom, double-click to reset); defaults to on inside ``ZoomableCharts``. */
  zoom?: boolean;
}) {
  const el = useRef<HTMLDivElement>(null);
  const chart = useRef<echarts.ECharts | null>(null);
  const t = useTheme();
  const zoomFromPage = useContext(ChartZoomContext);
  const zoomable = zoom ?? zoomFromPage;
  const [zoomed, setZoomed] = useState(false);
  const resetZoom = useCallback(() => {
    const c = chart.current;
    if (!c) return;
    // no index: every dataZoom, including the toolbox's internal ones (which getOption() leaves out)
    c.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
    setZoomed(false);
  }, []);
  useEffect(() => {
    if (!el.current) return;
    const c = echarts.init(el.current, undefined, { renderer: "canvas" });
    chart.current = c;
    // a box zoom sends value ranges; the reset sends 0–100%
    c.on("datazoom", (p: any) => {
      const zs = (p?.batch ?? [p]) as { start?: number; end?: number; startValue?: unknown; endValue?: unknown }[];
      setZoomed(zs.some((z) => z.startValue != null || z.endValue != null || (z.start ?? 0) > 0 || (z.end ?? 100) < 100));
    });
    c.getZr().on("dblclick", resetZoom);
    const ro = new ResizeObserver(() => chart.current?.resize());
    ro.observe(el.current);
    return () => {
      ro.disconnect();
      chart.current?.dispose();
      chart.current = null;
    };
  }, [resetZoom]);
  useEffect(() => {
    if (!chart.current) return;
    const o = option(t);
    const b = baseOption(t);
    const merge = (k: "tooltip" | "legend" | "grid" | "textStyle"): any =>
      o[k] === undefined ? b[k] : { ...(b[k] as object), ...(o[k] as object) };
    // legends only where a chart asks for one (>= 2 series); a single series is named by its title
    const legend = o.legend === undefined ? { show: false } : { ...(b.legend as object), show: true, ...(o.legend as object) };
    // box zoom only where there are axes to zoom (not pies or other charts without x and y)
    const box = zoomable && o.xAxis !== undefined && o.yAxis !== undefined;
    chart.current.setOption(
      { ...b, ...o, tooltip: merge("tooltip"), legend, grid: merge("grid"), textStyle: merge("textStyle"), ...(box ? { toolbox: zoomToolbox(t) } : {}) },
      true,
    );
    if (box) chart.current.dispatchAction({ type: "takeGlobalCursor", key: "dataZoomSelect", dataZoomSelectActive: true });
    setZoomed(false); // new data or theme: the chart is drawn whole again
  }, [option, t, zoomable]);
  useEffect(() => {
    if (!chart.current || !onClick) return;
    chart.current.on("click", onClick);
    return () => {
      chart.current?.off("click", onClick);
    };
  }, [onClick]);
  const canvas = <div ref={el} role="img" aria-label={ariaLabel} className={cn("w-full", className)} style={{ height }} />;
  if (!zoomable) return canvas;
  return (
    <div className="relative w-full">
      {canvas}
      {zoomed && (
        <button
          type="button"
          onClick={resetZoom}
          className="absolute right-1 top-1 z-10 rounded-md border border-line bg-surface/90 px-2 py-0.5 text-[11px] font-medium text-ink-2 shadow-sm backdrop-blur hover:text-ink"
        >
          Reset zoom
        </button>
      )}
    </div>
  );
}
