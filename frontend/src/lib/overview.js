export function activityTime(value, now = Date.now()) {
  const date = new Date(value);
  if (!value || Number.isNaN(date.valueOf())) return "Data indisponível";
  const elapsed = Math.floor((now - date.valueOf()) / 60000);
  if (elapsed >= 0 && elapsed < 60) return elapsed < 1 ? "Agora" : `Há ${elapsed} ${elapsed === 1 ? "minuto" : "minutos"}`;
  const yesterday = new Date(now);
  yesterday.setDate(yesterday.getDate() - 1);
  if (date.toDateString() === yesterday.toDateString()) return `Ontem às ${date.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" })}`;
  if (elapsed >= 60 && elapsed < 1440) { const hours = Math.floor(elapsed / 60); return `Há ${hours} ${hours === 1 ? "hora" : "horas"}`; }
  return date.toLocaleDateString("pt-BR");
}
