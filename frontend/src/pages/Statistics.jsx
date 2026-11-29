import { useState } from "react";
import { Link } from "react-router-dom";
import { BarChart3, Lightbulb, Target, TrendingUp, Users } from "lucide-react";
import { MODULE_INFO, OverviewNav, OverviewState, Panel, useOverview } from "@/components/OverviewShared";
import { AdoptionChange, AdoptionChart, formatMetric, useOverviewHistory } from "@/components/OverviewHistory";

const periods = {
  "7d": "Últimos 7 dias", "30d": "Últimos 30 dias", "90d": "Últimos 90 dias",
  "6m": "Últimos 6 meses", "1y": "Último ano",
};
const labels = { active: "Ativos", trial: "Em teste", suspended: "Suspensos", inactive: "Inativos" };

function operationalInsights(modules, history) {
  const insights = [];
  const available = modules.filter((item) => item.status === "available" && item.adoption > 0);
  const largest = Math.max(...available.map((item) => item.adoption));
  const leaders = available.filter((item) => item.adoption === largest);
  if (leaders.length === 1) {
    const leader = leaders[0];
    insights.push(`${MODULE_INFO[leader.key].name} tem a maior adoção entre os módulos disponíveis (${formatMetric(leader.adoption)}% atualmente).`);
  }
  const activeChange = history?.restaurant_growth.active?.absolute;
  if (activeChange) {
    const count = Math.abs(activeChange);
    const direction = activeChange > 0 ? "cresceu" : "diminuiu";
    insights.push(`A base de restaurantes ativos ${direction} em ${count} ${count === 1 ? "estabelecimento" : "estabelecimentos"} no período.`);
  }
  for (const [key, change] of Object.entries(history?.adoption_change || {})) {
    if (!change) continue;
    const direction = change > 0 ? "aumentou" : "diminuiu";
    insights.push(`A adoção de ${MODULE_INFO[key].name} ${direction} ${formatMetric(Math.abs(change))} p.p. no período.`);
  }
  return insights.slice(0, 3);
}

export default function Statistics() {
  const { data, error, retry } = useOverview();
  const [period, setPeriod] = useState("30d");
  const { history, error: historyError, retry: retryHistory } = useOverviewHistory(period);
  const insights = data ? operationalInsights(data.modules, history) : [];
  return <div className="space-y-5" data-testid="statistics-page">
    <OverviewNav />
    <header className="flex flex-wrap items-end justify-between gap-3">
      <div className="flex items-start gap-3"><BarChart3 className="mt-1 shrink-0 text-[var(--dh-accent)]" size={30} aria-hidden /><div><h1 className="dh-font-display text-3xl font-bold sm:text-4xl">Estatísticas</h1><p className="mt-1 text-[var(--dh-muted)]">Acompanhe a adoção dos módulos, a evolução da base de restaurantes e oportunidades de expansão.</p></div></div>
      <label className="text-sm"><span className="sr-only">Período</span><select className="dh-input" value={period} onChange={(event) => setPeriod(event.target.value)}>{Object.entries(periods).map(([value, name]) => <option key={value} value={value}>{name}</option>)}</select></label>
    </header>
    <OverviewState data={data} error={error} retry={retry} />
    {data && !error && <>
      <p className="text-sm text-[var(--dh-muted)]">Adoção atual entre restaurantes ativos</p>
      <div className="grid gap-4 md:grid-cols-3">{data.modules.map((item) => {
        const { name, icon: Icon } = MODULE_INFO[item.key];
        return <div className="dh-card rounded-none p-5" key={item.key}>
          <div className="flex items-center gap-3">
            <span className="rounded-lg bg-[var(--dh-accent-soft)] p-2 text-[var(--dh-accent)]"><Icon size={25} aria-hidden /></span>
            <h2 className="font-bold">{name}</h2>
          </div>
          <div className="mt-4 flex flex-wrap items-end justify-between gap-2">
            <p><strong className="text-4xl">{item.adoption == null ? "—" : `${formatMetric(item.adoption)}%`}</strong>{" "}
              <span className="text-sm text-[var(--dh-muted)]">{item.activations == null ? "Dados indisponíveis" : `${item.activations} de ${data.active} restaurantes`}</span>
            </p>
            <AdoptionChange value={history?.adoption_change[item.key]} />
          </div>
          <div className="mt-3 h-2 overflow-hidden rounded-full bg-[var(--dh-border)]">
            {item.adoption != null && <div className="h-full bg-[var(--dh-accent)]" style={{ width: `${item.adoption}%` }} />}
          </div>
          <p className="mt-2 text-xs text-[var(--dh-muted)]">{item.status === "available" ? "Disponível" : item.status === "in_development" ? "Em desenvolvimento" : "Indisponível"}</p>
        </div>;
      })}</div>
      <div className="grid gap-4 lg:grid-cols-[3fr_2fr]">
        <Panel title="Comparativo de adoção por módulo" subtitle={periods[period]} icon={TrendingUp}>
          <AdoptionChart history={history} error={historyError} retry={retryHistory} />
        </Panel>
        <Panel title="Distribuição dos restaurantes" subtitle="Situação atual da base cadastrada." icon={Users}><div className="space-y-3">{Object.entries(labels).map(([key, label]) => { const total = Object.values(data.status_counts).reduce((sum, value) => sum + value, 0); const count = data.status_counts[key] || 0; const pct = total ? Math.round(count * 100 / total) : 0; return <div key={key}><div className="mb-1 flex justify-between text-sm"><span>{label}</span><span><strong>{count}</strong> <span className="text-[var(--dh-muted)]">· {pct}%</span></span></div><div className="h-2 overflow-hidden rounded-full bg-[var(--dh-border)]"><div className="h-full rounded-full bg-[var(--dh-accent)]" style={{width:`${pct}%`}} /></div></div>; })}<p className="text-sm text-[var(--dh-muted)]">Total: {Object.values(data.status_counts).reduce((sum, value) => sum + value, 0)} restaurantes</p></div></Panel>
      </div>
      <div className="grid gap-4 lg:grid-cols-2">
        <Panel title="Oportunidades de expansão" subtitle="Possibilidades na base de restaurantes ativos." icon={Target}>
          {data.opportunities.inventory == null ? <p className="rounded-xl border border-[var(--dh-border)] p-3 text-sm text-[var(--dh-muted)]">Estoque & Compras não está disponível no catálogo.</p> : <div className="flex flex-wrap items-center gap-3 rounded-xl border border-[var(--dh-border)] p-3 text-sm"><span className="rounded-lg bg-[var(--dh-accent-soft)] p-2 text-[var(--dh-accent)]"><MODULE_INFO.inventory.icon size={20} aria-hidden /></span><span className="text-2xl font-bold text-[var(--dh-accent)]">{data.opportunities.inventory}</span><span className="min-w-0 flex-1">{data.opportunities.inventory === 1 ? "restaurante usa" : "restaurantes usam"} Pedidos e não {data.opportunities.inventory === 1 ? "possui" : "possuem"} Estoque & Compras. <span className="block text-[var(--dh-muted)]">{data.modules.find((item) => item.key === "inventory")?.status === "available" ? "Disponível" : "Módulo indisponível no momento"}</span></span><Link className="text-[var(--dh-accent)]" to="/clientes?oportunidade=inventory">Ver lista →</Link></div>}
          {data.opportunities.analytics == null ? <p className="mt-2 rounded-xl border border-[var(--dh-border)] p-3 text-sm text-[var(--dh-muted)]">Análise & Decisão ainda não está disponível no catálogo.</p> : <div className="mt-2 flex items-center gap-3 rounded-xl border border-[var(--dh-border)] p-3 text-sm"><strong className="text-2xl text-[var(--dh-accent)]">{data.opportunities.analytics}</strong><span className="flex-1">{data.opportunities.analytics === 1 ? "restaurante não possui" : "restaurantes não possuem"} Análise & Decisão.</span><Link className="text-[var(--dh-accent)]" to="/clientes?oportunidade=analytics">Ver lista →</Link></div>}
        </Panel>
        <Panel title="Insights operacionais" subtitle="Conclusões sobre a base atual e o período selecionado." icon={Lightbulb}>
          {insights.length ? <ul className="space-y-2">{insights.map((insight) => <li key={insight} className="rounded-xl border border-[var(--dh-border)] p-3 text-sm">{insight}</li>)}</ul>
            : <p className="rounded-xl border border-dashed border-[var(--dh-border)] p-4 text-sm text-[var(--dh-muted)]">Dados insuficientes para apresentar insights.</p>}
        </Panel>
      </div>
    </>}
  </div>;
}
