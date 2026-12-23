// Stateful stand-in for the parts of `eda` that the board tools use. It copies three live habits of EasyEDA Pro 4.1.128:
// a track that ends on another one splits it on screen, that split is lost on save + reopen, and ids change with it.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
const SN = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', 'scripts', 'snippets');
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
const obj = (o) => new Proxy({}, { get: (_, k) => (typeof k === 'string' && k.startsWith('getState_') ? () => o[k.slice(9)] : undefined) });

export const RULES = { config: {
  Spacing: { 'Safe Spacing': { a: { unit: 'mil', isSetDefault: true, column: ['Track', 'SMD Pad', 'TH Pad', 'Via', 'Fill Region/Teardrop', 'Copper/Plane Zone', 'Board Outline'], row: ['Track', 'SMD Pad', 'TH Pad', 'Via', 'Fill Region/Teardrop', 'Copper/Plane Zone', 'Board Outline', 'Hole'], tables: { 1: { content: [[4], [6, 6], [6, 6, 6], [6, 6, 6, 6], [6, 6, 6, 6, 6], [10, 10, 10, 10, 10, 10], [12, 12, 12, 12, 12, 10, 12], [8, 8, 8, 8, 8, 10, 8]] } } } }, 'Other Spacing': { o: { unit: 'mil', isSetDefault: true, form: { hole2Hole: 12 } } } },
  Physics: { Track: { a: { unit: 'mil', isSetDefault: true, form: { data: { 1: { minValue: 5, defaultValue: 10, maxValue: 100 } } } } }, 'Via Size': { v: { unit: 'mil', isSetDefault: true, form: { viaOuterdiameterMin: 18, viaOuterdiameterDefault: 24, viaInnerdiameterMin: 12, viaInnerdiameterDefault: 12 } } } },
} };
const R = (w, h) => ['RECT', w, h, 0];
// Two parts joined by net A on the top; a fence of net F tracks closes the way unless a via is used.
export function demoBoard() {
  return { uuid: 'pcb', name: 'PCB1', layers: [1, 2], lines: [['f1', 'F', 1, 8, 0, -310, 0, 310], ['a1', 'A', 1, 8, -200, 0, -60, 0]], vias: [['v1', 'A', -60, 0, 8, 16]],
    comps: [
      { ref: 'U1', id: 'comp000000000001', layer: 1, x: -200, y: 0, rot: 0, pads: [['p1', '1', 'A', 1, -200, 0, 0, R(30, 30), null], ['p2', '2', 'B', 1, -200, 100, 0, R(30, 30), null]] },
      { ref: 'U2', id: 'comp000000000002', layer: 1, x: 200, y: 0, rot: 0, pads: [['p1', '1', 'A', 1, 200, 0, 0, R(30, 30), null], ['p2', '2', 'B', 1, 200, 100, 0, R(30, 30), null]] },
      { ref: 'J1', id: 'comp000000000003', layer: 1, x: 0, y: 320, rot: 0, pads: [['p1', '1', 'F', 1, 0, 320, 0, R(30, 30), null]] }, { ref: 'J2', id: 'comp000000000004', layer: 1, x: 0, y: -320, rot: 0, pads: [['p1', '1', 'F', 1, 0, -320, 0, R(30, 30), null]] },
    ], outline: ['R', -500, 500, 1000, 1000, 0, 0], pours: [], regions: [] };
}
export class FakeEditor {
  constructor(b = demoBoard()) { this.b = structuredClone(b); this.persisted = structuredClone(b); this.n = 0; this.failCreateAt = -1; this.creates = 0; this.drc = null; this.saved = 0; this.eda = this.api(); }
  // A second board; swap() is the user clicking its tab.
  addOther(b) { this.other = structuredClone(b); this.otherP = structuredClone(b); }
  swap() { [this.b, this.other] = [this.other, this.b]; [this.persisted, this.otherP] = [this.otherP, this.persisted]; }
  id() { return 'gen' + String(++this.n).padStart(13, '0'); }
  api() {
    const E = this; const line = (l) => l && obj({ PrimitiveId: l[0], Net: l[1], Layer: l[2], LineWidth: l[3], StartX: l[4], StartY: l[5], EndX: l[6], EndY: l[7], PrimitiveLock: !!l[8] }); const via = (v) => v && obj({ PrimitiveId: v[0], Net: v[1], X: v[2], Y: v[3], HoleDiameter: v[4], Diameter: v[5], ViaType: v[6] || 0, PrimitiveLock: !!v[7] }); const comp = (c) => c && obj({ PrimitiveId: c.id, Designator: c.ref, Layer: c.layer, X: c.x, Y: c.y, Rotation: c.rot, PrimitiveLock: !!c.locked, ManufacturerId: c.part }); const poly = (src) => ({ getSource: () => src });
    const rm = (k, ids) => { const s = new Set([].concat(ids)); for (const b of [E.b, E.persisted]) b[k] = b[k].filter((x) => !s.has(x[0])); return true; }; const boom = () => { if (E.creates++ === E.failCreateAt) throw new Error('create failed!'); };
    return {
      sys_Timer: { setTimeoutTimer: (_, ms, f) => setTimeout(f, 0) }, sys_FileManager: { getDocumentSource: async () => (E.source ? E.source() : ''), setDocumentSource: async (t) => (E.setSource ? E.setSource(t) : false) },
      dmt_Project: { waitForReady: async () => true }, dmt_Pcb: { getAllPcbsInfo: async () => [{ uuid: E.b.uuid, name: E.b.name }, ...(E.other ? [{ uuid: E.other.uuid, name: E.other.name }] : [])] },
      dmt_EditorControl: { openDocument: async (u) => { if (E.other && u === E.other.uuid) E.swap(); if (E.closed) { E.b = structuredClone(E.persisted); E.closed = false; } return 'tab'; }, waitForDocumentReady: async () => true, activateDocument: async () => true, closeDocument: async () => { E.closed = true; return true; } }, dmt_SelectControl: { getCurrentDocumentInfo: async () => ({ uuid: E.b.uuid, tabId: 'tab' }) },
      pcb_Layer: { getAllLayers: async () => E.b.layers.map((id) => ({ id, type: 'SIGNAL', layerStatus: 1 })) },
      pcb_PrimitiveLine: {
        getAll: async () => E.b.lines.map(line), delete: async (ids) => rm('lines', ids),
        create: async (net, layer, x1, y1, x2, y2, w) => {
          boom(); const l = [E.id(), net, layer, w, x1, y1, x2, y2]; E.persisted.lines.push(l.slice());
          for (const [px, py] of [[x1, y1], [x2, y2]]) for (const t of E.b.lines.slice()) { if (t[1] !== net || t[2] !== layer) continue; const dx = t[6] - t[4]; const dy = t[7] - t[5]; const L = dx * dx + dy * dy; const u = ((px - t[4]) * dx + (py - t[5]) * dy) / L; if (u > 0.01 && u < 0.99 && Math.hypot(px - t[4] - u * dx, py - t[5] - u * dy) < 0.05) { E.b.lines.splice(E.b.lines.indexOf(t), 1, [E.id(), net, layer, t[3], t[4], t[5], px, py], [E.id(), net, layer, t[3], px, py, t[6], t[7]]); } }
          E.b.lines.push(l); return line(l);
        },
      },
      pcb_PrimitiveVia: { getAll: async () => E.b.vias.map(via), delete: async (ids) => rm('vias', ids), create: async (net, x, y, h, d, t) => { boom(); const v = [E.id(), net, x, y, h, d, t || 0]; E.b.vias.push(v); E.persisted.vias.push(v.slice()); return via(v); } },
      pcb_PrimitiveComponent: {
        getAll: async () => E.b.comps.map(comp), getAllPinsByPrimitiveId: async (id) => E.b.comps.find((c) => c.id === id).pads.map((p) => obj({ PrimitiveId: p[0], PadNumber: p[1], Net: p[2], Layer: p[3], X: p[4], Y: p[5], Rotation: p[6], Pad: p[7], Hole: p[8] })),
        modify: async (id, m) => { for (const b of [E.b, E.persisted]) { const c = b.comps.find((k) => k.id === id); const a = ((m.rotation ?? c.rot) - c.rot) * Math.PI / 180; const nx = m.x ?? c.x; const ny = m.y ?? c.y; for (const p of c.pads) { const x = p[4] - c.x; const y = p[5] - c.y; p[4] = nx + x * Math.cos(a) - y * Math.sin(a); p[5] = ny + x * Math.sin(a) + y * Math.cos(a); p[6] += (m.rotation ?? c.rot) - c.rot; } c.x = nx; c.y = ny; c.rot = m.rotation ?? c.rot; } return comp(E.b.comps.find((k) => k.id === id)); },
      },
      pcb_PrimitivePad: { getAll: async () => [] }, pcb_PrimitiveArc: { getAll: async () => [] }, pcb_PrimitivePolyline: { getAll: async () => [Object.assign(Object.create({ getState_Polygon: () => poly(E.b.outline) }), { getState_Layer: () => 11 }), ...(E.b.polylines || []).map((q) => obj({ PrimitiveId: q[0], Net: q[1], Layer: q[2], LineWidth: q[3], Polygon: poly(q[4]) }))] },
      pcb_PrimitivePour: { getAll: async () => E.b.pours.map((p) => obj({ Net: p[0], Layer: p[1] })), rebuildAllCopperRegions: async () => [] }, pcb_PrimitiveRegion: { getAll: async () => (E.b.regions || []).map((r) => obj({ Layer: r[0], RuleType: r[1], ComplexPolygon: poly(r[2]) })) }, pcb_Primitive: { findPrimitives: async () => ({ items: [] }) },
      pcb_Drc: { getCurrentRuleConfiguration: async () => RULES, getNetRules: async () => [], getCurrentRuleConfigurationName: async () => 'demo', checkDetailed: async () => (E.drc ? E.drc(E) : { state: 'passed', totalCount: 0, violations: [] }) },
      pcb_Document: { beginCommandGroup: async () => ({ groupId: 'g' }), commitCommandGroup: async () => true, startCalculatingRatline: async () => true, getRatlines: async () => ({ total: 0, items: [] }), save: async () => { E.saved++; return true; } },
    };
  }
  async run(name, args) { const code = fs.readFileSync(path.join(SN, '_prelude.js'), 'utf8') + '\n' + fs.readFileSync(path.join(SN, name + '.js'), 'utf8'); return new AsyncFunction('eda', '__CLI__', code)(this.eda, { args }); }
  ctx(dir) { return { dir, run: async (n, a) => { const v = await this.run(n, a); if (v.ok === false) throw Object.assign(new Error(v.error.message), { code: v.error.code, extra: v }); return v; } }; }
}
