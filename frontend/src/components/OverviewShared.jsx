import { useEffect, useState } from "react";
import { NavLink } from "react-router-dom";
import { api } from "@/lib/api";
import { BarChart3, Boxes, BriefcaseBusiness, LayoutDashboard, ShoppingCart } from "lucide-react";

export const MODULE_INFO = {
  orders: { name: "Pedidos", icon: ShoppingCart },
  inventory: { name: "Estoque & Compras", icon: Boxes },
  analytics: { name: "Análise & Decisão", icon: BarChart3 },
};

export function OverviewNav() {
  return <nav aria-label="Navegação de gestão" className="flex flex-wrap gap-2 border-b border-[var(--dh-border)] pb-3">
    {[["/painel", "Dashboard", LayoutDashboard], ["/estatisticas", "Estatísticas", BarChart3]].map(([to, label, Icon]) =>
      <NavLink key={to} to={to} className={({ isActive }) => `flex items-center gap-2 rounded-lg px-4 py-2 text-sm font-medium ${isActive ? "bg-[var(--dh-accent-soft)] text-[var(--dh-accent)]" : "text-[var(--dh-muted-strong)] hover:bg-[var(--dh-surface-hover)]"}`}><Icon size={18} aria-hidden />{label}</NavLink>)}
    <span className="flex items-center gap-2 px-4 py-2 text-sm text-[var(--dh-muted)] opacity-70" aria-disabled="true"><BriefcaseBusiness size={18} aria-hidden />Comercial (em breve)</span>
  </nav>;
}

export function useOverview() {
  const [data, setData] = useState(null);
  const [error, setError] = useState(false);
  const [version, setVersion] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    setError(false);
    api.get("/hub/overview", { signal: controller.signal })
      .then(({ data: response }) => setData(response))
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [version]);
  return { data, error, retry: () => setVersion((value) => value + 1) };
}

export function OverviewState({ data, error, retry }) {
  if (error) return <div role="alert" className="dh-card p-5">Não foi possível carregar os indicadores. <button className="dh-btn dh-btn-outline" onClick={retry}>Tentar novamente</button></div>;
  if (!data) return <div role="status" className="dh-card p-5">Carregando indicadores…</div>;
  return null;
}

export function Panel({ title, subtitle, icon: Icon, children }) {
  return <section className="dh-card min-w-0 rounded-none p-5">
    <div className="mb-4 flex items-start gap-3">
      {Icon && <Icon className="shrink-0 text-[var(--dh-accent)]" size={26} aria-hidden />}
      <div><h2 className="dh-font-display text-lg font-bold">{title}</h2>{subtitle && <p className="text-sm text-[var(--dh-muted)]">{subtitle}</p>}</div>
    </div>{children}
  </section>;
}
