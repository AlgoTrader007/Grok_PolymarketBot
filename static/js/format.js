/** Display helpers. Every clock is America/New_York. */

const ET = "America/New_York";

export function finite(value) {
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}

export function money(value, digits = 2) {
  const number = finite(value);
  if (number == null) return "—";
  const abs = Math.abs(number).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  if (number < 0) return `−$${abs}`;
  if (number > 0) return `+$${abs}`;
  return `$${abs}`;
}

export function plainMoney(value, digits = 2) {
  const number = finite(value);
  if (number == null) return "—";
  const abs = Math.abs(number).toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  return number < 0 ? `−$${abs}` : `$${abs}`;
}

export function pct(value, digits = 1) {
  const number = finite(value);
  if (number == null) return "—";
  const shown = (number * 100).toFixed(digits);
  return `${shown}%`;
}

export function signedPct(value, digits = 1) {
  const number = finite(value);
  if (number == null) return "—";
  const shown = (Math.abs(number) * 100).toFixed(digits);
  if (number > 0) return `+${shown} pp`;
  if (number < 0) return `−${shown} pp`;
  return `${shown} pp`;
}

export function num(value, digits = 2) {
  const number = finite(value);
  if (number == null) return "—";
  return number.toLocaleString("en-US", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function tone(value) {
  const number = finite(value);
  if (number == null || number === 0) return "";
  return number > 0 ? "good" : "bad";
}

export function clock(iso) {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(iso);
  return new Intl.DateTimeFormat("en-US", {
    timeZone: ET,
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
    timeZoneName: "short",
  }).format(date);
}

export function timeLeft(secs) {
  const number = finite(secs);
  if (number == null) return "—";
  const whole = Math.max(0, Math.round(number));
  const minutes = Math.floor(whole / 60);
  const rest = whole % 60;
  return `${minutes}:${String(rest).padStart(2, "0")}`;
}

export function duration(secs) {
  const number = finite(secs);
  if (number == null) return "—";
  const whole = Math.max(0, Math.round(number));
  const hours = Math.floor(whole / 3600);
  const minutes = Math.floor((whole % 3600) / 60);
  if (hours > 0) return `${hours}h ${minutes}m`;
  return `${minutes}m`;
}

export function slugOk(slug) {
  return typeof slug === "string" && /^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(slug);
}

export function eventUrl(slug) {
  return slugOk(slug) ? `https://polymarket.com/event/${slug}` : "";
}
