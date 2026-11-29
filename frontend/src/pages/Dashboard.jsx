import { Link } from "react-router-dom";
import { AlertTriangle, ArrowRight, Blocks, Building2, Clock3, Headset, MessageCircle, Plus, Zap } from "lucide-react";
import { useAuth } from "@/context/AuthContext";
import { useSupportNotifications } from "@/context/SupportNotifications";
import { MODULE_INFO, OverviewNav, OverviewState, Panel, useOverview } from "@/components/OverviewShared";
import { activityTime } from "@/lib/overview";

const statusText = { available: "Disponível", in_development: "Em desenvolvimento", planned: "Planejado" };

export default function Dashboard() {
  const { data, error, retry } = useOverview();
  const { user } = useAuth();
  const { count } = useSupportNotifications();
  const canSupport = ["admin", "super_admin"].includes(user?.role);
  const actions = [
    ...(canSupport ? [{ to: "/clientes/novo", label: "Cadastrar restaurante", icon: Plus }] : []),
    { to: "/modulos", label: "Gerenciar módulos", icon: Blocks },
    ...(canSupport ? [{ to: "/suporte", label: "Central de suporte", icon: Headset, count }] : []),
    ...(user?.role === "super_admin" ? [{ to: "/integracao/whatsapp", label: "WhatsApp operacional", icon: MessageCircle }] : []),
    { to: "/clientes", label: "Ver clientes", icon: Building2 },
  ];
  return <div className="space-y-5" data-testid="dashboard-page">
    <OverviewNav />
    <header className="border-l-4 border-[var(--dh-accent)] pl-4"><h1 className="dh-font-display text-3xl font-bold sm:text-4xl">Visão geral do HUB</h1><p className="mt-1 text-[var(--dh-muted)]">Acompanhe a operação, suporte e oportunidades da DACOT em um só lugar.</p></header>
    <OverviewState data={data} error={error} retry={retry} />
    {data && !error && <>
      <div className="grid gap-4 md:grid-cols-3">
        {[
          { label: "Restaurantes ativos", value: data.active, icon: Building2 },
          { label: "Chamados abertos", value: data.support?.open ?? "Indisponível", icon: Headset, to: canSupport ? "/suporte?status=open" : null },
          { label: "Módulos em operação", value: data.modules.some((item) => item.activations == null) ? "—" : data.modules.reduce((sum, item) => sum + item.activations, 0), icon: Blocks, distribution: true },
        ].map(({ label, value, icon: Icon, to, distribution }) => {
          const content = <><span className="flex h-14 w-14 shrink-0 items-center justify-center rounded-xl bg-[var(--dh-accent-soft)] text-[var(--dh-accent)]"><Icon size={28} aria-hidden /></span><div className="min-w-0"><p className="text-sm font-semibold text-[var(--dh-muted-strong)]">{label}</p><p className="text-4xl font-bold">{value}</p></div>{distribution && <div className="ml-auto min-w-0 space-y-1 border-l border-[var(--dh-border)] pl-3 text-xs text-[var(--dh-muted)]">{data.modules.map((item) => <div className="flex items-center gap-2" key={item.key}><span className="h-1.5 w-1.5 shrink-0 rounded-full bg-[var(--dh-accent)]" /><span>{MODULE_INFO[item.key].name}</span><strong className="ml-auto text-[var(--dh-text)]">{item.activations ?? "—"}</strong></div>)}</div>}</>;
          return to ? <Link key={label} to={to} className="dh-card flex items-center gap-4 rounded-none p-5">{content}</Link> : <div key={label} className="dh-card flex items-center gap-4 rounded-none p-5">{content}</div>;
        })}
      </div>
      <div className="grid gap-4 lg:grid-cols-2">
        <Panel title="Precisa de atenção" subtitle="Itens que requerem sua análise e ação." icon={AlertTriangle}>
          {data.support?.awaiting > 0 && <Link to="/suporte?status=awaiting_support" className="mb-2 flex items-center gap-3 rounded-xl border border-[var(--dh-border)] p-3 hover:bg-[var(--dh-surface-hover)]"><span className="rounded-lg bg-[var(--dh-accent-soft)] p-2 text-[var(--dh-accent)]"><Headset size={20}/></span><span className="min-w-0 flex-1"><strong><span className="text-[var(--dh-accent)]">{data.support.awaiting}</span> {data.support.awaiting === 1 ? "chamado aguardando" : "chamados aguardando"} resposta da DACOT</strong><span className="block text-sm text-[var(--dh-muted)]">{data.support.preview.join(", ")}</span></span><ArrowRight size={18} /></Link>}
          {data.no_modules > 0 && <Link to="/clientes?oportunidade=no_modules" className="flex items-center gap-3 rounded-xl border border-[var(--dh-border)] p-3 hover:bg-[var(--dh-surface-hover)]"><span className="rounded-lg bg-[var(--dh-accent-soft)] p-2 text-[var(--dh-accent)]"><Building2 size={20}/></span><span className="min-w-0 flex-1"><strong><span className="text-[var(--dh-accent)]">{data.no_modules}</span> {data.no_modules === 1 ? "restaurante ativo" : "restaurantes ativos"} sem módulo</strong><span className="block text-sm text-[var(--dh-muted)]">{data.no_modules_preview.join(", ")}</span></span><ArrowRight size={18} /></Link>}
          {!data.no_modules && !data.support?.awaiting && <p className="text-sm text-[var(--dh-muted)]">{data.support ? "Nenhuma pendência identificada." : "Nenhum restaurante ativo sem módulo. Chamados indisponíveis para seu perfil."}</p>}
        </Panel>
        <Panel title="Ações rápidas" subtitle="Acesse as principais funções." icon={Zap}><div className="grid grid-cols-2 gap-2 sm:grid-cols-6">{actions.map(({ to, label, icon: Icon, count: unread }, index) => <Link to={to} key={to} className={`flex min-h-20 flex-col items-center justify-center gap-1 rounded-xl border border-[var(--dh-border)] p-3 text-center text-sm hover:bg-[var(--dh-surface-hover)] ${actions.length === 5 && index >= 3 ? "sm:col-span-3" : "sm:col-span-2"}`}><Icon size={25} className="text-[var(--dh-accent)]" />{label}{unread > 0 && <span className="text-xs text-[var(--dh-accent)]" aria-label={`${unread} chamados com novidades`}>{unread} {unread === 1 ? "novidade" : "novidades"}</span>}</Link>)}</div></Panel>
      </div>
      <div className="grid gap-4 lg:grid-cols-2">
        <Panel title="Módulos da DACOT" subtitle="Ativações em restaurantes ativos." icon={Blocks}><div className="grid gap-2 sm:grid-cols-3">{data.modules.map((item) => { const { name, icon: Icon } = MODULE_INFO[item.key]; const status = item.status === "available" && item.activations > 0 ? "Em operação" : statusText[item.status] || "Indisponível"; return <div className="rounded-xl border border-[var(--dh-border)] p-4" key={item.key}><Icon className="text-[var(--dh-accent)]" size={26}/><p className="mt-2 font-semibold">{name}</p><p className="text-sm text-[var(--dh-muted)]">{item.activations == null ? "Dados indisponíveis" : `${item.activations} ${item.activations === 1 ? "restaurante" : "restaurantes"}`}</p><span className="mt-2 inline-block rounded-full bg-[var(--dh-accent-soft)] px-2 py-1 text-xs text-[var(--dh-muted-strong)]">{status}</span>{item.status === "available" && <Link to={item.key === "orders" ? "/modulos/orders" : "/modulos"} className="mt-2 block text-sm text-[var(--dh-accent)]">Ver módulo</Link>}</div>; })}</div></Panel>
        <Panel title="Atividade recente" subtitle="Últimas movimentações no HUB." icon={Clock3}>{data.activity.length ? data.activity.map((event, index) => { const Icon = event.label.startsWith("Chamado") ? Headset : event.label.startsWith("Módulo") ? Blocks : Building2; return <div key={index} className="flex items-center gap-3 border-b border-[var(--dh-border-soft)] py-2 text-sm"><span className="rounded-lg bg-[var(--dh-accent-soft)] p-2 text-[var(--dh-accent)]"><Icon size={18} aria-hidden /></span><span className="min-w-0 flex-1">{event.label}{event.restaurant_name ? ` · ${event.restaurant_name}` : ""}</span><time dateTime={event.created_at} className="text-[var(--dh-muted)]">{activityTime(event.created_at)}</time></div>; }) : <p className="text-sm text-[var(--dh-muted)]">Nenhuma atividade disponível.</p>}</Panel>
      </div>
    </>}
  </div>;
}
