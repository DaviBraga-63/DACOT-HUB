import { activityTime } from "./overview";

test("formats recent activity without inventing a timestamp", () => {
  const now = Date.parse("2026-11-27T12:00:00Z");
  expect(activityTime("2026-11-27T11:42:00Z", now)).toBe("Há 18 minutos");
  expect(activityTime("2026-11-27T10:00:00Z", now)).toBe("Há 2 horas");
  expect(activityTime(null, now)).toBe("Data indisponível");
});
