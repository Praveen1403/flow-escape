'use strict';
// Timestamps as .NET formats them, for the date functions in expressions.js.
// A date is { ms, ticks, utc }: wall-clock ms as if UTC, the last 4 of .NET's 7 fraction digits, and whether to print "Z".

const DAY = 86400000;
const UNITS = { second: 1000, minute: 60000, hour: 3600000, day: DAY, week: 7 * DAY };
// What .NET can do and we cannot. It stops the run, so no error branch of the flow can hide it.
const unsupported = (message) => { throw Object.assign(new Error(message), { kind: 'unsupported' }); };
const pad = (n, width) => String(n).padStart(width, '0');

function fromParts([y, mo, d, h = 0, mi = 0, s = 0], fraction = '', utc = false) {
  const date = new Date(0);
  date.setUTCFullYear(y, mo - 1, d);
  date.setUTCHours(h, mi, s);
  const back = [date.getUTCFullYear(), date.getUTCMonth() + 1, date.getUTCDate(), date.getUTCHours(), date.getUTCMinutes(), date.getUTCSeconds()];
  if (y < 1 || back.some((v, i) => v !== [y, mo, d, h, mi, s][i])) throw new Error('timestamp is out of range');
  const digits = fraction.slice(0, 7).padEnd(7, '0');
  return { ms: date.getTime() + Number(digits.slice(0, 3)), ticks: Number(digits.slice(3)), utc };
}

const ISO = /^(\d{4})-(\d\d)-(\d\d)(?:[T ](\d\d):(\d\d)(?::(\d\d)(?:\.(\d+))?)?\s*(Z|[+-]\d\d:?\d\d)?)?$/i;
const US = /^(\d{1,2})\/(\d{1,2})\/(\d{4})(?:\s+(\d{1,2}):(\d\d)(?::(\d\d))?(?:\s*(AM|PM))?)?$/i;

const to24 = (hour, half) => {
  if (hour < 1 || hour > 12) throw new Error('timestamp is out of range');
  return (hour % 12) + (/^p/i.test(half) ? 12 : 0);
};

// shortcut: reads ISO 8601 and US dates only and rejects the rest, extend when a real flow needs another shape
function parse(text) {
  let m = ISO.exec(text.trim());
  if (m) {
    const [y, mo, d, h, mi, s] = m.slice(1, 7).map((v) => Number(v ?? 0));
    const zone = m[8];
    const date = fromParts([y, mo, d, h, mi, s], m[7], zone !== undefined);
    if (zone && !/z/i.test(zone)) {
      const minutes = Number(zone.slice(1, 3)) * 60 + Number(zone.slice(-2));
      date.ms -= (zone[0] === '-' ? -1 : 1) * minutes * 60000;
    }
    return date;
  }
  m = US.exec(text.trim());
  if (!m) throw new Error(`cannot read timestamp "${text}" (ISO 8601 and M/d/yyyy are supported)`);
  const [mo, d, y, h, mi, s] = m.slice(1, 7).map((v) => Number(v ?? 0));
  return fromParts([y, mo, d, m[7] ? to24(h, m[7]) : h, mi, s]);
}

function shift(date, amount, unit) {
  const name = unit.toLowerCase();
  if (Object.hasOwn(UNITS, name)) return { ...date, ms: date.ms + amount * UNITS[name] };
  if (name !== 'month' && name !== 'year') throw new Error(`"${unit}" is not a unit of time`);
  const d = new Date(date.ms);
  const day = d.getUTCDate();
  d.setUTCDate(1);
  d.setUTCMonth(d.getUTCMonth() + amount * (name === 'year' ? 12 : 1));
  const last = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 0)).getUTCDate();
  return { ...date, ms: d.setUTCDate(Math.min(day, last)) }; // January 31 and a month is the last of February
}

const TOKEN = /\\[\s\S]|'[^']*'|"[^"]*"|%|(d+|M+|y+|H+|h+|m+|s+|f+|F+|t+|z+|g+|K)|[\s\S]/g;

const STANDARD = {
  d: 'M/d/yyyy', D: 'dddd, MMMM d, yyyy', t: 'h:mm tt', T: 'h:mm:ss tt',
  f: 'dddd, MMMM d, yyyy h:mm tt', F: 'dddd, MMMM d, yyyy h:mm:ss tt', U: 'dddd, MMMM d, yyyy h:mm:ss tt',
  g: 'M/d/yyyy h:mm tt', G: 'M/d/yyyy h:mm:ss tt', M: 'MMMM d', m: 'MMMM d', y: 'MMMM yyyy', Y: 'MMMM yyyy',
  o: "yyyy-MM-dd'T'HH:mm:ss.fffffffK", O: "yyyy-MM-dd'T'HH:mm:ss.fffffffK", s: "yyyy-MM-dd'T'HH:mm:ss",
  u: "yyyy-MM-dd HH:mm:ss'Z'", r: "ddd, dd MMM yyyy HH:mm:ss 'GMT'", R: "ddd, dd MMM yyyy HH:mm:ss 'GMT'",
};
const ANY_LOCALE = 'oOsurR';

function checkLocale(locale) {
  let known = false;
  try { known = Intl.DateTimeFormat.supportedLocalesOf(locale).length > 0; } catch { /* malformed tag */ }
  if (!known) throw new Error(`"${locale}" is not a valid locale`);
}

function format(date, pattern = 'o', locale = 'en-us') {
  checkLocale(locale);
  const english = /^en-us$/i.test(locale);
  const standard = pattern.length === 1;
  if (standard) {
    if (!Object.hasOwn(STANDARD, pattern)) throw new Error(`"${pattern}" is not a valid date format`);
    if (!english && !ANY_LOCALE.includes(pattern)) unsupported(`date format "${pattern}" is only supported for en-us`);
    if ('rR'.includes(pattern)) locale = 'en-us';
    pattern = STANDARD[pattern];
  }
  const isEnglish = /^en-us$/i.test(locale);
  if (!isEnglish && !standard && new Intl.DateTimeFormat(locale).resolvedOptions().calendar !== 'gregory') unsupported(`"${locale}" uses another calendar, which is not supported`);
  const d = new Date(date.ms);
  const fraction = pad(d.getUTCMilliseconds(), 3) + pad(date.ticks, 4);
  const name = (field, width) => new Intl.DateTimeFormat(locale, { [field]: width, timeZone: 'UTC' }).format(d);
  // Short names differ between .NET and Node.js outside English
  const long = (n) => (n > 3 ? 'long' : isEnglish ? 'short' : unsupported('short day and month names are only supported for en-us'));
  // Next to a day, some languages write the month in another form
  const monthName = (width) => {
    const alone = name('month', width);
    const beside = new Intl.DateTimeFormat(locale, { day: 'numeric', month: width, timeZone: 'UTC' }).formatToParts(d).find((p) => p.type === 'month').value;
    if (alone !== beside && [...pattern.matchAll(TOKEN)].some(([, t]) => t === 'd' || t === 'dd')) unsupported(`month names next to a day are not supported for "${locale}"`);
    return alone;
  };
  const h12 = d.getUTCHours() % 12 || 12;
  let out = '';
  for (const [text, token] of pattern.matchAll(TOKEN)) {
    const n = text.length;
    const number = (value) => pad(value, Math.min(n, 2));
    if (!token) {
      if (text === '%') continue;
      if (n === 1 && `'"\\`.includes(text)) throw new Error('unfinished quote or escape in date format');
      // .NET replaces these two with the culture's own separators
      if (!isEnglish && !standard && '/:'.includes(text)) unsupported(`"${text}" in a date format is only supported for en-us. To always write it, put it between quotes`);
      out += text[0] === '\\' ? text[1] : `'"`.includes(text[0]) ? text.slice(1, -1) : text;
      continue;
    }
    switch (token[0]) {
      case 'd': out += n > 2 ? name('weekday', long(n)) : number(d.getUTCDate()); break;
      case 'M': out += n > 2 ? monthName(long(n)) : number(d.getUTCMonth() + 1); break;
      case 'y': out += n > 2 ? pad(d.getUTCFullYear(), n) : number(d.getUTCFullYear() % 100); break;
      case 'H': out += number(d.getUTCHours()); break;
      case 'h': out += number(h12); break;
      case 'm': out += number(d.getUTCMinutes()); break;
      case 's': out += number(d.getUTCSeconds()); break;
      case 'f': case 'F': {
        if (n > 7) throw new Error('date format has more than 7 fraction digits');
        const digits = fraction.slice(0, n);
        const shown = token[0] === 'f' ? digits : digits.replace(/0+$/, '');
        out = shown || !out.endsWith('.') ? out + shown : out.slice(0, -1);
        break;
      }
      case 't':
        if (!english) unsupported('AM/PM is only supported for en-us');
        out += (d.getUTCHours() < 12 ? 'AM' : 'PM').slice(0, Math.min(n, 2));
        break;
      case 'K': out += date.utc ? 'Z' : ''; break;
      case 'z':
        // Without a zone, .NET prints the server's own offset, which we can't know.
        if (!date.utc) unsupported('"z" needs a timestamp with a time zone');
        out += ['+0', '+00', '+00:00'][Math.min(n, 3) - 1];
        break;
      case 'g': return unsupported('era ("g") is not supported in date formats');
    }
  }
  return out;
}

const READ = {
  yyyy: ['y', '\\d{4}'], MM: ['M', '\\d\\d'], M: ['M', '\\d\\d?'], dd: ['d', '\\d\\d'], d: ['d', '\\d\\d?'],
  HH: ['H', '\\d\\d'], H: ['H', '\\d\\d?'], hh: ['h', '\\d\\d'], h: ['h', '\\d\\d?'],
  mm: ['m', '\\d\\d'], m: ['m', '\\d\\d?'], ss: ['s', '\\d\\d'], s: ['s', '\\d\\d?'], tt: ['t', 'AM|PM'],
};

// shortcut: numeric fields only, add month and weekday names when a real flow parses them
function parseExact(text, pattern) {
  const fields = [];
  let source = '';
  for (const [part, token] of pattern.matchAll(TOKEN)) {
    if (token) {
      if (!Object.hasOwn(READ, token)) throw new Error(`"${token}" is not supported when reading a timestamp`);
      fields.push(READ[token][0]);
      source += `(${READ[token][1]})`;
    } else if (part !== '%') {
      const literal = part[0] === '\\' ? part.slice(1) : part.length > 1 ? part.slice(1, -1) : part;
      source += literal.replace(/[^\w\s]/g, '\\$&');
    }
  }
  const m = new RegExp(`^${source}$`, 'i').exec(text);
  if (!m) throw new Error(`"${text}" does not match the date format "${pattern}"`);
  const got = {};
  fields.forEach((field, i) => { got[field] = m[i + 1]; });
  if (!got.y || !got.M || !got.d) throw new Error('the date format needs a year, month and day');
  if (got.h && !got.t) throw new Error('"h" needs "tt" in the date format');
  const hour = got.h ? to24(Number(got.h), got.t) : Number(got.H ?? 0);
  return fromParts([Number(got.y), Number(got.M), Number(got.d), hour, Number(got.m ?? 0), Number(got.s ?? 0)]);
}

// Windows names, checked 2026-12-22 against Unicode CLDR 49 (release-49, windowsZones.xml, territory 001).
// W. Central Africa was added later and not re-checked against the CLDR file.
// shortcut: common zones only and others fail loudly, add a line when a flow needs one
const ZONES = {
  'UTC': 'Etc/UTC', 'GMT Standard Time': 'Europe/London', 'Greenwich Standard Time': 'Atlantic/Reykjavik',
  'W. Europe Standard Time': 'Europe/Berlin', 'Romance Standard Time': 'Europe/Paris',
  'Central Europe Standard Time': 'Europe/Budapest', 'Central European Standard Time': 'Europe/Warsaw',
  'FLE Standard Time': 'Europe/Kiev', 'GTB Standard Time': 'Europe/Bucharest', 'Turkey Standard Time': 'Europe/Istanbul',
  'South Africa Standard Time': 'Africa/Johannesburg', 'W. Central Africa Standard Time': 'Africa/Lagos', 'Arabian Standard Time': 'Asia/Dubai', 'Arab Standard Time': 'Asia/Riyadh',
  'India Standard Time': 'Asia/Calcutta', 'SE Asia Standard Time': 'Asia/Bangkok', 'Singapore Standard Time': 'Asia/Singapore',
  'China Standard Time': 'Asia/Shanghai', 'Tokyo Standard Time': 'Asia/Tokyo', 'Korea Standard Time': 'Asia/Seoul',
  'AUS Eastern Standard Time': 'Australia/Sydney', 'E. Australia Standard Time': 'Australia/Brisbane',
  'New Zealand Standard Time': 'Pacific/Auckland', 'E. South America Standard Time': 'America/Sao_Paulo',
  'Atlantic Standard Time': 'America/Halifax', 'Eastern Standard Time': 'America/New_York', 'Central Standard Time': 'America/Chicago',
  'Mountain Standard Time': 'America/Denver', 'US Mountain Standard Time': 'America/Phoenix', 'Pacific Standard Time': 'America/Los_Angeles',
  'Alaskan Standard Time': 'America/Anchorage', 'Hawaiian Standard Time': 'Pacific/Honolulu',
};

function offsetAt(ms, name) {
  if (!Object.hasOwn(ZONES, name)) unsupported(`time zone "${name}" is not supported`);
  const whole = Math.floor(ms / 1000) * 1000;
  const part = {};
  const formatter = new Intl.DateTimeFormat('en-US', {
    timeZone: ZONES[name], hourCycle: 'h23', year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric', second: 'numeric',
  });
  for (const { type, value } of formatter.formatToParts(whole)) part[type] = Number(value);
  return Date.UTC(part.year, part.month - 1, part.day, part.hour, part.minute, part.second) - whole;
}

function convert(date, from, to) {
  offsetAt(date.ms, from);
  if (date.utc && from !== 'UTC') throw new Error(`the timestamp is in UTC but the source time zone is "${from}"`);
  // A clock change can make a local time happen twice (use standard time, as .NET does) or never.
  const instants = [-DAY, DAY].map((shift) => date.ms - offsetAt(date.ms + shift, from)).filter((ms) => ms + offsetAt(ms, from) === date.ms);
  if (!instants.length) throw new Error(`this local time does not exist in "${from}"`);
  const instant = Math.max(...instants);
  return { ...date, ms: instant + offsetAt(instant, to), utc: to === 'UTC' };
}

module.exports = { shift, parse, parseExact, format, convert, checkLocale, ZONES };
