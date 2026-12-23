// Turns eda.pcb_Drc.getCurrentRuleConfiguration() into plain numbers in mil.
const MIL = { mm: 1 / 0.0254, mil: 1, inch: 1000 };
const TYPES = { track: 'Track', pad: 'SMD Pad', thpad: 'TH Pad', via: 'Via', fill: 'Fill Region/Teardrop', pour: 'Copper/Plane Zone', outline: 'Board Outline', hole: 'Hole' };
const FALLBACK = { track: 6, pad: 6, thpad: 6, via: 6, fill: 6, pour: 10, outline: 11.81, hole: 7.874 };

const pick = (group) => { const v = Object.values(group || {}).filter((x) => x && typeof x === 'object'); return v.find((x) => x.isSetDefault) || v[0]; };

// raw: the editor's object ({name?, config}) | returns numbers in mil plus `warnings` for anything that could not be read.
export function normalizeRules(raw, netRules) {
  const cfg = (raw && raw.config) || raw || {}; const warnings = [];
  const out = { clearance: {}, holeToHole: 11.811, track: { min: 5, def: 10 }, via: { minD: 17.717, minH: 11.811, defD: 24.016, defH: 12.008 }, warnings };
  const sp = pick((cfg.Spacing || {})['Safe Spacing']);
  if (sp && sp.tables) {
    const u = MIL[sp.unit] || MIL.mm; const table = Object.values(sp.tables)[0];
    if (Object.keys(sp.tables).length > 1) warnings.push('clearance differs per layer: the first table is used for all layers');
    const col = sp.column || []; const row = sp.row || [];
    for (const [a, an] of Object.entries(TYPES)) for (const [b, bn] of Object.entries(TYPES)) {
      const ri = row.indexOf(an); const ci = col.indexOf(bn); const rj = row.indexOf(bn); const cj = col.indexOf(an);
      const v = table.content[ri] && table.content[ri][ci] !== undefined ? table.content[ri][ci] : table.content[rj] && table.content[rj][cj];
      if (Number.isFinite(v)) out.clearance[a + '|' + b] = v * u;
    }
  } else warnings.push('no Safe Spacing table: 6 mil fallbacks are used');
  const oth = pick((cfg.Spacing || {})['Other Spacing']);
  if (oth && oth.form && oth.form.hole2Hole > 0) out.holeToHole = oth.form.hole2Hole * (MIL[oth.unit] || MIL.mm); else warnings.push('hole-to-hole rule not found: 11.8 mil used');
  const tr = pick((cfg.Physics || {}).Track); const td = tr && tr.form && Object.values(tr.form.data || {})[0];
  if (td) { const u = MIL[tr.unit] || MIL.mm; out.track = { min: td.minValue * u, def: td.defaultValue * u, max: td.maxValue * u }; } else warnings.push('track width rule not found');
  const vs = pick((cfg.Physics || {})['Via Size']); const f = vs && vs.form;
  if (f) { const u = MIL[vs.unit] || MIL.mm; out.via = { minD: f.viaOuterdiameterMin * u, minH: f.viaInnerdiameterMin * u, defD: f.viaOuterdiameterDefault * u, defH: f.viaInnerdiameterDefault * u }; } else warnings.push('via size rule not found');
  // Nets that point to another rule than "default" are not modelled: say so instead of guessing.
  const special = new Set();
  const walk = (n) => { if (!n) return; for (const k of ['Safe Spacing', 'Track', 'Via Size']) if (n[k] && n[k] !== 'default') special.add(n.name); (n.sub || []).forEach(walk); };
  (Array.isArray(netRules) ? netRules : []).forEach(walk);
  if (special.size) warnings.push('own rules on ' + [...special].slice(0, 8).join(', ') + ': the board default is used for them, check with the editor DRC');
  out.special = [...special];
  return out;
}
export function clearance(rules, a, b) {
  const v = rules.clearance[a + '|' + b]; if (v !== undefined) return v;
  return Math.max(FALLBACK[a] || 6, FALLBACK[b] || 6);
}
// Rules for engineConfig.rules of the ULTRA_FAST autorouter. It has one clearance and one via for the whole run.
export const maxClearance = (rules) => Math.max(rules.holeToHole, ...Object.values(FALLBACK), ...Object.values(rules.clearance).filter(Number.isFinite));
export function engineRules(rules, { via = 'default' } = {}) {
  const r = (n) => Math.round(n * 1000) / 1000;
  return {
    clearance: r(clearance(rules, 'track', 'track')), padClearance: r(Math.max(clearance(rules, 'track', 'pad'), clearance(rules, 'track', 'via'))),
    edge: r(clearance(rules, 'track', 'outline')), holeToHole: r(rules.holeToHole), width: r(Math.max(rules.track.min, Math.min(rules.track.def, 10))),
    via: via === 'min' ? { d: r(rules.via.minD), h: r(rules.via.minH) } : { d: r(rules.via.defD), h: r(rules.via.defH) },
  };
}
