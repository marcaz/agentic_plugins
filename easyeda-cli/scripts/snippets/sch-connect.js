// Connect pins on one schematic page without ever computing pin coordinates by hand.
// Pin references are "DESIGNATOR.PIN" where PIN is the pin number or the pin name (e.g. "U1.3", "U1.VIN").
// A name that occurs on several pins (e.g. GND on a USB-C connector) needs the number instead.
// Ops (executed in order, each reported):
//   { op: "wire",  from: "R1.2", to: "D1.1", net?: "LED_A" }   orthogonal wire between two pins (L-shape)
//   { op: "net",   pin: "U1.3", net: "VBUS", stub?: 20 }        short stub out of the pin carrying the net label (stub >= 10)
//   { op: "power", pin: "U1.2", net: "+3V3", stub?: 20 }        stub + power flag (bar)
//   { op: "ground",pin: "U1.1", net?: "GND", stub?: 20 }        stub + ground flag
//   { op: "nc",    pin: "J1.B8" }                                mark the pin No-Connect
//   { op: "text",  text: "...", x, y }                           free text (block notes)
//   { op: "rect",  x, y, width, height }                         block frame (x,y = bottom-left)
// Stubs leave the pin on its own side (left pins go left, top pins go up ...). Units: 10 mil.
// Inside a block prefer "wire"; use "net" labels for connections that cross blocks or pages.
// Writes go through the canvas APIs on the opened page (sch_PrimitiveWire.create, createNetFlag,
// sch_PrimitiveText / sch_PrimitiveRectangle.create). Verified on 4.1.128 online: wires, net labels,
// text and rectangles written with the Source APIs (sch_SourcePrimitiveWire.add ...) never reach the
// cloud project and are gone after reopening it, with or without `save`. Only "nc" stays a Source
// call (no canvas API for it; it persists). Run `save` afterwards: canvas edits are stored by save.
// args: { pageName?: string, schematicName?: string, ops: [...] }
return guarded(async () => {
  const ops = A.ops || [];
  if (!ops.length) return fail('PARAM_REQUIRED', 'ops: non-empty array');
  const t = await pageTarget(A);
  const id = { projectId: t.projectId, schematicName: t.schematicName, pageName: t.pageName };
  // Canvas writes need the page open and in step with the Source data (parts placed by sch-place).
  await openDoc(t.pageUuid);
  await schConsistent();
  const gs = (o, k) => { try { return o['getState_' + k](); } catch (e) { return undefined; } };
  // Canvas wire; returns {primitiveId, net}. A failed create throws or returns nothing.
  async function drawWire(line, net, what) {
    let w;
    try { w = net ? await eda.sch_PrimitiveWire.create(line, net) : await eda.sch_PrimitiveWire.create(line); }
    catch (e) { throw Object.assign(new Error(what + ': ' + String(e.message || e) + ' (wire ends must be free pin points: not a No-Connect pin, not a different named net)'), { code: 'WIRE_FAILED', line }); }
    const primitiveId = w && gs(w, 'PrimitiveId');
    if (!primitiveId) throw Object.assign(new Error(what + ': sch_PrimitiveWire.create returned nothing'), { code: 'WIRE_FAILED', line });
    return { primitiveId, net: gs(w, 'Net') || undefined };
  }
  function made(o, what) {
    const primitiveId = o && gs(o, 'PrimitiveId');
    if (!primitiveId) throw Object.assign(new Error(what + ': create returned nothing'), { code: 'CREATE_FAILED' });
    return { primitiveId };
  }
  const partCache = {};
  async function pins(des) {
    if (partCache[des]) return partCache[des];
    const c = src(await eda.sch_SourcePrimitiveComponent.get(Object.assign({}, id, { designator: des })), 'get ' + des);
    const g = src(await eda.sch_SourcePin.getGeometry(Object.assign({}, id, { primitiveId: c.primitiveId })), 'getGeometry ' + des);
    partCache[des] = { primitiveId: c.primitiveId, pins: g };
    return partCache[des];
  }
  async function pin(ref) {
    const i = String(ref).lastIndexOf('.');
    if (i < 1) throw Object.assign(new Error('pin reference must be DESIGNATOR.PIN: ' + ref), { code: 'PARAM_INVALID' });
    const des = ref.slice(0, i); const key = ref.slice(i + 1);
    const part = await pins(des);
    let hit = part.pins.filter((p) => String(p.pinNumber) === key);
    if (!hit.length) hit = part.pins.filter((p) => String(p.pinName).toLowerCase() === key.toLowerCase());
    if (!hit.length) throw Object.assign(new Error('pin not found: ' + ref + ' (pins: ' + part.pins.map((p) => p.pinNumber + ':' + p.pinName).join(', ') + ')'), { code: 'PIN_NOT_FOUND' });
    if (hit.length > 1) throw Object.assign(new Error('pin ambiguous: ' + ref + ' matches numbers ' + hit.map((p) => p.pinNumber).join(', ')), { code: 'PIN_AMBIGUOUS' });
    return Object.assign({ primitiveId: part.primitiveId }, hit[0]);
  }
  const dir = { left: [-1, 0], right: [1, 0], top: [0, 1], bottom: [0, -1] };
  function stubEnd(p, len) {
    const d = dir[p.side] || [-1, 0];
    return [p.x + d[0] * len, p.y + d[1] * len];
  }
  // Does any segment of a polyline cross the interior of a part body? (wires through symbols)
  function crossesBody(line, box) {
    if (!box) return false;
    const e = 0.5;
    const b = { minX: box.minX + e, minY: box.minY + e, maxX: box.maxX - e, maxY: box.maxY - e };
    for (let i = 0; i + 3 < line.length; i += 2) {
      const [x1, y1, x2, y2] = [line[i], line[i + 1], line[i + 2], line[i + 3]];
      const sx = [Math.min(x1, x2), Math.max(x1, x2)]; const sy = [Math.min(y1, y2), Math.max(y1, y2)];
      if (sx[1] > b.minX && sx[0] < b.maxX && sy[1] > b.minY && sy[0] < b.maxY) return true;
    }
    return false;
  }
  const results = [];
  let failures = 0;
  for (let k = 0; k < ops.length; k++) {
    const o = ops[k];
    try {
      let r;
      if (o.op === 'wire') {
        const a = await pin(o.from); const b = await pin(o.to);
        let line;
        if (a.x === b.x || a.y === b.y) line = [a.x, a.y, b.x, b.y];
        else {
          // Leave horizontally from horizontal-side pins, vertically from top/bottom pins.
          const horizFirst = a.side === 'left' || a.side === 'right' || a.side === 'unknown';
          line = horizFirst ? [a.x, a.y, b.x, a.y, b.x, b.y] : [a.x, a.y, a.x, b.y, b.x, b.y];
          // Try the other L if the first one crosses a body.
          const alt = horizFirst ? [a.x, a.y, a.x, b.y, b.x, b.y] : [a.x, a.y, b.x, a.y, b.x, b.y];
          if ((crossesBody(line, a.bodyBBox) || crossesBody(line, b.bodyBBox)) && !(crossesBody(alt, a.bodyBBox) || crossesBody(alt, b.bodyBBox))) line = alt;
        }
        if (!o.force && (crossesBody(line, a.bodyBBox) || crossesBody(line, b.bodyBBox))) {
          throw Object.assign(new Error('wire ' + o.from + '->' + o.to + ' would cross a part body; rotate/move a part (sch-update) so the pins face each other, or use net labels'), { code: 'WIRE_CROSSES_BODY', line });
        }
        r = await drawWire(line, o.net, 'wire ' + o.from + '->' + o.to);
        results.push({ i: k, op: 'wire', from: o.from, to: o.to, line, result: r });
      } else if (o.op === 'net' || o.op === 'power' || o.op === 'ground') {
        const p = await pin(o.pin);
        let len = o.stub === undefined ? 20 : o.stub;
        // A net label has to sit on a wire. Placed on a bare pin point the canvas adds its own wire to the
        // right of the point, which runs through the part on left-side pins: keep a stub of one grid step.
        if (o.op === 'net' && !(len >= 10)) len = 10;
        const [ex, ey] = stubEnd(p, len);
        const net = o.net || (o.op === 'ground' ? 'GND' : undefined);
        if (!net) throw Object.assign(new Error(o.op + ' needs net'), { code: 'PARAM_REQUIRED' });
        if (o.op === 'net') {
          // The net name is put on the stub's wire group (the canvas rotates it on vertical stubs).
          r = await drawWire([p.x, p.y, ex, ey], net, 'label ' + net + ' on ' + o.pin);
        } else {
          if (len > 0) await drawWire([p.x, p.y, ex, ey], undefined, 'stub ' + o.pin);
          // Power flag points up with its pin below at rotation 0; ground points down with pin above.
          // Pick the rotation so the flag body sits beyond the stub end.
          const side = p.side;
          let rotation;
          if (o.op === 'power') rotation = side === 'bottom' ? 180 : side === 'left' ? 90 : side === 'right' ? 270 : 0;
          else rotation = side === 'top' ? 180 : side === 'left' ? 270 : side === 'right' ? 90 : 0;
          // The canvas turns the other way round than the Source addNetFlag these angles were found with
          // (verified by rendering: 90 and 270 are swapped), so the angle is mirrored here.
          r = made(await eda.sch_PrimitiveComponent.createNetFlag(o.op === 'power' ? 'Power' : 'Ground', net, ex, ey, (360 - rotation) % 360, false), 'flag ' + net);
        }
        results.push({ i: k, op: o.op, pin: o.pin, net, at: [ex, ey], result: r });
      } else if (o.op === 'nc') {
        const p = await pin(o.pin);
        // Pin property: Source API only (it persists). Let the canvas catch up before the next canvas write.
        r = src(await eda.sch_SourcePin.setNoConnect(Object.assign({}, id, { primitiveId: p.primitiveId, pinId: p.pinId, noConnect: true })), 'nc ' + o.pin);
        await schConsistent();
        results.push({ i: k, op: 'nc', pin: o.pin, result: r });
      } else if (o.op === 'text') {
        if (typeof o.text !== 'string' || !isFinite(o.x) || !isFinite(o.y)) throw Object.assign(new Error('text needs text (string), x, y'), { code: 'PARAM_INVALID' });
        r = made(await eda.sch_PrimitiveText.create(o.x, o.y, o.text, o.rotation || 0), 'text');
        results.push({ i: k, op: 'text', result: r });
      } else if (o.op === 'rect') {
        if (![o.x, o.y, o.width, o.height].every((v) => isFinite(v))) throw Object.assign(new Error('rect needs x, y, width, height'), { code: 'PARAM_INVALID' });
        // The canvas rectangle is anchored at its top-left corner and extends down (Y is up).
        r = made(await eda.sch_PrimitiveRectangle.create(o.x, o.y + o.height, o.width, o.height), 'rect');
        results.push({ i: k, op: 'rect', result: r });
      } else {
        throw Object.assign(new Error('unknown op ' + o.op), { code: 'PARAM_INVALID' });
      }
    } catch (e) {
      failures++;
      results.push({ i: k, op: o.op, failed: true, code: e.code || 'EXCEPTION', message: String(e.message || e) });
    }
  }
  await schConsistent();
  return { ok: failures === 0, page: t.pageName, results, error: failures ? { code: 'PARTIAL', message: failures + ' of ' + ops.length + ' ops failed' } : undefined };
});
