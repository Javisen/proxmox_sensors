/** Generated dashboard only: selection and resource identities belong to Python. */
const TYPE = "proxmox-sensors";
const FAMILIES = ["pdm", "pve", "pbs", "cluster"];
const TITLES = {pdm: "PDM", pve: "PVE", pbs: "PBS", cluster: "Cluster"};
const ICONS = {pdm: "mdi:view-dashboard", pve: "mdi:server", pbs: "mdi:backup-restore", cluster: "mdi:server-network"};
const HEALTH_TILES = new Set(["cpu", "memory", "swap", "rootfs", "load", "iowait", "ksm", "score",
  "cpu_usage", "ram_usage", "ram_total", "ram_used", "ram_free", "temperature"]);
// `background` is a native Lovelace view property. HA's hui-root applies it to
// hui-view-background for the active view, so it cannot leak to app chrome or
// unrelated dashboards. Card Mod remains responsible for card-level styling.
const DASHBOARD_BACKGROUND = "#0b1216";
const LIGHT_COLORS = {
  "#fff": "#202020", "#10191e": "#ffffff", "#303b42": "#d9dde0",
  "#b7c2cc": "#555555", "#cbd5df": "#454545", "#151f25": "#f5f5f5",
  "#dbe3eb": "#202020", "#101a20": "#fafafa", "#1b2931": "#f0f0f0",
  "#697b88": "#e57000", "#243037": "#e5e5e5", "#253038": "#f3f3f3",
  "#132d23": "#e8f5eb", "#29513a": "#77bc83", "#351b20": "#fff0ef",
  "#66333b": "#dfaaa6", "#28343b": "#d9dde0", "#2c373e": "#d9dde0",
  "#334149": "#d9dde0", "#a6b0b9": "#666666", "#333333": "#d9dde0",
  "#0000": "#ffffff", "#ef7d00": "#e57000",
};
const LIGHT_STYLE = {
  "--pes-view-bg": "#f5f5f5", "--pes-card-bg": "#ffffff",
  "--pes-card-fg": "#202020", "--pes-card-border": "2px solid #e57000",
  "--pes-card-top": "4px solid #e57000", "--pes-card-radius": "13px",
  "--pes-card-shadow": "0 4px 12px rgba(0,0,0,0.10)",
  "--pes-card-min-height": "76px", "--pes-secondary": "#555555",
  "--pes-success": "#19763b", "--pes-warning": "#8a6100",
  "--pes-error": "#bb3432", "--pes-unknown": "#666666",
  "--pes-dark-logo": "none", "--pes-light-logo": "inline-block",
  ...Object.fromEntries(Object.entries(LIGHT_COLORS).map(([dark, light]) =>
    [`--pes-color-${dark.slice(1)}`, light])),
};
let themeObserver;
let themeHass;

function themeCss(css) {
  return css.replace(/#[0-9a-f]{3,8}\b/gi, color =>
    Object.hasOwn(LIGHT_COLORS, color.toLowerCase())
      ? `var(--pes-color-${color.slice(1).toLowerCase()}, ${color})` : color);
}

function syncTheme() {
  if (typeof document === "undefined") return;
  const root = document.documentElement;
  const currentHass = document.querySelector?.("home-assistant")?.hass || themeHass;
  const light = currentHass?.themes?.darkMode === false;
  if (root.dataset.proxmoxSensorsLight === String(light)
    && (!light || root.style.getPropertyValue?.("--pes-card-bg") === "#ffffff")) return;
  root.dataset.proxmoxSensorsLight = String(light);
  for (const [name, value] of Object.entries(LIGHT_STYLE)) {
    if (light) root.style.setProperty(name, value);
    else root.style.removeProperty(name);
  }
}

function watchTheme(hass) {
  if (typeof document === "undefined") return;
  themeHass = hass;
  syncTheme();
  if (themeObserver || typeof MutationObserver === "undefined") return;
  themeObserver = new MutationObserver(mutations => {
    if (mutations.some(({target}) => target === document.documentElement
      || target === document.body || target.localName?.startsWith("home-assistant"))) syncTheme();
  });
  themeObserver.observe(document.documentElement, {
    attributes: true, attributeFilter: ["style", "class"], childList: true, subtree: true,
  });
}

function options(config) {
  const selected = config.dashboards;
  if (selected !== undefined && (!Array.isArray(selected) || selected.some(x => !FAMILIES.includes(x)))) {
    throw new Error("dashboards must be an array containing pdm, pve, pbs or cluster");
  }
  for (const key of ["show_diagnostics", "show_maintenance_controls"]) {
    if (config[key] !== undefined && typeof config[key] !== "boolean") throw new Error(`${key} must be boolean`);
  }
  return {dashboards: selected ?? FAMILIES, show_diagnostics: config.show_diagnostics ?? true,
    show_maintenance_controls: config.show_maintenance_controls ?? true};
}

function label(ref) {
  const text = ref.metric.replaceAll("_", " ");
  return (ref.job_id ? `${ref.job_id} · ` : "") + text.charAt(0).toUpperCase() + text.slice(1);
}

function styled(card, layout, variant = "normal_card") {
  const css = layout.style?.[variant]?.css;
  if (!css) return card;
  const header = variant === "header_card";
  const lightCard = `ha-card { background: var(--pes-card-bg, ${header ? '#ef7d00' : '#0000'}) !important;
    color: var(--pes-card-fg, white) !important;
    border: var(--pes-card-border, 1px solid ${header ? '#ef7d00' : '#333333'}) !important;
    border-top: var(--pes-card-top, 1px solid ${header ? '#ef7d00' : '#333333'}) !important;
    ${header ? '' : 'border-left: var(--pes-card-border, 5px solid #ef7d00) !important;'}
    border-radius: var(--pes-card-radius, var(--ha-card-border-radius, 12px)) !important;
    box-shadow: var(--pes-card-shadow, var(--ha-card-box-shadow, none)) !important;
    min-height: var(--pes-card-min-height, auto); }`;
  return {...card, card_mod: {style: themeCss(css) + lightCard}};
}

function darkView(view) {
  return {...view, background: `var(--pes-view-bg, ${DASHBOARD_BACKGROUND})`};
}

function resourceCards(resource, block, layout, opts) {
  const refs = resource.references.filter(ref => opts.show_maintenance_controls || !ref.entity_id.startsWith("button."));
  if (!refs.length) return [];
  const cards = [];
  const rows = [];
  for (const ref of refs) {
    // Domain denotes an existing HA button, never its localized name or action.
    if (ref.entity_id.startsWith("button.")) {
      cards.push(styled({type: "tile", entity: ref.entity_id, name: `${resource.title} · ${label(ref)}`,
        tap_action: {action: "perform-action", perform_action: "button.press",
          target: {entity_id: ref.entity_id}, confirmation: {text: `Run ${label(ref)} on ${resource.title}?`}},
        icon_tap_action: {action: "none"}, hold_action: {action: "none"}, double_tap_action: {action: "none"}}, layout));
    } else if (!ref.attribute && HEALTH_TILES.has(ref.metric)
        && ["node_health", "server_health", "cluster_health", "temperatures"].includes(block.id)) {
      cards.push(styled({type: "tile", entity: ref.entity_id,
        name: block.id === "temperatures" ? resource.title : label(ref),
        tap_action: {action: "more-info"}, icon_tap_action: {action: "more-info"}}, layout));
    } else {
      rows.push(ref.attribute ? {type: "attribute", entity: ref.entity_id, attribute: ref.attribute, name: label(ref)}
        : {entity: ref.entity_id, name: label(ref)});
    }
  }
  if (rows.length) cards.unshift(styled({type: "entities", title: resource.title, entities: rows,
    show_header_toggle: false}, layout, block.style));
  return cards;
}

// Escape each non-lowercase-alphanumeric code point (including separators).
// Unlike slugification, this preserves distinctions such as A/a and a-b/a b.
function encodePathPart(part) {
  return Array.from(part, char => /^[a-z0-9]$/.test(char)
    ? char : `_${char.codePointAt(0).toString(16)}_`).join("");
}

export function nodeViewPath(group) {
  if (typeof group.entry_id !== "string" || !group.entry_id) throw new Error("Missing PVE entry identity");
  return `pve-node-${encodePathPart(group.entry_id)}`;
}

export function resourceSubviewPath(resource) {
  const parts = JSON.parse(resource.resource_id);
  if (!Array.isArray(parts) || !parts.length || parts.some(part => typeof part !== "string")) {
    throw new Error("Invalid logical resource identity for PVE subview");
  }
  const guest = ["vm", "ct"].includes(resource.kind);
  return `pve-${guest ? "guest" : "storage"}-` + parts.map(encodePathPart).join("-");
}

// HA dashboard panels have their own url_path. Resolve from the active route,
// including direct subview loads; never assume a fixed /lovelace base.
export function dashboardBasePath(pathname, panels = {}) {
  const matches = Object.values(panels).filter(panel => panel.component_name === "lovelace"
    && panel.url_path && (pathname === `/${panel.url_path}` || pathname.startsWith(`/${panel.url_path}/`)));
  matches.sort((a, b) => b.url_path.length - a.url_path.length);
  return matches.length ? `/${matches[0].url_path}` : null;
}

function resourceTitle(resource) {
  return ["vm", "ct"].includes(resource.kind)
    ? `${resource.kind === "vm" ? "VM" : "CT"} ${resource.guest_id} · ${resource.title}` : resource.title;
}

// PVE main presentation is independent of the generic family/subview renderer.
// HA Markdown strips class, style and data-* attributes. All presentation
// selectors below use admitted HTML structure, a/abbr title, and font color.
// Dynamic CSS belongs to Card Mod's template, never inline Markdown styles.
const PVE_CSS = `ha-card { background: #10191e; color: #fff; border: 1px solid #303b42;
  border-top: 4px solid #ef7d00; border-radius: 15px; box-shadow: none;
  --primary-text-color: #fff; --secondary-text-color: #b7c2cc; }
  ha-markdown { padding: 0 !important; }`;
const lightCardCss = header => `ha-card { background: var(--pes-card-bg, #10191e) !important;
  color: var(--pes-card-fg, #fff) !important; border: var(--pes-card-border, 1px solid #303b42) !important;
  border-top: var(--pes-card-top, ${header ? '1px solid #303b42' : '4px solid #ef7d00'}) !important;
  border-radius: var(--pes-card-radius, 15px) !important;
  box-shadow: var(--pes-card-shadow, none) !important;
  min-height: var(--pes-card-min-height, auto);
  --primary-text-color: var(--pes-card-fg, #fff);
  --secondary-text-color: var(--pes-secondary, #b7c2cc); }`;
const THEME_MARKDOWN_CSS = `
  header img[src$="logo_small.png"] { display: var(--pes-dark-logo, inline-block); }
  header img[src$="logo_small2.png"] { display: var(--pes-light-logo, none); }
  font[color="#4cc653"] { color: var(--pes-success, #4cc653); }
  font[color="#ffca28"] { color: var(--pes-warning, #ffca28); }
  font[color="#ef5350"] { color: var(--pes-error, #ef5350); }
  font[color="#a6b0b9"] { color: var(--pes-unknown, #a6b0b9); }`;
const PVE_MARKDOWN_CSS = `:host { padding: 0 !important; }
  * { box-sizing: border-box; }
  section { padding: 14px; min-height: 240px; }
  section > header { display: flex; align-items: center; gap: 12px; margin-bottom: 18px; }
  h2 { font: inherit; font-weight: 600; margin: 0; color: #fff; }
  ha-icon { --mdc-icon-size: 24px; flex: none; }
  section > header > ha-icon:first-child, header > div > ha-icon { color: #ef7d00; }
  ha-icon[icon="mdi:chevron-right"] { margin-left: auto; color: #b7c2cc; --mdc-icon-size: 18px; }
  dl { display: grid; grid-template-columns: repeat(auto-fit, minmax(75px, 1fr)); gap: 10px; margin: 0; }
  dl > div { border: 1px solid #303b42; border-radius: 7px; background: #151f25;
    display: flex; flex-direction: column; align-items: center; gap: 14px; padding: 14px 6px; min-width: 0; }
  dt { color: #cbd5df; text-align: center; overflow-wrap: anywhere; }
  dd { margin: 0; width: 100%; display: flex; flex-direction: column; align-items: center; gap: 14px; }
  dd strong { font-weight: 600; color: #fff; font-variant-numeric: tabular-nums; }
  dd > ha-icon { color: #ef7d00; --mdc-icon-size: 30px; }
  figure { display: grid; place-items: center; width: 100%; max-width: 88px; aspect-ratio: 1; position: relative; margin: 0; }
  figure::before { content: ''; position: absolute; inset: 0; border-radius: 50%;
    background: conic-gradient(from 225deg, #4cc653 0deg var(--fill, 0deg), #303b42 var(--fill, 0deg) 270deg, transparent 270deg);
    mask: radial-gradient(farthest-side, transparent calc(100% - 6px), #000 0); }
  figure strong { text-align: center; overflow-wrap: anywhere; }
  nav { display: flex; flex-direction: column; gap: 5px; }
  nav > :is(a, article) { display: grid; grid-template-columns: 24px minmax(0, 1fr) auto; align-items: center;
    gap: 10px; min-height: 42px; padding: 8px; border: 1px solid #2c373e; border-radius: 8px;
    color: #dbe3eb; background: #101a20; text-decoration: none; }
  nav > a:hover { background: #1b2931; border-color: #697b88; }
  nav > a:focus-visible { outline: 2px solid #ef7d00; outline-offset: 2px; }
  nav > :is(a, article) > ha-icon { color: #ef7d00; --mdc-icon-size: 18px; }
  nav span { min-width: 0; overflow-wrap: anywhere; }
  nav > article > span:last-child { text-align: right; font-variant-numeric: tabular-nums; }
  a[title="Storage"] { grid-template-columns: 20px minmax(65px, 1fr) minmax(50px, 1fr) auto 16px; }
  a[title="Storage"] > u { background: #243037; border-radius: 8px; height: 12px; overflow: hidden; text-decoration: none; }
  a[title="Storage"] > u::before { content: ''; display: block; height: 100%; width: var(--usage, 0%); background: #4193ef; border-radius: inherit; }
  a[title="Guest"] { grid-template-columns: 14px auto minmax(0, 1fr) auto 16px; }
  a[title="Guest"] > span:last-of-type { display: flex; gap: 6px; white-space: nowrap; font-variant-numeric: tabular-nums; }
  nav > :is(a[title="Replication"], article:has(> abbr)) { grid-template-columns: 14px minmax(0, 1fr) auto 16px; }
  abbr { text-decoration: none; border: 0; }
  font > i { width: 12px; height: 12px; border-radius: 50%; background: currentColor; display: inline-block; }
  mark { display: inline-flex; align-items: center; border-radius: 9px; padding: 10px 14px; background: #253038; }
  mark > font { display: inline-flex; align-items: center; gap: 8px; }
  mark:has(font[color="#4cc653"]) { background: #132d23; border: 1px solid #29513a; }
  mark:has(font[color="#ef5350"]) { background: #351b20; border: 1px solid #66333b; }
  ha-markdown-element > header { display: flex; align-items: center; gap: 24px; flex-wrap: wrap; min-height: 92px; padding: 16px 20px; }
  ha-markdown-element > header > div { display: flex; align-items: center; gap: 14px; min-width: 0; }
  header > div > strong { font-weight: 600; color: #fff; }
  aside { margin-left: auto; display: flex; gap: 20px; align-items: center; flex-wrap: wrap; }
  aside > div { display: flex; flex-direction: column; gap: 6px; border-left: 1px solid #28343b; padding-left: 16px; }
  aside > div > span { color: #b7c2cc; }
  header img { width: 56px; height: auto; object-fit: contain; }
  @media (max-width: 600px) { section { min-height: 0; } aside { margin-left: 0; gap: 12px; }
    a[title="Guest"], a[title="Storage"] { gap: 6px; } }`;

const blockRefs = (group, block) => (group.blocks[block] || []).flatMap(resource =>
  resource.references.map(ref => ({resource, ref})));
const metricRef = (resource, metric) => resource.references.find(ref => ref.metric === metric);
const expression = ref => ref.attribute
  ? `state_attr(${JSON.stringify(ref.entity_id)}, ${JSON.stringify(ref.attribute)})`
  : `states(${JSON.stringify(ref.entity_id)})`;
const value = ref => `{{ (${expression(ref)} if ${expression(ref)} is not none else '—') | e }}`;
const percent = ref => `{% set n = ${expression(ref)} %}{% if is_number(n) %}{{ n | float | round(1) }} %{% else %}{{ (n if n is not none else '—') | e }}{% endif %}`;
// Model text is a Jinja string literal and escaped HTML, not executable markup.
const text = input => `{{ ${JSON.stringify(String(input))} | e }}`;
const icon = name => `<ha-icon icon="${name}"></ha-icon>`;
const logo = '<img src="/proxmox_sensors/dashboard/logo_small.png" alt="Proxmox Extended Sensors" width="56">'
  + '<img src="/proxmox_sensors/dashboard/logo_small2.png" alt="" width="56">';
const chevron = icon('mdi:chevron-right');
const semanticState = ref => `{% set raw = ${ref ? expression(ref) : 'none'} %}{% set s = (raw if raw is not none else '—') | string %}{% set color = '#4cc653' if s | lower in ['online','running','ok','good','healthy','connected'] else '#ffca28' if s | lower in ['warning','degraded','partial'] else '#ef5350' if s | lower in ['error','critical','offline','faulted','failed'] else '#a6b0b9' if s | lower in ['unknown','unavailable'] else '#a6b0b9' %}`;
const statusDot = '<abbr title="{{ s | e }}"><font color="{{ color }}"><i></i></font></abbr>';
function statusValue(ref, pill = false) {
  const body = `<font color="{{ color }}">${pill ? '<i></i> ' : ''}{{ s | e }}</font>`;
  return `${semanticState(ref)}${pill ? `<mark>${body}</mark>` : body}`;
}
// Standard state display metadata only; no hardware attribute discovery.
const withUnit = ref => `${value(ref)}{% if is_number(${expression(ref)}) %} {{ (state_attr(${JSON.stringify(ref.entity_id)}, 'unit_of_measurement') or '') | e }}{% endif %}`;
function pveMarkdown(title, content, refs = [], headingIcon = 'mdi:information-outline', dynamicCSS = '') {
  const heading = title ? `<header>${icon(headingIcon)}<h2>${title}</h2>${chevron}</header>` : '';
  return {type: 'markdown', content: title ? `<section>${heading}${content}</section>` : content,
    entity_id: [...new Set(refs.map(ref => ref.entity_id))], grid_options: {columns: 12, rows: 'auto'},
    card_mod: {style: {'.': themeCss(title ? PVE_CSS : PVE_CSS.replace('border-top: 4px solid #ef7d00;', ''))
      + lightCardCss(!title),
      'ha-markdown$': themeCss(PVE_MARKDOWN_CSS + dynamicCSS) + THEME_MARKDOWN_CSS}}};
}
function rowsCard(title, rows, refs, headingIcon, dynamicCSS = '') {
  return rows.length ? pveMarkdown(title, `<nav>${rows.join('')}</nav>`, refs, headingIcon, dynamicCSS) : null;
}
function readableTitle(resource, fallback) {
  const title = String(resource.title || '').trim();
  // Hide identifier-shaped labels; never interpret them as hardware categories.
  return !title || /(?:\b(?:sensor|binary_sensor)\.|\b(?:pve_|proxmox_|p_node_))/i.test(title) ? fallback : title;
}
function logicalName(resource, kind, fallback) {
  try {
    const parts = JSON.parse(resource.resource_id);
    if (parts.length === 3 && parts[1] === kind && typeof parts[2] === 'string') return parts[2];
  } catch { /* Optional display name; navigation validates its own identity. */ }
  return readableTitle(resource, fallback);
}
function diskDisplayName(resource, detail = false) {
  try {
    const parts = JSON.parse(resource.resource_id);
    if (parts.length === 3 && parts[1] === 'physical_disk') {
      return readableTitle(resource, 'Disk').replace(/^2\.\s+/, '');
    }
  } catch { /* Legacy disk resources use their existing path label. */ }
  const name = logicalName(resource, 'disks', 'Disk');
  return detail && !name.startsWith('/dev/') ? `/dev/${name}` : name;
}
function diagnosticsDiskName(resource) {
  try {
    const parts = JSON.parse(resource.resource_id);
    if (parts.length === 3 && parts[1] === 'physical_disk') {
      return readableTitle(resource, 'Disk').replace(/\s+\d+(?:[.,]\d+)?\s+(?:TB|TiB|GB|GiB)\s*$/i, '');
    }
  } catch { /* Legacy disk resources keep their current display name. */ }
  return diskDisplayName(resource);
}
function guestName(resource) {
  const title = readableTitle(resource, '—');
  const type = resource.kind === 'ct' ? 'CT' : 'VM';
  // Exact wrappers emitted by sensor/ct.py and sensor/vm.py, display only.
  const prefix = resource.kind === 'ct' ? '3. CT: ' : '4. VM: ';
  const suffix = `-(${resource.guest_id})`;
  if (title.startsWith(prefix) && title.endsWith(suffix)) return title.slice(prefix.length, -suffix.length);
  return title.startsWith(`${type}: `) ? title.slice(type.length + 2) : title;
}
function pveVersion(ref) {
  return `{% set v = ${expression(ref)} %}{{ (v.split('/')[1] if v is string and v.startswith('pve-manager/') else (v if v is not none else '—')) | e }}`;
}
const PVE_CLUSTER_HEADER_CSS = `ha-markdown-element > header > div:nth-of-type(2) { margin-left: auto; min-width: 110px;
  flex-direction: column; align-items: center; gap: 6px; }
  ha-markdown-element > header > div:nth-of-type(2) > span { color: #b7c2cc; }
  ha-markdown-element > header > aside { margin-left: 0; }
  @media (max-width: 600px) { ha-markdown-element > header > div:nth-of-type(2) { margin-left: 0; align-items: flex-start; } }`;
function buildPveNodeHeader(group) {
  const refs = [...blockRefs(group, 'header'), ...blockRefs(group, 'node_health')].map(item => item.ref);
  const facts = [], selected = [];
  const nodeRef = refs.find(ref => ref.metric === 'health' && !ref.attribute);
  const cluster = nodeRef
    ? `{% set cluster_status = state_attr(${JSON.stringify(nodeRef.entity_id)}, 'cluster_association_status') %}{% set cluster_name = state_attr(${JSON.stringify(nodeRef.entity_id)}, 'associated_cluster_name') %}{% set cluster_labels = {'independent':'Independent','legacy':'Legacy','pending':'Pending','invalid':'Invalid','incomplete':'Incomplete','cluster_inactive':'Inactive','ambiguous':'Ambiguous'} %}{{ (cluster_name if cluster_status == 'associated' and cluster_name else cluster_labels.get(cluster_status, '—')) | e }}`
    : '—';
  for (const [metric, title] of [['uptime_seconds', 'Uptime'], ['kernel_version', 'Kernel'], ['pve_version', 'PVE'], ['health', 'Health'], ['status', 'Status']]) {
    const ref = (metric === 'kernel_version' && refs.find(item => item.metric === metric && !item.attribute))
      || refs.find(item => item.metric === metric);
    if (!ref) continue;
    selected.push(ref);
    let display = value(ref);
    if (metric === 'uptime_seconds') display = `{% set u = ${expression(ref)} %}{% if is_number(u) and u | float >= 0 %}{{ (u | float / 86400) | int }}d {{ ((u | float % 86400) / 3600) | int }}h{% else %}{{ (u if u is not none else '—') | e }}{% endif %}`;
    if (metric === 'pve_version') display = pveVersion(ref);
    if (metric === 'status') display = statusValue(ref, true);
    facts.push(metric === 'status' ? display : `<div><span>${title}</span><strong>${display}</strong></div>`);
  }
  return {...pveMarkdown(null, `<header><div>${logo}${icon('mdi:server')}<strong>${text(group.node || group.entry_id)} · Proxmox VE</strong></div><div><span>Cluster</span><strong>${cluster}</strong></div><aside>${facts.join('')}</aside></header>`, selected, 'mdi:information-outline', PVE_CLUSTER_HEADER_CSS),
    grid_options: {columns: 'full', rows: 'auto'}};
}
// Markdown admits anchors, but strips inline event handlers. Handle only our
// mini-panel links and dispatch HA's more-info event from the clicked element.
export function handlePveMoreInfo(event) {
  const link = event.composedPath().find(node => node?.getAttribute?.('title') === 'PVE more-info'
    && node.localName === 'a');
  const href = link?.getAttribute('href');
  if (!href?.startsWith('#proxmox-more-info=')) return;
  let entityId;
  try { entityId = decodeURIComponent(href.slice('#proxmox-more-info='.length)); } catch { return; }
  if (!/^(sensor|binary_sensor)\.[a-z0-9_]+$/.test(entityId)) return;
  event.preventDefault();
  event.stopPropagation();
  link.dispatchEvent(new CustomEvent('hass-more-info', {detail: {entityId}, bubbles: true, composed: true}));
}
const moreInfoListener = Symbol.for('proxmox-sensors.more-info-listener');
if (window.addEventListener && !window[moreInfoListener]) {
  window.addEventListener('click', handlePveMoreInfo, true);
  window[moreInfoListener] = handlePveMoreInfo;
}
const miniPanelLink = (ref, content = '') => `<a title="PVE more-info" href="#proxmox-more-info=${encodeURIComponent(ref.entity_id)}">${content}</a>`;
const MINI_PANEL_CSS = `dl > div { position: relative; }
  dl > div a[title="PVE more-info"] { position: absolute; inset: 0; z-index: 1; border-radius: 7px; cursor: pointer; }
  dl > div a[title="PVE more-info"]:hover { background: rgba(255,255,255,0.035); }
  dl > div a[title="PVE more-info"]:focus-visible { outline: 2px solid #b7c2cc; outline-offset: 2px; }`;
const PVE_TOP_CARD_CSS = `@media (min-width: 900px) { section { height: 360px; min-height: 360px; } }`;
const PVE_CENTERED_TOP_CARD_CSS = `@media (min-width: 900px) {
  section { display: flex; flex-direction: column; }
  section > dl { flex: 1; align-content: center; }
}`;
const PVE_GUEST_LIST_CSS = `@media (min-width: 900px) {
  section { height: 500px; min-height: 500px; display: flex; flex-direction: column; overflow: hidden; }
  section > header { flex: none; }
  section > nav { flex: 1; min-height: 0; overflow-y: auto; overflow-x: hidden;
    padding-right: 4px; scrollbar-gutter: stable; overscroll-behavior: contain; }
}`;

function buildNodeHealthBlock(group) {
  const items = blockRefs(group, 'node_health'), selected = [], css = [];
  const panels = Object.entries({cpu: 'CPU', memory: 'RAM', swap: 'Swap', load: 'Load', ksm: 'KSM'}).flatMap(([metric, name]) => {
    const ref = items.find(item => item.ref.metric === metric)?.ref;
    if (!ref) return [];
    selected.push(ref);
    // Load has no denominator. Its neutral arc never pretends to be a percent.
    const status = items.find(item => item.ref.metric === 'ksm_status')?.ref;
    const fill = metric === 'load' ? '0' : metric === 'ksm' && status
      ? `{% set total = state_attr(${JSON.stringify(status.entity_id)}, 'ram_total_bytes') %}{{ ([0, [100 * (n | float) * 1073741824 / (total | float), 100] | min] | max) * 2.7 if is_number(n) and is_number(total) and total | float > 0 else 0 }}`
      : `{{ ([0, [100, n | float] | min] | max) * 2.7 if is_number(n) else 0 }}`;
    css.push(`{% set n = ${expression(ref)} %} dl > div:nth-child(${selected.length}) figure { --fill: ${fill}deg; }`);
    return [`<div><dt>${name}</dt><dd><figure><strong>${metric === 'ksm' ? withUnit(ref) : metric === 'load' ? value(ref) : percent(ref)}</strong></figure>${miniPanelLink(ref)}</dd></div>`];
  });
  return panels.length ? pveMarkdown('Node Health', `<dl>${panels.join('')}</dl>`, selected, 'mdi:pulse',
    MINI_PANEL_CSS + PVE_TOP_CARD_CSS + PVE_CENTERED_TOP_CARD_CSS
    + 'dl { grid-template-columns: repeat(5, minmax(0, 1fr)); } @media (max-width: 600px) { dl { grid-template-columns: repeat(auto-fit, minmax(75px, 1fr)); } }'
    + css.join('')) : null;
}
function physicalDiskTemperatureName(group, resource, ref, hass) {
  if (ref.translation_key !== 'disk_temperature_c' || resource.kind !== 'disks') return null;
  try {
    const parts = JSON.parse(resource.resource_id);
    if (parts.length !== 3 || parts[1] !== 'physical_disk') return null;
  } catch { return null; }
  const capacity = (group.blocks.diagnostics || []).find(item => item.resource_id === resource.resource_id)
    ?.references.find(item => item.metric === 'disks');
  const attrs = hass.states?.[capacity?.entity_id]?.attributes || {};
  const generated = String(resource.title || '').match(/^2\.\s+(HDD|SSD|NVME|DISK)\b/i);
  const kind = String(attrs.Type || generated?.[1] || 'Disk').toLowerCase();
  const type = {hdd: 'HDD', ssd: 'SSD', nvme: 'NVMe', disk: 'Disk'}[kind] || 'Disk';
  const bytes = attrs['Raw Capacity (Bytes)'];
  const titleSize = generated ? String(resource.title).match(/\s+(\d+(?:[.,]\d+)?)\s+TB\s*$/i) : null;
  const tebibytes = typeof bytes === 'number' && Number.isFinite(bytes) && bytes > 0
    ? bytes / 1024 ** 4 : titleSize ? Number(titleSize[1].replace(',', '.')) : null;
  if (tebibytes === null) return type;
  const locale = hass.locale?.language || hass.language || 'en';
  const digits = tebibytes >= 0.1 ? 1 : 0;
  const size = tebibytes >= 0.1 ? tebibytes : tebibytes * 1024;
  return `${type} ${new Intl.NumberFormat(locale, {minimumFractionDigits: digits,
    maximumFractionDigits: digits}).format(size)}${tebibytes >= 0.1 ? 'T' : 'G'}`;
}
function nvmeTemperaturePairs(group, items, hass) {
  const nodeByName = new Map(), diskByName = new Map();
  const add = (map, name, ref) => map.set(name, [...(map.get(name) || []), ref]);
  for (const {ref} of items) {
    if (ref.translation_key !== 'hw_nvme_temperature') continue;
    const name = String(ref.original_name || '').trim().replace(/\s+/g, ' ').toLowerCase();
    if (name) add(nodeByName, name, ref);
  }
  for (const resource of group.blocks.diagnostics || []) {
    if (resource.kind !== 'disks') continue;
    try {
      const parts = JSON.parse(resource.resource_id);
      if (parts.length !== 3 || parts[1] !== 'physical_disk') continue;
    } catch { continue; }
    const capacity = resource.references.find(item => item.metric === 'disks');
    const attrs = hass.states?.[capacity?.entity_id]?.attributes || {};
    if (String(attrs.Type || '').toLowerCase() !== 'nvme') continue;
    const model = String(attrs['SMART Model'] || attrs.Model || '').trim().replace(/\s+/g, ' ');
    const bytes = Number(attrs['Raw Capacity (Bytes)']);
    if (!model || !Number.isFinite(bytes) || bytes <= 0) continue;
    const gib = Math.trunc(Math.round(bytes / 1024 ** 3 * 10) / 10);
    const temperature = items.find(item => item.resource.resource_id === resource.resource_id
      && item.ref.translation_key === 'disk_temperature_c')?.ref;
    add(diskByName, `${model} ${gib}GB`.toLowerCase(), temperature || null);
  }
  const nodeToSmart = new Map(), smartToNode = new Map();
  for (const [name, nodes] of nodeByName) {
    const disks = diskByName.get(name) || [];
    if (nodes.length !== 1 || disks.length !== 1 || !disks[0]) continue;
    nodeToSmart.set(nodes[0].entity_id, disks[0].entity_id);
    smartToNode.set(disks[0].entity_id, nodes[0].entity_id);
  }
  return {nodeToSmart, smartToNode};
}
function buildTemperatureBlock(group, hass) {
  const items = blockRefs(group, 'temperatures');
  const {nodeToSmart, smartToNode} = nvmeTemperaturePairs(group, items, hass);
  const names = items.map(({resource, ref}) => physicalDiskTemperatureName(group, resource, ref, hass));
  const totals = new Map();
  for (const name of names) if (name) totals.set(name, (totals.get(name) || 0) + 1);
  const seen = new Map();
  return items.length ? pveMarkdown('Temperatures', `<dl>${items.map(({ref}, index) => {
    // Integration-owned translation keys identify the measured device, never
    // resource titles, localized names, entity IDs or enumeration order.
    const presentation = new Map([
      ['cpu_temperature', ['CPU', 'mdi:cpu-64-bit']],
      ['chipset_temp', ['Chipset', 'mdi:chip']],
      ['hw_nvme_temperature', ['NVMe', 'mdi:harddisk']],
    ]).get(ref.translation_key);
    const diskName = names[index];
    const number = diskName ? (seen.get(diskName) || 0) + 1 : 0;
    if (diskName) seen.set(diskName, number);
    const [name, deviceIcon] = diskName
      ? [totals.get(diskName) > 1 ? `${diskName} · ${number}` : diskName, 'mdi:thermometer']
      : presentation || [readableTitle({title: ref.name === ref.entity_id ? null : ref.name}, 'Temperature'), 'mdi:thermometer'];
    const row = `<div><dt>${text(name)}</dt><dd>${icon(deviceIcon)}<strong>${withUnit(ref)}</strong>${miniPanelLink(ref)}</dd></div>`;
    const smart = nodeToSmart.get(ref.entity_id) || (smartToNode.has(ref.entity_id) ? ref.entity_id : null);
    if (!smart) return row;
    const valid = `is_number(states(${JSON.stringify(smart)})) and state_attr(${JSON.stringify(smart)}, "SMART Poll Status") == "ok"`;
    return `{% if ${nodeToSmart.has(ref.entity_id) ? `not (${valid})` : valid} %}${row}{% endif %}`;
  }).join('')}</dl>`, items.map(item => item.ref), 'mdi:thermometer',
    MINI_PANEL_CSS + PVE_TOP_CARD_CSS + PVE_CENTERED_TOP_CARD_CSS) : null;
}
function buildStorageSummaryBlock(group, basePath) {
  const resources = (group.blocks.storage || []).filter(resource => resource.references.length), refs = [], css = [];
  const rows = resources.map((resource, i) => {
    const usage = metricRef(resource, 'usage');
    if (usage) {
      refs.push(usage);
      css.push(`{% set n = ${expression(usage)} %} nav > a:nth-child(${i + 1}) > u { --usage: {{ [0, [100, n | float] | min] | max if is_number(n) else 0 }}%; }`);
    }
    return `<a title="Storage" href="${basePath}/${resourceSubviewPath(resource)}">${icon('mdi:database')}<span>${text(logicalName(resource, 'storage', 'Storage'))}</span>${usage ? '<u></u>' : '<span></span>'}<span>${usage ? percent(usage) : '—'}</span>${chevron}</a>`;
  });
  return rowsCard('Storage', rows, refs, 'mdi:database', css.join(''));
}
function buildGuestSummaryBlock(group, kind, basePath) {
  const resources = (group.blocks.guests || []).filter(resource => resource.kind === kind && resource.references.length), refs = [];
  const rows = resources.map(resource => {
    const status = metricRef(resource, 'status'), cpu = metricRef(resource, 'cpu_usage'), ram = metricRef(resource, 'memory_usage');
    const used = !ram && metricRef(resource, 'memory_used'), total = !ram && metricRef(resource, 'memory_total');
    refs.push(...[status, cpu, ram, ...(used && total ? [used, total] : [])].filter(Boolean));
    // Both current VM/CT memory sensors use GiB. Never display the operands or
    // turn absent/unavailable values into a percentage of zero.
    const memory = ram ? percent(ram) : used && total
      ? `{% set used = ${expression(used)} %}{% set total = ${expression(total)} %}{% if is_number(used) and is_number(total) and used | float >= 0 and total | float > 0 %}{{ (100 * (used | float) / (total | float)) | round(1) }} %{% else %}—{% endif %}` : '';
    const metrics = [cpu ? `<abbr title="CPU">${percent(cpu)}</abbr>` : '', memory ? `<abbr title="RAM">${memory}</abbr>` : ''].filter(Boolean).join('<span>|</span>');
    const running = `{% if s | lower == 'running' %}${metrics}{% else %}<font color="{{ color }}">{{ 'Stopped' if s | lower == 'stopped' else s | e }}</font>{% endif %}`;
    return `${semanticState(status)}<a title="Guest" href="${basePath}/${resourceSubviewPath(resource)}">${statusDot}<span>${text(resource.guest_id)}</span><span>${text(guestName(resource))}</span><span>${running}</span>${chevron}</a>`;
  });
  return rowsCard(`${kind === 'ct' ? 'CTs' : 'VMs'} (${resources.length})`, rows, refs,
    kind === 'ct' ? 'mdi:cube-outline' : 'mdi:monitor', PVE_GUEST_LIST_CSS);
}
function buildReplicationBlock(group, basePath) {
  const rows = [], refs = [];
  for (const resource of group.blocks.replication || []) {
    const status = metricRef(resource, 'replication_status');
    const jobs = [...new Set(resource.references.filter(ref => ref.job_id).map(ref => ref.job_id))];
    if (!jobs.length && status) jobs.push(null);
    for (const job of jobs) {
      if (status) refs.push(status);
      // A guest aggregate status is not an individual job result.
      const body = `${statusDot}<span>${text(resource.kind === 'ct' ? 'CT' : 'VM')} ${text(resource.guest_id)}${job ? ` · ${text(job)}` : ''}</span><abbr title="Guest replication status"><font color="{{ color }}">{{ s | e }}</font></abbr>${chevron}`;
      const guest = (group.blocks.guests || []).find(item => item.resource_id === resource.resource_id && item.references.length);
      rows.push(`${semanticState(status)}${guest ? `<a title="Replication" href="${basePath}/${resourceSubviewPath(guest)}">${body}</a>` : `<article>${body}</article>`}`);
    }
  }
  return rowsCard(`Replication (${rows.length})`, rows, refs, 'mdi:sync');
}
function buildNodeInfoBlock(group) {
  const rows = [], refs = [];
  const fields = [
    ['node_info', 'node_updates', 'Updates', 'mdi:update'],
    ['node_info', 'node_network_rx', 'Network RX', 'mdi:download-network'],
    ['node_info', 'node_network_tx', 'Network TX', 'mdi:upload-network'],
    ['node_health', 'iowait', 'I/O Wait', 'mdi:timer-sand'],
    ['node_info', 'ksm_status', 'KSM', 'mdi:memory'],
    ['tasks', 'node_last_task', 'Last Task', 'mdi:format-list-bulleted'],
  ];
  for (const [block, metric, title, glyph] of fields) {
    const ref = blockRefs(group, block).find(item => item.ref.metric === metric)?.ref;
    if (ref) {
      refs.push(ref);
      rows.push(moreInfoRow(ref, `${icon(glyph)}<span>${title}</span><span>${metric === 'node_last_task' ? value(ref) : withUnit(ref)}</span>`));
    }
  }
  return rowsCard('Node Info', rows, refs, 'mdi:information-outline', MORE_INFO_ROW_CSS
    + 'nav > :is(a, article) > ha-icon { color: #ef7d00; }' + PVE_TOP_CARD_CSS);
}
const MORE_INFO_ROW_CSS = 'nav > a[title="PVE more-info"] { cursor: pointer; } nav > a[title="PVE more-info"] > span:last-child { text-align: right; font-variant-numeric: tabular-nums; }';
const moreInfoRow = miniPanelLink;
function buildDiagnosticsBlock(group, basePath, diskPaths, sidecarPath) {
  const temperatures = new Set(blockRefs(group, 'temperatures').map(({ref}) => ref.entity_id)), seen = new Set();
  const items = blockRefs(group, 'diagnostics').filter(({resource, ref}) => {
    if (!['sidecar', 'sidecar_update', 'zfs', 'disks'].includes(ref.metric) || temperatures.has(ref.entity_id)) return false;
    const key = `${ref.metric === 'sidecar_update' ? 'sidecar' : ref.metric}:${resource.resource_id || ref.entity_id}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
  return rowsCard('Diagnostics', items.map(({resource, ref}) => {
    const title = ['sidecar', 'sidecar_update'].includes(ref.metric) ? 'Sidecar' : ref.metric === 'zfs' ? `ZFS · ${logicalName(resource, 'zfs', 'Pool')}` : diagnosticsDiskName(resource);
    const content = `${icon(ref.metric === 'disks' ? 'mdi:harddisk' : ref.metric === 'zfs' ? 'mdi:database-check' : 'mdi:connection')}<span>${text(title)}</span><span>${ref.metric === 'disks' ? withUnit(ref) : statusValue(ref)}</span>`;
    return ['sidecar', 'sidecar_update'].includes(ref.metric) && sidecarPath
      ? `<a title="Sidecar" href="${basePath}/${sidecarPath}">${content}${chevron}</a>`
      : ref.metric === 'disks' && diskPaths?.has(resource.resource_id)
      ? `<a title="Disk" href="${basePath}/${diskPaths.get(resource.resource_id)}">${content}${chevron}</a>`
      : moreInfoRow(ref, content);
  }), items.map(item => item.ref), 'mdi:tools', MORE_INFO_ROW_CSS
    + 'nav > a[title="Disk"], nav > a[title="Sidecar"] { grid-template-columns: 24px minmax(0, 1fr) auto 16px; }');
}
function buildPveNodeView(group, opts, basePath, diskPaths, sidecarPath, hass) {

  const sections = [
    {
      type: 'grid',
      column_span: 3,
      cards: [buildPveNodeHeader(group)]
    }
  ];

  const topCards = [
    buildNodeHealthBlock(group),
    buildTemperatureBlock(group, hass),
    buildNodeInfoBlock(group),
  ];
  const lowerSections = [
    [
      buildStorageSummaryBlock(group, basePath),
      opts.show_diagnostics ? buildDiagnosticsBlock(group, basePath, diskPaths, sidecarPath) : null,
      buildReplicationBlock(group, basePath),
    ],
    [
      buildGuestSummaryBlock(group, 'ct', basePath),
    ],
    [
      buildGuestSummaryBlock(group, 'vm', basePath),
    ],
  ];

  for (const card of topCards) {
    if (card) sections.push({type: 'grid', cards: [card]});
  }
  for (const cards of lowerSections.map(items => items.filter(Boolean))) {
    if (cards.length) sections.push({type: 'grid', cards});
  }

  return darkView({
    title: group.node || group.entry_id,
    path: nodeViewPath(group),
    icon: ICONS.pve,
    type: 'sections',
    max_columns: 3,
    sections
  });
}

function sidecarSubviewPath(group) {
  return `pve-sidecar-${encodePathPart(group.entry_id)}`;
}

function hardwareCategory(ref, hass) {
  const attrs = hass.states?.[ref.entity_id]?.attributes || {};
  const deviceClass = String(attrs.device_class || ref.device_class || '').toLowerCase();
  const unit = String(attrs.unit_of_measurement || ref.unit || '').toLowerCase();
  if (deviceClass === 'temperature' || ['°c', '°f'].includes(unit)) return 'Temperatures';
  if (unit === 'rpm' || deviceClass === 'fan') return 'Fans';
  if (deviceClass === 'voltage' || ['v', 'mv'].includes(unit)) return 'Voltages';
  if (['power', 'energy'].includes(deviceClass) || ['w', 'kw', 'wh', 'kwh'].includes(unit)) return 'Power and consumption';
  return 'Other hardware';
}

function hardwareName(resource, ref, group, hass) {
  const friendly = hass.states?.[ref.entity_id]?.attributes?.friendly_name;
  const candidate = typeof friendly === 'string' && friendly.trim() ? friendly
    : ref.name && ref.name !== ref.entity_id ? ref.name : readableTitle(resource, ref.entity_id);
  const node = String(group.node || '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const nodePrefix = node ? new RegExp(`^(?:\\d+\\.\\s*)?Node:\\s*${node}(?=\\s|[·:|-]|$)\\s*[·:|-]?\\s*`, 'i') : /^$/;
  const bareNode = node ? new RegExp(`^${node}(?=\\s|[·:|-]|$)\\s*[·:|-]?\\s*`, 'i') : /^$/;
  return candidate.replace(/^Proxmox Extended Sensors\s*[·:|-]?\s*/i, '')
    .replace(nodePrefix, '')
    .replace(/^\d+\.\s*(?:Hardware|Sensors):\s*/i, '')
    .replace(bareNode, '').trim() || candidate.trim();
}

const SIDECAR_UPDATE_ANSWERS = {
  en: ['Yes', 'No'], es: ['Sí', 'No'], de: ['Ja', 'Nein'],
  fr: ['Oui', 'Non'], it: ['Sì', 'No'], nl: ['Ja', 'Nee'],
  pt: ['Sim', 'Não'], ru: ['Да', 'Нет'], uk: ['Так', 'Ні'],
  zh: ['是', '否'],
};

function sidecarUpdateAnswers(hass) {
  const language = String(hass.locale?.language || hass.language || 'en').toLowerCase().split(/[-_]/)[0];
  return SIDECAR_UPDATE_ANSWERS[language] || SIDECAR_UPDATE_ANSWERS.en;
}

function sidecarDetailCard(group, hass) {
  const sidecar = blockRefs(group, 'diagnostics').find(({ref}) => ref.metric === 'sidecar')?.ref;
  const sidecarUpdate = blockRefs(group, 'diagnostics').find(({ref}) => ref.metric === 'sidecar_update')?.ref;
  const seen = new Set();
  const hardware = [...blockRefs(group, 'temperatures'), ...blockRefs(group, 'diagnostics')]
    .filter(({ref}) => ref.metric === 'temperature' || ref.metric === 'hardware')
    .filter(({ref}) => !seen.has(ref.entity_id) && seen.add(ref.entity_id));
  const names = hardware.map(({resource, ref}) => hardwareName(resource, ref, group, hass));
  const nameCounts = new Map();
  for (const name of names) nameCounts.set(name, (nameCounts.get(name) || 0) + 1);
  const categories = ['Temperatures', 'Fans', 'Voltages', 'Power and consumption', 'Other hardware'];
  const groups = new Map(categories.map(category => [category, []]));
  for (let index = 0; index < hardware.length; index++) {
    const item = hardware[index];
    const name = names[index];
    groups.get(hardwareCategory(item.ref, hass)).push({...item,
      name: nameCounts.get(name) > 1 ? `${name} · ${item.ref.entity_id}` : name});
  }
  const available = ref => `(states(${JSON.stringify(ref.entity_id)}) | lower) not in ['unknown', 'unavailable', 'none', '']`;
  const sections = categories.map(category => {
    const items = groups.get(category);
    if (!items.length) return '';
    const rows = items.map(({name, ref}) => {
      const id = JSON.stringify(ref.entity_id);
      return `{% if ${available(ref)} %}<article>${icon('mdi:chevron-right')}<span>${text(name)}</span><span>{{ states(${id}) | e }}{% set unit = state_attr(${id}, 'unit_of_measurement') %}{% if unit %} {{ unit | e }}{% endif %}</span></article>{% endif %}`;
    }).join('');
    return `{% if ${items.map(({ref}) => available(ref)).join(' or ')} %}<h3>${category}</h3><nav>${rows}</nav>{% endif %}`;
  }).join('');
  const version = sidecar ? `{% set v = state_attr(${JSON.stringify(sidecar.entity_id)}, 'sidecar_version') %}{% set c = state_attr(${JSON.stringify(sidecar.entity_id)}, 'sidecar_compatibility') %}{% set installed = ${sidecarUpdate ? `state_attr(${JSON.stringify(sidecarUpdate.entity_id)}, 'installed_version')` : 'none'} %}{{ (v if v else 'Legacy' if c in ['legacy_compatible', 'legacy_incompatible'] else installed if installed else 'Unknown') | e }}` : sidecarUpdate ? `{{ (state_attr(${JSON.stringify(sidecarUpdate.entity_id)}, 'installed_version') or 'Unknown') | e }}` : 'Unknown';
  const [yes, no] = sidecarUpdateAnswers(hass);
  const update = sidecarUpdate ? `{% set u = states(${JSON.stringify(sidecarUpdate.entity_id)}) | lower %}{% set label = ${JSON.stringify(yes)} if u == 'yes' else ${JSON.stringify(no)} if u == 'no' else '—' %}{% set color = '#ffca28' if u == 'yes' else '#4cc653' if u == 'no' else '#a6b0b9' %}<font color="{{ color }}">{{ label | e }}</font>` : '<font color="#a6b0b9">—</font>';
  const status = sidecar || sidecarUpdate ? `<h3>Sidecar</h3><nav>${sidecar ? `<article>${icon('mdi:connection')}<span>Status</span><span>${statusValue(sidecar)}</span></article>` : ''}<article>${icon('mdi:tag-outline')}<span>Sidecar Version</span><span>${version}</span></article><article>${icon('mdi:package-up')}<span>Sidecar Update</span><span>${update}</span></article></nav>` : '';
  return pveMarkdown('Hardware Monitoring', `<p><strong>Node ${text(group.node || group.entry_id)}</strong></p>${status}${sections}`,
    [...(sidecar ? [sidecar] : []), ...(sidecarUpdate ? [sidecarUpdate] : []), ...hardware.map(({ref}) => ref)], 'mdi:chip',
    `section { min-height: 0; } section > p { color: #b7c2cc; margin: 0 0 18px; overflow-wrap: anywhere; }
      section > h3 { color: #fff; font-size: 1.1em; margin: 20px 0 10px; }
      section > nav > article { grid-template-columns: 20px minmax(0, 1fr) minmax(0, 1fr); }
      section > nav > article > span:last-child { text-align: right; font-variant-numeric: tabular-nums; }
      @media (max-width: 600px) { section > nav > article { grid-template-columns: 20px minmax(0, 1fr); }
        section > nav > article > span:last-child { grid-column: 2; text-align: left; } }`);
}

function diskSerial(ref, hass) {
  const attrs = hass.states?.[ref.entity_id]?.attributes || {};
  const serial = [attrs.Serial, attrs['SMART Serial']].find(value =>
    typeof value === 'string' && value.trim() && !['n/a', 'unknown', 'none'].includes(value.trim().toLowerCase()));
  return serial?.trim() || null;
}

function diskSubviewPaths(group, hass) {
  const disks = blockRefs(group, 'diagnostics').filter(({ref}) => ref.metric === 'disks');
  const serials = disks.map(({ref}) => diskSerial(ref, hass));
  const counts = new Map();
  for (const serial of serials) if (serial) counts.set(serial, (counts.get(serial) || 0) + 1);
  const paths = new Map();
  for (const {resource, ref} of disks) {
    const serial = diskSerial(ref, hass);
    const identity = serial && counts.get(serial) === 1 ? `serial-${serial}` : `resource-${resource.resource_id}`;
    paths.set(resource.resource_id, `pve-disk-${encodePathPart(group.entry_id)}-${encodePathPart(identity)}`);
  }
  return paths;
}

function diskDetailCard(group, resource, ref) {
  const id = JSON.stringify(ref.entity_id);
  const attr = key => `state_attr(${id}, ${JSON.stringify(key)})`;
  const present = value => `(${value} is not none and (${value} | string | trim | lower) not in ['', 'n/a', 'unknown', 'unavailable', 'none'])`;
  const fieldAvailable = (value, rule) => rule === 'number' ? `is_number(${value})` : present(value);
  const preferred = (first, second) => `(${attr(first)} if ${present(attr(first))} else ${attr(second)})`;
  const capacity = `(${attr('Capacity')} if ${present(attr('Capacity'))} else (states(${id}) ~ ' ' ~ ${attr('unit_of_measurement')} if is_number(states(${id})) and states(${id}) | float > 0 and ${present(attr('unit_of_measurement'))} else none))`;
  const groups = [
    ['Identification', [
      ['Model', preferred('SMART Model', 'Model')], ['Capacity', capacity],
      ['Serial', preferred('SMART Serial', 'Serial')], ['Firmware', attr('Firmware')],
      ['Type', attr('Type')], ['Device Type', attr('Device Type')],
    ]],
    ['Health', [
      ['Health Status', attr('Health Status')], ['Disk Health', attr('Disk Health')],
      ['Health Score', attr('Health Score')], ['Temperature', attr('Temperature')],
      ['Percentage Used (%)', attr('Percentage Used (%)')],
      ['Available Spare (%)', attr('Available Spare (%)')],
      ['Available Spare Threshold (%)', attr('Available Spare Threshold (%)')],
      ['Critical Warning', attr('Critical Warning')],
    ]],
    ['Activity and lifetime', [
      ['Data Read (TB)', attr('Data Read (TB)')], ['Data Written (TB)', attr('Data Written (TB)')],
      ['Power On Hours', attr('Power On Hours')], ['Power Cycles', attr('Power Cycles'), 'number'],
      ['Controller Busy Time (min)', attr('Controller Busy Time (min)')],
      ['Age', attr('Age')],
    ]],
    ['Other SMART data', [
      ['Media Errors', attr('Media Errors')], ['Reallocated Sectors', attr('Reallocated Sectors')],
      ['Pending Sectors', attr('Pending Sectors')], ['Uncorrectable Errors', attr('Uncorrectable Errors')],
      ['Spin Retry Count', attr('Spin Retry Count')], ['Seek Error Rate', attr('Seek Error Rate')],
      ['Error Log Entries', attr('Error Log Entries')], ['Host Read Commands', attr('Host Read Commands')],
      ['Host Write Commands', attr('Host Write Commands')], ['Data Units Read', attr('Data Units Read')],
      ['Data Units Written', attr('Data Units Written')], ['Warning Temp Time', attr('Warning Temp Time')],
      ['Critical Temp Time', attr('Critical Temp Time')],
    ]],
  ];
  const content = groups.map(([title, fields]) => {
    const rows = fields.map(([label, value, rule]) => `{% set disk_value = ${value} %}{% if ${fieldAvailable('disk_value', rule)} %}<article>${icon('mdi:chevron-right')}<span>${label}</span><span>{{ disk_value | e }}</span></article>{% endif %}`).join('');
    return `{% if ${fields.map(([, value, rule]) => fieldAvailable(value, rule)).join(' or ')} %}<h3>${title}</h3><nav>${rows}</nav>{% endif %}`;
  }).join('');
  const name = diskDisplayName(resource, true);
  return pveMarkdown('SMART', `<p><strong>${text(name)}</strong> · Node ${text(group.node || group.entry_id)}</p>${content}`,
    [ref], 'mdi:harddisk', `section { min-height: 0; } section > p { color: #b7c2cc; margin: 0 0 18px; overflow-wrap: anywhere; }
      section > h3 { color: #fff; font-size: 1.1em; margin: 20px 0 10px; }
      section > nav > article { grid-template-columns: 20px minmax(0, 1fr) minmax(0, 1fr); }
      section > nav > article > span:last-child { text-align: right; font-variant-numeric: tabular-nums; }
      @media (max-width: 600px) { section > nav > article { grid-template-columns: 20px minmax(0, 1fr); }
        section > nav > article > span:last-child { grid-column: 2; text-align: left; } }`);
}

function guestDetailCards(resource, block, layout, opts, hass) {
  const title = kind => hass.localize?.(`ui.panel.config.devices.entities.${kind}`)
    || (hass.language?.startsWith('en') ? {control: 'Controls', sensor: 'Sensors'}
      : {control: 'Controles', sensor: 'Sensores'})[kind];
  const buttons = resource.references.filter(ref => ref.entity_id.startsWith('button.'));
  const cards = resourceCards({...resource, references: resource.references.filter(ref => !ref.entity_id.startsWith('button.'))}, block, layout, opts)
    .map(card => card.type === 'entities' ? styled({...card, title: title('sensor'),
      entities: card.entities.map(row => row.attribute ? row : {...row, name: {type: 'entity'}})}, layout) : card);
  if (opts.show_maintenance_controls && buttons.length) {
    // Native button entity rows retain HA availability and its press control.
    // Confirm both the row action and the native press button.
    cards.unshift(styled({type: 'entities', title: title('control'), show_header_toggle: false,
      entities: buttons.map(ref => {
        const confirmation = {text: `Run ${label(ref)} on ${resource.title}?`};
        return {entity: ref.entity_id, name: {type: 'entity'}, confirmation,
          tap_action: {action: 'perform-action', perform_action: 'button.press',
            target: {entity_id: ref.entity_id}, confirmation},
          hold_action: {action: 'none'}, double_tap_action: {action: 'none'}};
      })}, layout));
  }
  return cards;
}

function pdmBlockRef(group, block, metric) {
  return blockRefs(group, block).find(({ref}) => ref.metric === metric)?.ref;
}
const pdmMapNumber = (ref, key, unit = '', digits = 2) =>
  `{% set data = ${expression(ref)} %}{% set n = data.get(${JSON.stringify(key)}) if data is mapping else none %}{% if is_number(n) %}{{ n | float | round(${digits}) }}${unit}{% else %}—{% endif %}`;
const pdmMapPercent = ref => pdmMapNumber(ref, 'used_percent', ' %');
const pdmMapFill = (ref, key = 'used_percent') =>
  `{% set data = ${expression(ref)} %}{% set n = data.get(${JSON.stringify(key)}) if data is mapping else none %}{{ ([0, [100, n | float] | min] | max) if is_number(n) else 0 }}`;
const PDM_COMPACT_CSS = `section { min-height: 0; }
  section > header { margin-bottom: 12px; }
  dl > div { gap: 8px; padding: 10px 6px; }
  dd { gap: 8px; }
  dd > span { color: #b7c2cc; font-size: .88em; text-align: center; }
  nav > :is(a, article) { min-height: 38px; }`;
function pdmHeader(group) {
  const status = pdmBlockRef(group, 'datacenter_status', 'status');
  const capacity = pdmBlockRef(group, 'capacity', 'capacity');
  const remoteParts = [];
  const remoteRefs = [];
  for (const resource of group.blocks.remotes || []) {
    const remoteStatus = metricRef(resource, 'status');
    const type = remoteStatus
      ? `{% set t = state_attr(${JSON.stringify(remoteStatus.entity_id)}, 'remote_type') %}{{ (t | upper if t else 'Remote') | e }}`
      : 'Remote';
    if (remoteStatus) remoteRefs.push(remoteStatus);
    remoteParts.push(`${text(pdmRemoteTitle(resource))} (${type})`);
  }
  const secondary = remoteParts.length ? remoteParts.join(' + ') : 'No remotes';
  const facts = [
    capacity ? moreInfoRow(capacity, `<div><span>Capacity</span><strong>${percent(capacity)}</strong></div>`) : '',
    status ? moreInfoRow(status, `<div><span>Status</span><strong>${statusValue(status, true)}</strong></div>`) : '',
  ].join('');
  return {...pveMarkdown(null, `<header><div>${logo}${icon('mdi:view-dashboard')}<div><strong>${text(group.title || group.entry_id)} · Proxmox Datacenter Manager</strong><span>${secondary}</span></div></div><aside>${facts}</aside></header>`, [...(status ? [status] : []), ...(capacity ? [capacity] : []), ...remoteRefs], 'mdi:view-dashboard',
    'header > div > div { display: flex; flex-direction: column; gap: 5px; min-width: 0; } header > div > div > span, aside span { color: #b7c2cc; } aside > a { color: inherit; text-decoration: none; cursor: pointer; } aside > a > div { display: flex; flex-direction: column; gap: 6px; border-left: 1px solid #28343b; padding-left: 16px; } aside > a:first-child > div { border-left: 0; padding-left: 0; }'),
    grid_options: {columns: 'full', rows: 'auto'}};
}
function pdmInventoryCount(ref, attribute) {
  return `{% set data = state_attr(${JSON.stringify(ref.entity_id)}, ${JSON.stringify(attribute)}) %}{% set ns = namespace(total=0, known=false) %}{% if data is mapping %}{% for n in data.values() %}{% if is_number(n) %}{% set ns.total = ns.total + n | int %}{% set ns.known = true %}{% endif %}{% endfor %}{% endif %}{{ ns.total if ns.known else '—' }}`;
}
function pdmInventoryCard(group) {
  const ref = pdmBlockRef(group, 'inventory', 'inventory');
  if (!ref) return null;
  const panels = [
    ['mdi:monitor', 'Nodes', `{% set n = ${expression(ref)} %}{{ n | int if is_number(n) else '—' }}`],
    ['mdi:cube-outline', 'VMs', pdmInventoryCount(ref, 'qemu')],
    ['mdi:cube', 'CTs', pdmInventoryCount(ref, 'lxc')],
    ['mdi:database', 'PVE Storage', pdmInventoryCount(ref, 'storages')],
    ['mdi:backup-restore', 'PBS Datastores', pdmInventoryCount(ref, 'pbs_datastores')],
    ['mdi:lan', 'SDN Zones', pdmInventoryCount(ref, 'sdn_zones')],
  ].map(([glyph, title, display]) => `<div><dt>${icon(glyph)}</dt><dd><strong>${display}</strong><span>${title}</span>${miniPanelLink(ref)}</dd></div>`);
  return pveMarkdown('Datacenter Inventory', `<dl>${panels.join('')}</dl>`, [ref], 'mdi:server-network',
    MINI_PANEL_CSS + PDM_COMPACT_CSS + PVE_TOP_CARD_CSS + PVE_CENTERED_TOP_CARD_CSS
    + 'dl { grid-template-columns: repeat(3, minmax(0, 1fr)); } dd strong { font-size: 1.25em; }');
}
function pdmUpdatesCard(group) {
  const ref = pdmBlockRef(group, 'updates', 'updates');
  if (!ref) return null;
  const remotes = `{% set data = state_attr(${JSON.stringify(ref.entity_id)}, 'remotes') %}{% if data is mapping %}{% for remote_name, remote in data | dictsort %}{% set ns = namespace(total=0, known=false) %}{% if remote is mapping and remote.get('nodes') is mapping %}{% for node in remote.get('nodes').values() %}{% if node is mapping and is_number(node.get('number_of_updates')) %}{% set ns.total = ns.total + node.get('number_of_updates') | int %}{% set ns.known = true %}{% endif %}{% endfor %}{% endif %}<article>${icon('mdi:source-branch')}<span><strong>{{ remote_name | e }}</strong>{% if remote is mapping and remote.get('remote_type') %} ({{ remote.get('remote_type') | upper | e }}){% endif %}</span><span>{{ ns.total if ns.known else '—' }}</span></article>{% if remote is mapping and remote.get('nodes') is mapping %}{% for node_name, node in remote.get('nodes') | dictsort %}<article>${icon('mdi:chevron-right')}<span>{{ node_name | e }}</span><span>{% if node is mapping and is_number(node.get('number_of_updates')) %}{{ node.get('number_of_updates') | int }}{% else %}—{% endif %}</span></article>{% endfor %}{% endif %}{% endfor %}{% else %}<article>${icon('mdi:alert-circle-outline')}<span>Update breakdown unavailable</span><span>—</span></article>{% endif %}`;
  const total = `{% set n = ${expression(ref)} %}{% if is_number(n) %}{{ n | int }}{% else %}—{% endif %}`;
  const freshness = `{% set endpoint = state_attr(${JSON.stringify(ref.entity_id)}, 'endpoint_fresh') %}{% set complete = state_attr(${JSON.stringify(ref.entity_id)}, 'snapshot_complete') %}{% set age = state_attr(${JSON.stringify(ref.entity_id)}, 'oldest_refresh_age') %}<font color="{{ '#4cc653' if endpoint and complete else '#ffca28' if complete else '#a6b0b9' }}">{{ 'Endpoint current' if endpoint and complete else 'Last complete snapshot' if complete else 'Unavailable' }}</font>{% if age %} · {{ age | e }}{% endif %}`;
  return pveMarkdown('Datacenter Updates', `<div><strong>${icon('mdi:cog')} ${total}</strong><span>Updates available</span><small>${freshness}</small></div><nav>${remotes}</nav>${miniPanelLink(ref)}`,
    [ref], 'mdi:package-up', PDM_COMPACT_CSS + PVE_TOP_CARD_CSS
    + 'section { position: relative; display: flex; flex-direction: column; } section > div { display: flex; flex-direction: column; align-items: center; flex: none; margin: 2px 0 12px; } section > div strong { font-size: 1.7em; } section > div > span, section > div > small { color: #b7c2cc; text-align: center; } section > nav { flex: 1; min-height: 0; overflow-y: auto; border-top: 1px solid #334149; padding-top: 8px; } nav > article { grid-template-columns: 18px minmax(0, 1fr) auto; border: 0; padding: 2px 0; min-height: 23px; background: transparent; } nav > article > ha-icon { --mdc-icon-size: 15px; } section > a { position: absolute; inset: 0; }');
}
function pdmRemoteTitle(resource) {
  const title = String(resource.title || '').trim();
  return title.startsWith('PDM Remote: ') ? title.slice(12) : title || 'Remote';
}
function pdmFreshness(statusRef, overviewRef) {
  const status = statusRef
    ? `state_attr(${JSON.stringify(statusRef.entity_id)}, 'status_fresh')`
    : 'false';
  const resources = overviewRef
    ? `state_attr(${JSON.stringify(overviewRef.entity_id)}, 'resources_fresh')`
    : 'false';
  return `{% set status_fresh = ${status} %}{% set resources_fresh = ${resources} %}<font color="{{ '#4cc653' if status_fresh and resources_fresh else '#ffca28' }}">{{ 'Fresh' if status_fresh and resources_fresh else 'Partial' }}</font>`;
}
function pdmRemotesCard(group) {
  const rows = [], refs = [];
  for (const resource of group.blocks.remotes || []) {
    const status = resource.references.find(ref => ref.metric === 'status' && !ref.attribute);
    const overview = resource.references.find(ref => ref.metric === 'overview' && !ref.attribute);
    const anchor = status || overview;
    if (!anchor) continue;
    refs.push(...[status, overview].filter(Boolean));
    const type = status
      ? `{% set t = state_attr(${JSON.stringify(status.entity_id)}, 'remote_type') %}{{ (t | upper if t else 'REMOTE') | e }}`
      : 'REMOTE';
    const state = status ? statusValue(status) : '<font color="#a6b0b9">Unknown</font>';
    const count = overview ? value(overview) : '—';
    rows.push(moreInfoRow(anchor, `${icon('mdi:lan-connect')}<span><strong>${text(pdmRemoteTitle(resource))}</strong> · ${type}</span><span>${state} · ${count} resources · ${pdmFreshness(status, overview)}</span>`));
  }
  if (!rows.length) {
    return pveMarkdown('PVE / PBS Remotes', `<nav><article>${icon('mdi:lan-disconnect')}<span>No remotes</span></article></nav>`, [], 'mdi:lan-connect',
      PDM_COMPACT_CSS + PVE_TOP_CARD_CSS + 'section { display: flex; flex-direction: column; } nav { flex: 1; justify-content: center; } nav > article { grid-template-columns: 24px minmax(0, 1fr); }');
  }
  return rowsCard('PVE / PBS Remotes', rows, refs, 'mdi:lan-connect', MORE_INFO_ROW_CSS
    + PDM_COMPACT_CSS + PVE_TOP_CARD_CSS + 'section { display: flex; flex-direction: column; } section > nav { flex: 1; min-height: 0; overflow-y: auto; } nav > a > ha-icon { color: #ef7d00; } nav > a > span:last-child { display: flex; gap: 6px; justify-content: flex-end; flex-wrap: wrap; }');
}
function pdmPlatformCapacityCard(group, prefix, title, glyph) {
  const refs = {
    cpu: pdmBlockRef(group, 'capacity', `${prefix}_cpu_stats`),
    memory: pdmBlockRef(group, 'capacity', `${prefix}_memory_stats`),
    storage: pdmBlockRef(group, 'capacity', `${prefix}_storage_stats`),
  };
  if (!refs.cpu && !refs.memory && !refs.storage) return null;
  const selected = Object.values(refs).filter(Boolean), panels = [], css = [];
  if (refs.cpu) {
    const details = `${pdmMapNumber(refs.cpu, 'used_threads')} / ${pdmMapNumber(refs.cpu, 'max_threads')} threads`;
    const allocated = prefix === 'pve' ? `<span>${pdmMapNumber(refs.cpu, 'allocated_cores')} allocated cores</span>` : '';
    panels.push(`<div><dt>CPU</dt><dd><figure><strong>${pdmMapPercent(refs.cpu)}</strong></figure><span>${details}</span>${allocated}${miniPanelLink(refs.cpu)}</dd></div>`);
    css.push(`dl > div:nth-child(${panels.length}) figure { --fill: ${pdmMapFill(refs.cpu)}deg; }`);
  }
  for (const [key, label] of [['memory', 'Memory'], ['storage', 'Storage']]) {
    const ref = refs[key];
    if (!ref) continue;
    panels.push(`<div><dt>${label}</dt><dd><figure><strong>${pdmMapPercent(ref)}</strong></figure><span>${pdmMapNumber(ref, 'used_gib')} / ${pdmMapNumber(ref, 'total_gib')} GiB</span>${miniPanelLink(ref)}</dd></div>`);
    css.push(`dl > div:nth-child(${panels.length}) figure { --fill: ${pdmMapFill(ref)}deg; }`);
  }
  const card = pveMarkdown(title, `<dl>${panels.join('')}</dl>`, selected, glyph,
    MINI_PANEL_CSS + PDM_COMPACT_CSS + PVE_TOP_CARD_CSS + PVE_CENTERED_TOP_CARD_CSS
    + 'dl { grid-template-columns: repeat(3, minmax(0, 1fr)); } figure { max-width: 112px; } @media (max-width: 600px) { dl { grid-template-columns: 1fr; } }' + css.join(''));
  const available = selected.map(ref => `{% set item = ${expression(ref)} %}{% if item is mapping and item | length > 0 %}{% set ns.visible = true %}{% endif %}`).join('');
  card.card_mod.style['.'] += `{% set ns = namespace(visible=false) %}${available} ha-card { display: {{ 'block' if ns.visible else 'none' }}; }`;
  return card;
}
function pdmStorageCard(group) {
  const rows = [], refs = [], css = [];
  for (const [prefix, title] of [['pve', 'PVE Storage'], ['pbs', 'PBS Storage']]) {
    const ref = pdmBlockRef(group, 'capacity', `${prefix}_storage_stats`);
    if (!ref) continue;
    refs.push(ref);
    const row = moreInfoRow(ref, `${icon('mdi:harddisk')}<span><strong>${title}</strong><small>${pdmMapNumber(ref, 'used_gib')} / ${pdmMapNumber(ref, 'total_gib')} GiB</small></span><u></u><span>${pdmMapPercent(ref)}</span>`);
    rows.push(`{% set storage = ${expression(ref)} %}{% if storage is mapping and storage | length > 0 %}${row}{% endif %}`);
    css.push(`nav > a:nth-child(${rows.length}) > u { --usage: ${pdmMapFill(ref)}%; }`);
  }
  return rows.length ? rowsCard('Storage', rows, refs, 'mdi:database', MORE_INFO_ROW_CSS + PDM_COMPACT_CSS + PVE_TOP_CARD_CSS
    + 'section { display: flex; flex-direction: column; } section > nav { flex: 1; justify-content: center; } nav > a { grid-template-columns: 24px minmax(100px, .65fr) minmax(80px, 1fr) auto; } nav > a > span:first-of-type { display: grid; gap: 2px; } nav small { color: #b7c2cc; } nav u { height: 10px; border-radius: 6px; background: #243037; overflow: hidden; } nav u::before { content: ""; display: block; width: var(--usage, 0%); height: 100%; background: #4193ef; } @media (max-width: 600px) { nav > a { grid-template-columns: 20px minmax(0, 1fr) auto; } nav > a > u { display: none; } }' + css.join('')) : null;
}
function buildPdmSections(group) {
  const sections = [{type: 'grid', column_span: 3, cards: [pdmHeader(group)]}];
  for (const card of [
    pdmPlatformCapacityCard(group, 'pve', 'Virtual Environment (PVE)', 'mdi:monitor'),
    pdmPlatformCapacityCard(group, 'pbs', 'Backup Server (PBS)', 'mdi:server'),
    pdmUpdatesCard(group),
    pdmInventoryCard(group),
    pdmStorageCard(group),
    pdmRemotesCard(group),
  ]) {
    if (card) sections.push({type: 'grid', cards: [card]});
  }
  return sections;
}

// PBS uses the shared presentation helpers, but only PBS model metrics.
const PBS_ROW_CSS = MORE_INFO_ROW_CSS + 'nav > a > ha-icon { color: #ef7d00; } h3 { font: inherit; color: #b7c2cc; margin: 16px 0 8px; overflow-wrap: anywhere; }';
function buildPbsHeader(group) {
  const refs = [...blockRefs(group, 'header'), ...blockRefs(group, 'server_health')].map(item => item.ref);
  const selected = [], facts = [];
  for (const [metric, title] of [['version', 'Version'], ['release', 'Release'], ['auth_status', 'Auth']]) {
    const ref = refs.find(item => item.metric === metric);
    if (!ref) continue;
    selected.push(ref);
    facts.push(`<div><span>${title}</span><strong>${value(ref)}</strong></div>`);
  }
  return {...pveMarkdown(null, `<header><div>${logo}${icon('mdi:backup-restore')}<strong>${text(group.server_id)} · Proxmox Backup Server</strong></div><aside>${facts.join('')}</aside></header>`, selected),
    grid_options: {columns: 'full', rows: 'auto'}};
}
function pbsMetricCard(group, block, title, glyph, fields, extra = []) {
  const resources = [...(group.blocks[block] || []), ...extra], selected = [], parts = [];
  for (const resource of resources) {
    const rows = [];
    for (const [metric, name, rowIcon] of fields) {
      for (const ref of resource.references.filter(ref => ref.metric === metric && !ref.entity_id.startsWith('button.'))) {
        selected.push(ref);
        rows.push(moreInfoRow(ref, `${icon(rowIcon || glyph)}<span>${name}</span><span>${withUnit(ref)}</span>`));
      }
    }
    if (rows.length) parts.push(`${resource.kind === 'datastore' ? `<h3>${text(resource.title)}</h3>` : ''}<nav>${rows.join('')}</nav>`);
  }
  return parts.length ? pveMarkdown(title, parts.join(''), selected, glyph, PBS_ROW_CSS) : null;
}
function buildPbsActions(group, opts) {
  if (!opts.show_maintenance_controls) return null;
  const entities = [];
  for (const resource of group.blocks.maintenance || []) {
    const buttons = resource.references.filter(ref => ref.entity_id.startsWith('button.'));
    if (!buttons.length) continue;
    entities.push({type: 'section', label: resource.title});
    for (const ref of buttons) {
      const confirmation = {text: `Run ${label(ref)} on ${resource.title}?`};
      entities.push({entity: ref.entity_id, name: {type: 'entity'}, confirmation,
        tap_action: {action: 'perform-action', perform_action: 'button.press', target: {entity_id: ref.entity_id}, confirmation},
        hold_action: {action: 'none'}, double_tap_action: {action: 'none'}});
    }
  }
  return entities.length ? {type: 'entities', title: 'Actions', show_header_toggle: false, entities,
    card_mod: {style: themeCss(PVE_CSS) + lightCardCss(false)
      + 'ha-card { --card-mod-icon-color: var(--pes-color-ef7d00, #ef7d00); }'}} : null;
}
function buildPbsSections(group, opts) {
  const sections = [{type: 'grid', column_span: 3, cards: [buildPbsHeader(group)]}];
  const cards = [
    pbsMetricCard(group, 'server_health', 'Server Health', 'mdi:pulse',
      [['cpu_usage', 'CPU'], ['ram_usage', 'RAM'], ['ram_used', 'RAM Used'], ['ram_total', 'RAM Total'], ['ram_free', 'RAM Free']]),
    pbsMetricCard(group, 'datastores', 'Datastore', 'mdi:database',
      [['datastore_usage', 'Usage'], ['datastore_total', 'Total'], ['datastore_used', 'Used'], ['datastore_free', 'Free'], ['dedup', 'Dedup']]),
    pbsMetricCard(group, 'backups', 'Backup Info', 'mdi:backup-restore',
      [['backups_summary', 'Backups'], ['backup_errors', 'Errors'], ['last_backup_time', 'Last Backup'], ['last_backup_size', 'Last Size'], ['last_backup_status', 'Status']]),
    pbsMetricCard(group, 'maintenance', 'Maintenance', 'mdi:tools',
      [['gc_status', 'GC'], ['prune_status', 'Prune'], ['verify_status', 'Verify'], ['last_action', 'Last Action']],
      (group.blocks.tasks || []).filter(resource => resource.kind === 'datastore')),
    pbsMetricCard(group, 'tasks', 'Last Task', 'mdi:format-list-bulleted',
      [['last_task', 'Task'], ['last_task_type', 'Type'], ['last_task_status', 'Status'], ['last_task_duration', 'Duration'], ['last_task_message', 'Message']]),
    buildPbsActions(group, opts),
  ];
  for (const card of cards) if (card) sections.push({type: 'grid', cards: [card]});
  return sections;
}

function clusterRef(group, block, metric) {
  return blockRefs(group, block).find(({ref}) => ref.metric === metric && !ref.job_id)?.ref;
}
function buildClusterHeader(group) {
  const ref = clusterRef(group, 'header', 'status');
  const status = ref ? moreInfoRow(ref, `<div><span>Status</span><strong>${value(ref)}</strong></div>`) : '';
  return {...pveMarkdown(null, `<header><div>${logo}${icon('mdi:server-network')}<strong>${text(group.cluster_id)} · Proxmox Cluster</strong></div><aside>${status}</aside></header>`, ref ? [ref] : [], 'mdi:server-network',
    'aside > a { color: inherit; text-decoration: none; cursor: pointer; } aside > a > div { display: flex; flex-direction: column; gap: 6px; } aside span { color: #b7c2cc; }'),
    grid_options: {columns: 'full', rows: 'auto'}};
}
function clusterMetricCard(group, title, glyph, fields, detailRows = [], detailRefs = []) {
  const rows = [], refs = [];
  for (const [block, metric, name, rowIcon] of fields) {
    const ref = clusterRef(group, block, metric);
    if (!ref || refs.some(item => item.entity_id === ref.entity_id)) continue;
    refs.push(ref);
    rows.push(moreInfoRow(ref, `${icon(rowIcon || glyph)}<span>${name}</span><span>${withUnit(ref)}</span>`));
  }
  return rowsCard(title, [...rows, ...detailRows], [...refs, ...detailRefs], glyph,
    MORE_INFO_ROW_CSS + 'nav > a > ha-icon { color: #ef7d00; }');
}
function clusterSyncTime(ref, hass) {
  const state = hass.states?.[ref.entity_id];
  const raw = ref.attribute ? state?.attributes?.[ref.attribute] : state?.state;
  // Replication sync sensors expose timestamp states. Reject missing/invalid
  // values; never turn a numeric sensor value into an epoch date.
  if (typeof raw !== 'string' || !raw.includes('T')) return value(ref);
  const date = new Date(raw);
  if (!Number.isFinite(date.getTime())) return value(ref);
  try {
    const zone = hass.locale?.time_zone === 'local' ? undefined : hass.config?.time_zone;
    const formatted = new Intl.DateTimeFormat(hass.locale?.language || hass.language || undefined,
      {dateStyle: 'short', timeStyle: 'short', ...(zone ? {timeZone: zone} : {})}).format(date);
    return text(formatted);
  } catch { return value(ref); }
}
function buildClusterReplication(group, hass) {
  const details = blockRefs(group, 'replication').filter(({ref}) => ref.job_id
    && ['duration', 'last_sync', 'next_sync'].includes(ref.metric));
  const jobs = clusterRef(group, 'replication', 'jobs');
  const state = jobs && hass.states?.[jobs.entity_id];
  const count = jobs?.attribute ? state?.attributes?.[jobs.attribute] : state?.state;
  const positive = (typeof count === 'string' && count.trim() !== '' || typeof count === 'number')
    && Number.isFinite(Number(count)) && Number(count) > 0;
  if (!positive && !details.length) return null;
  const rows = details.map(({resource, ref}) => {
    const knownGuest = ['ct', 'vm'].includes(resource.kind) && resource.guest_id != null;
    let context = knownGuest ? `${resource.kind === 'ct' ? 'CT' : 'VM'} ${resource.guest_id}` : `Job ${ref.job_id}`;
    const jobs = new Set(details.filter(item => item.resource.resource_id === resource.resource_id).map(item => item.ref.job_id));
    if (knownGuest && jobs.size > 1) context += ` · ${ref.job_id}`;
    const metric = {duration: 'Duration', last_sync: 'Last sync', next_sync: 'Next sync'}[ref.metric];
    return moreInfoRow(ref, `${icon('mdi:content-copy')}<span>${text(`${context} · ${metric}`)}</span><span>${ref.metric === 'duration' ? withUnit(ref) : clusterSyncTime(ref, hass)}</span>`);
  });
  return clusterMetricCard(group, 'Replication', 'mdi:content-copy',
    [['replication', 'jobs', 'Jobs'], ['replication', 'status', 'Status']], rows, details.map(item => item.ref));
}
function buildClusterSections(group, hass) {
  const sections = [{type: 'grid', column_span: 3, cards: [buildClusterHeader(group)]}];
  const cards = [
    clusterMetricCard(group, 'Cluster Health', 'mdi:heart-pulse', [
      ['cluster_health', 'cpu_usage', 'CPU', 'mdi:cpu-64-bit'], ['cluster_health', 'ram_usage', 'RAM', 'mdi:memory'],
      ['tasks', 'failed_tasks', 'Failed Tasks', 'mdi:alert-circle']]),
    clusterMetricCard(group, 'Resources', 'mdi:server', [
      ['nodes', 'nodes_online', 'Nodes'], ['guests', 'cts_running', 'CTs', 'mdi:chip'], ['guests', 'vms_running', 'VMs', 'mdi:monitor']]),
    clusterMetricCard(group, 'System', 'mdi:cog-outline', [
      ['storage', 'storage_usage', 'Storage', 'mdi:database'], ['diagnostics', 'firewall', 'Firewall', 'mdi:shield']]),
    clusterMetricCard(group, 'Backup Health', 'mdi:backup-restore', [
      ['backup_health', 'backup_jobs', 'Jobs'], ['backup_health', 'backup_age', 'Age', 'mdi:clock-outline'], ['backup_health', 'backup_health', 'Health']]),
    buildClusterReplication(group, hass),
  ];
  for (const card of cards) if (card) sections.push({type: 'grid', cards: [card]});
  return sections;
}

export function generateDashboard(payload, config = {}, basePath = null, hass = {}) {
  if (payload.schema_version !== 1) throw new Error("Unsupported Proxmox dashboard schema");
  const opts = options(config);
  const views = [];
  const subviews = new Map();
  for (const family of FAMILIES) {
    if (!opts.dashboards.includes(family) || !payload.available_dashboard_types.includes(family)) continue;
    const layout = payload.layouts[family];
    const model = payload.models[family];
    if (!layout || !model) continue;
    const groups = family === "pve" ? [...model.groups].sort((a, b) =>
      (a.node || a.entry_id || "").localeCompare(b.node || b.entry_id || "", undefined,
        {numeric: true, sensitivity: "base"})) : model.groups;
    for (const group of groups) {
      if (family === 'pdm') {
        views.push(darkView({title: group.title || TITLES[family], path: `pdm-${encodePathPart(group.entry_id)}`,
          icon: ICONS[family], type: "sections", max_columns: 3, sections: buildPdmSections(group)}));
        continue;
      }
      if (family === 'pbs') {
        const sections = buildPbsSections(group, opts);
        views.push(darkView({title: group.server_id || TITLES[family], path: `pbs-${encodePathPart(group.entry_id)}`,
          icon: ICONS[family], type: "sections", max_columns: 3, sections}));
        continue;
      }
      if (family === 'cluster') {
        const sections = buildClusterSections(group, hass);
        views.push(darkView({title: group.cluster_id || TITLES[family], path: `cluster-${encodePathPart(group.entry_id)}`,
          icon: ICONS[family], type: "sections", max_columns: 3, sections}));
        continue;
      }
      const sections = [];
      const mainPath = nodeViewPath(group);
      const groupTitle = group.node || group.server_id || group.cluster_id || group.entry_id;
      for (const block of layout.blocks) {
        // Only detail subviews use the layout renderer for PVE. Its main view
        // is composed independently below, never from the generic header.
        if (family === "pve" && !["guests", "storage"].includes(block.id)) continue;
        if (block.id === "diagnostics" && !opts.show_diagnostics) continue;
        const cards = (group.blocks[block.id] || []).flatMap(resource => {
          if (family !== "pve" || !["guests", "storage"].includes(block.id)) {
            return resourceCards(resource, block, layout, opts);
          }
          if (!resource.references.length) return [];
          if (!basePath) throw new Error("Open this strategy in its Lovelace dashboard to resolve subview navigation");
          const path = resourceSubviewPath(resource);
          const detailCards = block.id === 'guests' ? guestDetailCards(resource, block, layout, opts, hass)
            : resourceCards(resource, block, layout, opts);
          const sections = [{type: "grid", cards: [styled({type: "heading", heading: resourceTitle(resource),
            heading_style: "title", icon: block.icon}, layout, "header_card"), ...detailCards]}];
          if (block.id === "guests") {
            const related = (group.blocks.replication || []).filter(item => item.resource_id === resource.resource_id);
            const replicationBlock = layout.blocks.find(item => item.id === "replication");
            if (related.length && replicationBlock) {
              const replicationCards = related.flatMap(item => resourceCards(item, replicationBlock, layout, opts));
              if (replicationCards.length) sections.push({type: "grid", cards: [
                styled({type: "heading", heading: replicationBlock.title, icon: replicationBlock.icon,
                  heading_style: "title"}, layout, "header_card"), ...replicationCards]});
            }
          }
          subviews.set(path, darkView({title: resourceTitle(resource), path, type: "sections", subview: true,
            back_path: `${basePath}/${mainPath}`, max_columns: 3, sections}));
          return [];
        });
        if (!cards.length) continue;
        sections.push({type: "grid", cards: [
          styled({type: "heading", heading: `${groupTitle} · ${block.title}`, icon: block.icon,
            heading_style: "title"}, layout, "header_card"), ...cards]});
      }
      if (family === "pve") {
        const diskPaths = opts.show_diagnostics ? diskSubviewPaths(group, hass) : new Map();
        const sidecar = opts.show_diagnostics && blockRefs(group, 'diagnostics').some(({ref}) => ['sidecar', 'sidecar_update'].includes(ref.metric));
        const sidecarPath = sidecar ? sidecarSubviewPath(group) : null;
        if ((diskPaths.size || sidecarPath) && !basePath) throw new Error("Open this strategy in its Lovelace dashboard to resolve subview navigation");
        if (sidecarPath) subviews.set(sidecarPath, darkView({title: `${group.node || group.entry_id} · Hardware Monitoring`,
          path: sidecarPath, type: 'sections', subview: true, back_path: `${basePath}/${mainPath}`, max_columns: 3,
          sections: [{type: 'grid', cards: [sidecarDetailCard(group, hass)]}]}));
        for (const {resource, ref} of blockRefs(group, 'diagnostics')) {
          if (ref.metric !== 'disks') continue;
          const path = diskPaths.get(resource.resource_id);
          if (!path || subviews.has(path)) continue;
          subviews.set(path, darkView({title: diskDisplayName(resource, true),
            path, type: 'sections', subview: true, back_path: `${basePath}/${mainPath}`, max_columns: 3,
            sections: [{type: 'grid', cards: [diskDetailCard(group, resource, ref)]}]}));
        }
        views.push(buildPveNodeView(group, opts, basePath, diskPaths, sidecarPath, hass));
      }
    }
  }
  // A valid native empty view provides feedback without inventing resource data.
  if (!views.length) views.push(darkView({title: "Proxmox", path: "proxmox", type: "sections", sections: [
    {type: "grid", cards: [{type: "markdown", content: "No representable Proxmox resources for the selected families."}]}]}));
  return {title: "Proxmox Extended Sensors", views: [...views, ...subviews.values()]};
}

export class ProxmoxDashboardStrategy extends HTMLElement {
  static noEditor = true;
  static getCreateSuggestions(_hass) { return {title: "Proxmox Extended Sensors", icon: "mdi:server"}; }
  static async generate(config, hass) {
    options(config); // Reject invalid configuration before requesting a snapshot.
    watchTheme(hass);
    const payload = await hass.callWS({type: "proxmox_sensors/dashboard_models"});
    return generateDashboard(payload, config, dashboardBasePath(window.location?.pathname || "", hass.panels), hass);
  }
}

const elementName = "ll-strategy-dashboard-proxmox-sensors";
if (!customElements.get(elementName)) customElements.define(elementName, ProxmoxDashboardStrategy);
window.customStrategies = window.customStrategies || [];
if (!window.customStrategies.some(item => item.type === TYPE && item.strategyType === "dashboard")) {
  window.customStrategies.push({type: TYPE, strategyType: "dashboard", name: "Proxmox Extended Sensors",
    description: "Generated PDM, PVE, PBS and Cluster dashboards from your configured Proxmox resources.",
    documentationURL: "https://github.com/Javisen/proxmox_sensors"});
}
watchTheme();
