// !!! Creates REAL order data at JLCPCB. Run only after the user said yes in chat to this exact order. !!!
// Gets the order page URL (the editor runs no DRC and auto-confirms when generating it) and, with
// open:true, opens it for the user. The user reviews price and options and pays on the website.
// Never call place*Order APIs. Without confirm:"USER_CONFIRMED_IN_CHAT" this snippet refuses.
// args: { kind: "pcb" | "smt" | "components", confirm: "USER_CONFIRMED_IN_CHAT", open?: boolean, pcbName?: string }
return guarded(async () => {
  if (A.confirm !== 'USER_CONFIRMED_IN_CHAT') return fail('NOT_CONFIRMED', 'order URLs create real order data; get an explicit yes from the user in chat first, then pass confirm:"USER_CONFIRMED_IN_CHAT"');
  const pcb = await pcbTarget(A);
  await openDoc(pcb.uuid);
  const kinds = { pcb: 'getPcbOrderUrl', smt: 'getSmtComponentsOrderUrl', components: 'getComponentsOrderUrl' };
  const fn = kinds[A.kind || 'pcb'];
  if (!fn) return fail('PARAM_INVALID', 'kind must be pcb, smt or components');
  const url = await eda.pcb_ManufactureData[fn]();
  if (!url) return fail('ORDER_NOT_READY', fn + ' returned undefined: the order check failed or the order conditions are not met');
  if (A.open) eda.sys_Window.open(url, '_blank');
  return { ok: true, kind: A.kind || 'pcb', url, opened: !!A.open };
});
