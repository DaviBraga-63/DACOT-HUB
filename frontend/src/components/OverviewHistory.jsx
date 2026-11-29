import { useEffect, useState } from "react";
import { ArrowDown, ArrowUp } from "lucide-react";
import { CartesianGrid, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { api } from "@/lib/api";
import { MODULE_INFO } from "@/components/OverviewShared";

const colors = { orders: "#C37B45", inventory: "#94A184", analytics: "#C8A15C" };
const formatNumber = new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 2 });
const formatSigned = new Intl.NumberFormat("pt-BR", { maximumFractionDigits: 2, signDisplay: "exceptZero" });

export const formatMetric = (value) => formatNumber.format(value);

function shortDate(value) {
  const [, month, day] = value.split("-");
  return `${day}/${month}`;
}

export function useOverviewHistory(period) {
  const [result, setResult] = useState(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    api.get("/hub/overview/history", { params: { period }, signal: controller.signal })
      .then(({ data }) => {
        if (!controller.signal.aborted) setResult({ period, attempt, data });
      })
      .catch(() => {
        if (!controller.signal.aborted) setResult({ period, attempt, error: true });
      });
    return () => controller.abort();
  }, [period, attempt]);
  const current = result?.period === period && result?.attempt === attempt ? result : null;
  return { history: current?.data, error: current?.error, retry: () => setAttempt((value) => value + 1) };
}

export function AdoptionChange({ value }) {
  const Icon = value > 0 ? ArrowUp : value < 0 ? ArrowDown : null;
  const color = value > 0 ? "text-[var(--dh-success-fg)]" : value < 0 ? "text-[var(--dh-error-fg)]" : "text-[var(--dh-muted)]";
  return <div className="shrink-0 text-right text-xs">
    <span className={`inline-flex items-center gap-1 font-semibold ${color}`} title="p.p. significa pontos percentuais">
      {Icon && <Icon size={13} aria-hidden />}
      {value == null ? <span aria-label="Variação indisponível">—</span> : <>
        {formatSigned.format(value)} <abbr title="pontos percentuais">p.p.</abbr>
      </>}
    </span>
    <div className="text-[var(--dh-muted)]">no período</div>
  </div>;
}

function AdoptionTooltip({ active, label, series }) {
  if (!active || !label) return null;
  const point = series.find((entry) => entry.date === label);
  return <div className="rounded-lg border border-[var(--dh-border)] bg-[var(--dh-surface)] p-3 text-xs text-[var(--dh-text)]">
    <strong>{shortDate(label)}</strong>
    {Object.entries(MODULE_INFO).map(([key, { name }]) => <p key={key}>
      {name} · {point?.[key] == null ? "Indisponível" : `${formatMetric(point[key])}%`}
    </p>)}
  </div>;
}

export function AdoptionChart({ history, error, retry }) {
  const series = history?.series || [];
  const hasRates = series.some((point) => Object.keys(colors).some((key) => point[key] != null));
  return <>
    <div className="grid gap-4 sm:grid-cols-[minmax(0,1fr)_auto]">
      <div className="relative min-w-0" aria-label="Série diária de adoção dos módulos">
        {(hasRates || !error) && <ResponsiveContainer width="100%" height={144}>
          <LineChart data={series} margin={{ top: 6, right: 12, bottom: 0, left: 0 }}>
            <CartesianGrid stroke="var(--dh-border)" strokeDasharray="4 4" vertical={false} />
            <XAxis dataKey="date" tickFormatter={shortDate} minTickGap={18} tickLine={false}
              stroke="var(--dh-muted)" tick={{ fontSize: 11 }} />
            <YAxis domain={[0, 100]} ticks={[0, 25, 50, 75, 100]} width={43} tickFormatter={(value) => `${value}%`}
              tickLine={false} stroke="var(--dh-muted)" tick={{ fontSize: 11 }} />
            <Tooltip filterNull={false} content={<AdoptionTooltip series={series} />} />
            {Object.entries(colors).map(([key, color]) => <Line key={key} type="linear" dataKey={key}
              stroke={color} strokeWidth={2} connectNulls={false} isAnimationActive={false}
              dot={({ cx, cy, index }) => {
                if (cx == null || cy == null || series[index]?.[key] == null) return null;
                const isolated = series[index - 1]?.[key] == null && series[index + 1]?.[key] == null;
                return isolated ? <circle key={series[index].date} cx={cx} cy={cy} r={4} fill={color} /> : null;
              }} />)}
          </LineChart>
        </ResponsiveContainer>}
        {!hasRates && !error && <div className="pointer-events-none absolute inset-0 flex items-center justify-center px-12 text-center text-sm text-[var(--dh-muted)]">
          <span className="bg-[var(--dh-surface)] px-2">
            {!history ? "Carregando histórico…" : history.observed_days ? "Adoção indisponível nas coletas deste período." : "Ainda não há coletas neste período."}
          </span>
        </div>}
        {error && <div className="flex min-h-36 flex-wrap items-center justify-center gap-2 text-sm" role="alert">
          Não foi possível carregar o histórico. <button type="button" className="dh-btn dh-btn-outline" onClick={retry}>Tentar novamente</button>
        </div>}
      </div>
      <div className="flex flex-wrap gap-3 sm:flex-col sm:justify-center">
        {Object.entries(colors).map(([key, color]) => <span key={key} className="flex items-center gap-2 text-xs text-[var(--dh-muted)]">
          <span className="h-2 w-2 rounded-full" style={{ backgroundColor: color }} />{MODULE_INFO[key].name}
        </span>)}
      </div>
    </div>
    {history && history.observed_days < history.total_days && <p className="mt-2 text-xs text-[var(--dh-muted)]">
      {history.observed_days} de {history.total_days} dias com coleta entre {shortDate(history.start)} e {shortDate(history.end)}.
    </p>}
  </>;
}
