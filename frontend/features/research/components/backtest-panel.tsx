"use client"

import { useEffect, useMemo, useState } from "react"
import { CartesianGrid, Line, LineChart, ReferenceLine, XAxis, YAxis, Tooltip } from "recharts"
import { API_BASE } from "@/lib/api"
import { cn } from "@/lib/utils"
import { ChartContainer } from "@/components/ui/chart"
import { PageHeader } from "@/components/dashboard/dashboard-shell"

type Metrics = {
  total_return: number
  cagr: number
  volatility: number
  sharpe: number | null
  max_drawdown: number
  turnover: number | null
  months_beating_index: number | null
}
type Strategy = { id: string; label: string; metrics: Metrics; curve: Array<{ date: string; value: number }> }
type Source = { source: string; n: number; ic: number | null; se: number | null; t: number | null; used_ic: number }
type Backtest = {
  start: string
  end: string
  rebalances: number
  stocks: number
  strategies: Strategy[]
  assumptions: { cap: number; cost_per_side: number; lookback_days: number; horizon_days: number; risk_free: number; tau: number; shrinkage: number }
  calibration: {
    as_of: string
    horizon_days: number
    summary: { events: number; with_outcome: number; documents: number; first: string | null; last: string | null }
    sources: Source[]
    history: Array<{ date: string; views_used: number; ic: Record<string, number> }>
  }
}

const COLORS: Record<string, string> = {
  nifty: "#EEF2EC",
  equal: "#7DB4FF",
  minvar: "#B59CFF",
  market: "#8E9C93",
  fixed: "#F5C451",
  calibrated: "#C5FF4A",
}

const pct = (v: number | null | undefined, digits = 1) => (v == null ? "—" : `${(v * 100).toFixed(digits)}%`)
const signed = (v: number | null | undefined, digits = 1) => (v == null ? "—" : `${v > 0 ? "+" : ""}${(v * 100).toFixed(digits)}%`)
const fmtDate = (iso: string) => new Date(iso).toLocaleDateString("en-IN", { month: "short", year: "numeric" })

function isBacktest(d: unknown): d is Backtest {
  const b = d as Backtest | null
  return !!b && Array.isArray(b.strategies) && b.strategies.length > 0 && !!b.calibration
}

export function BacktestPanel() {
  const [data, setData] = useState<Backtest | null>(null)
  const [state, setState] = useState<"loading" | "ready" | "error">("loading")
  const [hidden, setHidden] = useState<Set<string>>(new Set())

  useEffect(() => {
    let active = true
    fetch(`${API_BASE}/research/backtest`, { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (!active) return
        if (isBacktest(d)) { setData(d); setState("ready") } else setState("error")
      })
      .catch(() => active && setState("error"))
    return () => { active = false }
  }, [])

  const chart = useMemo(() => {
    if (!data) return []
    const byDate = new Map<string, Record<string, number | string>>()
    for (const s of data.strategies) {
      for (const p of s.curve) {
        const row = byDate.get(p.date) ?? { date: p.date }
        row[s.id] = Number(((p.value - 1) * 100).toFixed(2))
        byDate.set(p.date, row)
      }
    }
    return [...byDate.values()].sort((a, b) => String(a.date).localeCompare(String(b.date)))
  }, [data])

  const history = useMemo(() => {
    if (!data) return { rows: [], keys: [] as string[] }
    const keys = data.calibration.sources.map((s) => s.source).filter((k) => data.calibration.history.some((h) => h.ic[k]))
    return { rows: data.calibration.history.map((h) => ({ date: h.date, ...Object.fromEntries(keys.map((k) => [k, h.ic[k] ?? 0])) })), keys }
  }, [data])

  if (state !== "ready" || !data) {
    return (
      <>
        <PageHeader title="Backtest" description="Do Sparkle's readings of earnings calls and annual reports predict returns, and does using them help a portfolio?" />
        <div className="panel p-6 text-sm text-muted-foreground">
          {state === "loading"
            ? "Running two years of monthly rebalancing over the Nifty 50. The first run after a deploy takes about half a minute."
            : "The backtest couldn't run right now: market history is unavailable. Try again in a few minutes."}
        </div>
      </>
    )
  }

  const get = (id: string) => data.strategies.find((s) => s.id === id)!
  const nifty = get("nifty")
  const calibrated = get("calibrated")
  const fixed = get("fixed")
  const strongest = [...data.calibration.sources].filter((s) => s.t != null).sort((a, b) => Math.abs(b.t!) - Math.abs(a.t!))[0]
  const usedCount = data.calibration.sources.filter((s) => s.used_ic !== 0).length
  const maxIc = Math.max(0.05, ...data.calibration.sources.map((s) => Math.abs(s.ic ?? 0)))

  return (
    <div className="min-w-0 space-y-6">
      <PageHeader
        title="Backtest"
        description={
          <>
            Do Sparkle&apos;s readings of earnings calls and annual reports predict returns, and does using them help a portfolio? Monthly rebalancing over the Nifty 50 from {fmtDate(data.start)} to {fmtDate(data.end)}, net of trading costs, using only what was known on each date.
          </>
        }
      />

      <section className="grid gap-px overflow-hidden rounded-[var(--radius)] border border-line bg-line sm:grid-cols-2 xl:grid-cols-4">
        <Stat label="Calibrated views, a year" value={pct(calibrated.metrics.cagr)} caption={`${signed(calibrated.metrics.cagr - nifty.metrics.cagr)} against the index's ${pct(nifty.metrics.cagr)}`} />
        <Stat label="Fixed views, a year" value={pct(fixed.metrics.cagr)} caption={`${signed(fixed.metrics.cagr - nifty.metrics.cagr)} against the index`} />
        <Stat label="Documents tested" value={data.calibration.summary.documents.toLocaleString("en-IN")} caption={`${data.calibration.summary.events.toLocaleString("en-IN")} scores, each checked against the next ${data.calibration.horizon_days} trading days`} />
        <Stat
          label="Strongest signal"
          value={strongest?.ic != null ? strongest.ic.toFixed(2) : "—"}
          caption={strongest ? `${strongest.source}, t = ${strongest.t?.toFixed(1)}. ${usedCount} of ${data.calibration.sources.length} score types clear the evidence bar.` : ""}
        />
      </section>

      <section className="panel min-w-0 p-4 sm:p-5">
        <div className="mb-4 flex flex-col gap-3 lg:flex-row lg:items-end lg:justify-between">
          <div>
            <h2 className="font-display text-xl font-semibold tracking-tight text-foreground">Growth of ₹100</h2>
            <p className="mt-1 text-sm text-muted-foreground">Cumulative return, after costs. Click a strategy to hide or show it.</p>
          </div>
          <div className="flex flex-wrap gap-1.5">
            {data.strategies.map((s) => (
              <button
                key={s.id}
                type="button"
                aria-pressed={!hidden.has(s.id)}
                onClick={() => setHidden((h) => { const n = new Set(h); if (n.has(s.id)) n.delete(s.id); else n.add(s.id); return n })}
                className={cn("flex h-8 items-center gap-2 rounded-md border px-2.5 text-xs transition-colors",
                  hidden.has(s.id) ? "border-line text-faint-foreground" : "border-line-strong text-foreground")}
              >
                <span className="h-2 w-2 rounded-full" style={{ background: hidden.has(s.id) ? "transparent" : COLORS[s.id], boxShadow: `inset 0 0 0 1px ${COLORS[s.id]}` }} />
                {s.label}
              </button>
            ))}
          </div>
        </div>
        <ChartContainer config={{}} className="h-[360px] w-full">
          <LineChart data={chart} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
            <CartesianGrid strokeDasharray="3 3" />
            <XAxis dataKey="date" tickFormatter={fmtDate} minTickGap={48} />
            <YAxis tickFormatter={(v) => `${v}%`} width={48} />
            <ReferenceLine y={0} stroke="#34403A" />
            <Tooltip
              content={({ payload, label }) => {
                if (!payload?.length) return null
                return (
                  <div className="rounded-md border border-line-strong bg-obsidian/95 px-3 py-2 text-xs">
                    <p className="mb-1 text-muted-foreground">{new Date(String(label)).toLocaleDateString("en-IN", { day: "numeric", month: "short", year: "numeric" })}</p>
                    {[...payload].sort((a, b) => Number(b.value) - Number(a.value)).map((p) => (
                      <p key={String(p.dataKey)} className="flex justify-between gap-4 tabular">
                        <span style={{ color: COLORS[String(p.dataKey)] }}>{data.strategies.find((s) => s.id === p.dataKey)?.label}</span>
                        <span className="text-foreground">{Number(p.value) > 0 ? "+" : ""}{Number(p.value).toFixed(1)}%</span>
                      </p>
                    ))}
                  </div>
                )
              }}
            />
            {data.strategies.filter((s) => !hidden.has(s.id)).map((s) => (
              <Line key={s.id} dataKey={s.id} stroke={COLORS[s.id]} strokeWidth={s.id === "calibrated" ? 2.5 : 1.5} dot={false} isAnimationActive={false} />
            ))}
          </LineChart>
        </ChartContainer>

        <div className="mt-5 overflow-x-auto rounded-md border border-line">
          <table className="w-full min-w-[720px] text-sm">
            <thead className="bg-surface-2 text-[11px] text-muted-foreground">
              <tr>
                <th className="px-3 py-2 text-left font-normal">Strategy</th>
                <th className="px-3 py-2 text-right font-normal">A year</th>
                <th className="px-3 py-2 text-right font-normal">Volatility</th>
                <th className="px-3 py-2 text-right font-normal" title={`Return above a ${pct(data.assumptions.risk_free)} risk-free rate, per unit of volatility`}>Sharpe</th>
                <th className="px-3 py-2 text-right font-normal">Worst fall</th>
                <th className="px-3 py-2 text-right font-normal" title="Share of the portfolio traded in a year">Turnover</th>
                <th className="px-3 py-2 text-right font-normal">Months ahead of index</th>
              </tr>
            </thead>
            <tbody>
              {data.strategies.map((s) => (
                <tr key={s.id} className={cn("border-t border-line", s.id === "calibrated" && "bg-forest/40")}>
                  <td className="px-3 py-2.5 text-foreground">
                    <span className="mr-2 inline-block h-2 w-2 rounded-full" style={{ background: COLORS[s.id] }} />
                    {s.label}
                  </td>
                  <td className={cn("px-3 py-2.5 text-right tabular", s.metrics.cagr >= nifty.metrics.cagr ? "text-up" : "text-down")}>{pct(s.metrics.cagr)}</td>
                  <td className="px-3 py-2.5 text-right tabular text-muted-foreground">{pct(s.metrics.volatility)}</td>
                  <td className="px-3 py-2.5 text-right tabular text-foreground">{s.metrics.sharpe?.toFixed(2) ?? "—"}</td>
                  <td className="px-3 py-2.5 text-right tabular text-down">{pct(s.metrics.max_drawdown)}</td>
                  <td className="px-3 py-2.5 text-right tabular text-muted-foreground">{s.metrics.turnover == null ? "—" : `${(s.metrics.turnover * 100).toFixed(0)}%`}</td>
                  <td className="px-3 py-2.5 text-right tabular text-muted-foreground">{pct(s.metrics.months_beating_index, 0)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="grid min-w-0 gap-6 xl:grid-cols-[minmax(0,1.1fr)_minmax(0,0.9fr)]">
        <div className="panel min-w-0 p-4 sm:p-5">
          <h2 className="font-display text-xl font-semibold tracking-tight text-foreground">Which scores predict returns</h2>
          <p className="mt-1 text-sm text-muted-foreground">
            Rank correlation between each score and the stock&apos;s return over the next {data.calibration.horizon_days} trading days, net of the Nifty 50 (the information coefficient). The weight used is shrunk toward zero by the evidence: anything within one standard error counts for nothing.
          </p>
          <div className="mt-4 overflow-x-auto rounded-md border border-line">
            <table className="w-full min-w-[560px] text-sm">
              <thead className="bg-surface-2 text-[11px] text-muted-foreground">
                <tr>
                  <th className="px-3 py-2 text-left font-normal">Score</th>
                  <th className="px-3 py-2 text-right font-normal">Events</th>
                  <th className="px-3 py-2 text-left font-normal">Information coefficient</th>
                  <th className="px-3 py-2 text-right font-normal">t</th>
                  <th className="px-3 py-2 text-right font-normal">Weight used</th>
                </tr>
              </thead>
              <tbody>
                {data.calibration.sources.map((s) => (
                  <tr key={s.source} className="border-t border-line">
                    <td className="px-3 py-2 text-foreground">{s.source}</td>
                    <td className="px-3 py-2 text-right tabular text-muted-foreground">{s.n}</td>
                    <td className="px-3 py-2">
                      <div className="flex items-center gap-2">
                        <span className="relative h-2 w-24 rounded-full bg-line" aria-hidden="true">
                          <span className="absolute inset-y-0 left-1/2 w-px bg-line-strong" />
                          {s.ic != null && (
                            <span
                              className={cn("absolute inset-y-0 rounded-full", s.ic >= 0 ? "bg-up" : "bg-down")}
                              style={s.ic >= 0 ? { left: "50%", width: `${(s.ic / maxIc) * 50}%` } : { right: "50%", width: `${(-s.ic / maxIc) * 50}%` }}
                            />
                          )}
                        </span>
                        <span className="w-12 tabular text-foreground">{s.ic == null ? "—" : s.ic.toFixed(3)}</span>
                      </div>
                    </td>
                    <td className="px-3 py-2 text-right tabular text-muted-foreground">{s.t?.toFixed(2) ?? "—"}</td>
                    <td className={cn("px-3 py-2 text-right tabular", s.used_ic === 0 ? "text-faint-foreground" : "text-primary")}>{s.used_ic === 0 ? "0" : s.used_ic.toFixed(3)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>

        <div className="panel min-w-0 p-4 sm:p-5">
          <h2 className="font-display text-xl font-semibold tracking-tight text-foreground">What the model knew, month by month</h2>
          <p className="mt-1 text-sm text-muted-foreground">
            The weight each score type carried at every rebalance, learnt only from outcomes already known then. Lines start at zero and move as evidence comes in.
          </p>
          {history.keys.length ? (
            <ChartContainer config={{}} className="mt-4 h-[280px] w-full">
              <LineChart data={history.rows} margin={{ top: 8, right: 12, left: 0, bottom: 0 }}>
                <CartesianGrid strokeDasharray="3 3" />
                <XAxis dataKey="date" tickFormatter={fmtDate} minTickGap={40} />
                <YAxis width={44} tickFormatter={(v) => Number(v).toFixed(2)} />
                <ReferenceLine y={0} stroke="#34403A" />
                <Tooltip
                  content={({ payload, label }) => payload?.length ? (
                    <div className="rounded-md border border-line-strong bg-obsidian/95 px-3 py-2 text-xs">
                      <p className="mb-1 text-muted-foreground">{fmtDate(String(label))}</p>
                      {payload.map((p, i) => (
                        <p key={String(p.dataKey)} className="flex justify-between gap-4 tabular">
                          <span style={{ color: HISTORY_COLORS[i % HISTORY_COLORS.length] }}>{String(p.dataKey)}</span>
                          <span className="text-foreground">{Number(p.value).toFixed(3)}</span>
                        </p>
                      ))}
                    </div>
                  ) : null}
                />
                {history.keys.map((k, i) => (
                  <Line key={k} type="stepAfter" dataKey={k} stroke={HISTORY_COLORS[i % HISTORY_COLORS.length]} strokeWidth={1.75} dot={false} isAnimationActive={false} />
                ))}
              </LineChart>
            </ChartContainer>
          ) : (
            <p className="mt-6 text-sm text-muted-foreground">No score type has cleared the evidence bar yet, so the calibrated strategy has held the market-implied portfolio throughout.</p>
          )}
        </div>
      </section>

      <details className="panel px-4 py-3 text-sm text-muted-foreground sm:px-5">
        <summary className="cursor-pointer select-none text-foreground/85 hover:text-foreground">Method and limits</summary>
        <ul className="mt-3 max-w-3xl list-disc space-y-1.5 pl-4 text-[13px] leading-relaxed">
          <li>Each document counts as public at the end of its month (annual reports: the end of August after the financial year). Trades happen at the close on the first trading day of each month.</li>
          <li>Calibration is walk-forward: on each rebalance date only scores whose {data.calibration.horizon_days}-day outcome had already finished are used to measure skill. Views are sized with Grinold&apos;s rule, expected edge = IC × volatility × standardised score, inside Black-Litterman (τ = {data.assumptions.tau}).</li>
          <li>Every optimiser strategy is long only with at most {pct(data.assumptions.cap, 0)} in one stock, uses a year of daily returns with correlations shrunk {pct(data.assumptions.shrinkage, 0)} toward zero, and pays {pct(data.assumptions.cost_per_side, 2)} on every rupee traded.</li>
          <li>The fixed strategy is the earlier rule: average score, standardised, worth 10% of volatility per standard deviation, whether or not it has predicted anything.</li>
          <li>Limits: the universe is today&apos;s Nifty 50, so stocks that dropped out are missing (survivorship bias). Past market caps are today&apos;s scaled by price. Scores from the same month overlap in time, so the t-statistics overstate certainty. Two years is a short sample; treat these as evidence, not proof.</li>
        </ul>
      </details>
    </div>
  )
}

const HISTORY_COLORS = ["#C5FF4A", "#7DB4FF", "#F5C451", "#B59CFF", "#3DDC97", "#FF5F57"]

function Stat({ label, value, caption }: { label: string; value: string; caption: string }) {
  return (
    <div className="bg-surface p-5">
      <p className="text-xs text-muted-foreground">{label}</p>
      <p className="figure mt-3 text-[40px] leading-none text-foreground">{value}</p>
      <p className="mt-3 text-xs leading-relaxed text-faint-foreground">{caption}</p>
    </div>
  )
}
