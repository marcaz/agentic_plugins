// Load the shipped code with a fake editor and drive the public WebSocket callback.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("extension/dist/index.js", "utf8");

async function editor() {
  let receive, last, opened, response;
  const state = {pcb:"b", approvals:0, writes:0, selected:["a"], confirm:()=>true};
  const rows = {a:{PrimitiveId:"a", Net:"A", PrimitiveLock:false},
                b:{PrimitiveId:"b", Net:"A", PrimitiveLock:false}};
  const eda = {
    sys_WebSocket:{
      register(id,url,handler,open) {receive=handler; opened=open();},
      close(){}, send(id,text){last=JSON.parse(text); if(last.kind==="res") response=last;}
    },
    dmt_SelectControl:{getCurrentDocumentInfo:()=>({uuid:state.pcb,documentType:3})},
    dmt_Project:{getCurrentProjectInfo:()=>({uuid:"p"})},
    sys_Environment:{getEditorCurrentVersion:()=>"test"},
    sys_Dialog:{showConfirmationMessage(text,title,yes,no,cb){state.approvals++;cb(state.confirm());}},
    pcb_SelectControl:{getSelectedPrimitives:()=>state.selected.map(PrimitiveId=>({PrimitiveId}))},
    pcb_PrimitiveLine:{
      get:id=>rows[id], getAll:()=>Object.values(rows),
      modify(id,{net}) {state.writes++; rows[id].Net=net; if (state.disconnect) state.disconnect();}
    }
  };
  const ctx = vm.createContext({eda, setTimeout, clearTimeout, setInterval:()=>1});
  vm.runInContext(source,ctx);
  const api = ctx.edaEsbuildExportName;
  api.activate();
  await opened;
  const expected=last.info.context;
  const call=async msg=>{
    response=undefined;
    await receive({data:JSON.stringify({kind:"req",id:1,deadline:Date.now()+5000,...msg})});
    return response;
  };
  const plan = {expected,recovery:{file:"test.zip",sha256:"a".repeat(64)},steps:Object.values(rows).map(row=>
    ({action:"retag",kind:"lines",id:row.PrimitiveId,net:"B",before:{...row}}))};
  return {state, rows, plan, call, api, eda, apply:()=>call({op:"apply_plan",params:plan})};
}

test("one approval and two verified changes",async()=>{
  const {apply,state}=await editor();
  const reply=await apply();
  assert.equal(reply.ok,true,reply.error);
  assert.deepEqual(reply.result.map(r=>r.status),["completed","completed"]);
  assert.equal(state.approvals,1);
  assert.equal(state.writes,2);
});
test("reject tab switch, extra selection, stale target, declined review and old session",async()=>{
  for (const change of ["tab","selection","target","cancel","session"]) {
    const {plan,apply,state,rows}=await editor();
    if(change==="session") plan.expected.session="old";
    if(change==="selection") {plan.selected=["a","b"]; state.selected=["a","b"];}
    state.confirm=()=>{
      if(change==="tab") state.pcb="other";
      if(change==="selection") state.selected.push("extra");
      if(change==="target") rows.b.Net="different";
      return change!=="cancel";
    };
    assert.equal((await apply()).ok,false);
    assert.equal(state.writes,0);
  }
});
test("disconnect during mutation stops remaining steps",async()=>{
  const {apply,state,api}=await editor();
  state.disconnect=()=>api.connect();
  const r=await apply();
  assert.equal(r,undefined); // Late reply must not cross sessions.
  assert.equal(state.writes,1);
});
test("missing sections, denied raw writes, nested calls and instance operations",async()=>{
  const {call,state}=await editor();
  const {result}=await call({op:"dump_pcb"});
  assert.equal(result.coverage.teardrops.state,"unknown");
  assert.equal(result.coverage.lines.state,"complete");
  assert.equal(result.coverage.vias.state,"error");
  for (const msg of [{op:"repour",params:{ids:[]}}, {op:"set_net"},
    {op:"call",path:"pcb_PrimitiveLine.get",args:[{"$call":"pcb_PrimitiveLine.modify"}]},
    {op:"invoke",params:{get:"pcb_PrimitiveLine.get",id:"a",method:"done"}}])
    assert.equal((await call(msg)).ok,false);
  assert.equal(state.writes,0);
});


test("schematic reads return native text and reject wrong or changed tabs", async()=>{
  const {eda,call,state}=await editor();
  const read=(path,args=[])=>call({op:"call",path,args});
  eda.sch_Netlist={getNetlist:format=>format+" data",setNetlist:()=>state.writes++};
  eda.sch_ManufactureData={getNetlistFile:(name,format)=>({text:async()=>format+" file"})};
  eda.sch_Net={getAllNetsName:()=>["CLK"]};
  assert.equal((await read("sch_Netlist.getNetlist")).ok,false);
  eda.dmt_SelectControl.getCurrentDocumentInfo=()=>({documentType:1,uuid:state.pcb});
  assert.equal((await read("sch_Netlist.getNetlist",["EasyEDA"])).result,"EasyEDA data");
  assert.deepEqual((await read("sch_Net.getAllNetsName")).result,["CLK"]);
  assert.equal((await read("sch_ManufactureData.getNetlistFile",["a","PADS"])).result,"PADS file");
  assert.equal((await read("sch_Netlist.setNetlist")).ok,false);
  assert.equal((await read("sch_Net.getAllNetsName",[{$call:"sch_Netlist.setNetlist"}])).ok,false);
  assert.equal(state.writes,0);
  delete eda.sch_Netlist.getNetlist;
  assert.equal((await read("sch_Netlist.getNetlist",["Protel2"])).result,"Protel2 file");
  eda.sch_ManufactureData.getNetlistFile=()=>({text:async()=>{state.pcb="other";return "wrong";}});
  assert.equal((await read("sch_Netlist.getNetlist")).ok,false);
});

async function schematic() {
  const env = await editor();
  const {eda,state,call,plan} = env;
  const components = {u:{PrimitiveId:"u",Designator:"U1"}}, wires = {
    a:{PrimitiveId:"a",Net:"CLK",Line:[0,0,10,0]},
    b:{PrimitiveId:"b",Net:"CLK",Line:[[30,0,40,0]]},
    c:{PrimitiveId:"c",Net:"OTHER",Line:[0,20,10,20]}
  };
  state.page="page";
  eda.dmt_SelectControl.getCurrentDocumentInfo=()=>({documentType:1,uuid:state.page,tabId:"tab"});
  eda.sch_Netlist={getNetlist:()=>JSON.stringify({projectId:"p",components:{
    u:{props:{Designator:"U1"},pinInfoMap:{1:{number:"1",net:wires.a.Net},2:{number:"2",net:wires.b.Net}}}
  }})};
  eda.sch_PrimitiveComponent={
    getAll:()=>Object.values(components),
    get:id=>components[id],
    create(Component,X,Y,SubPartName,Rotation,Mirror) {
      state.writes++;
      return components.part={PrimitiveId:"part",Component,X,Y,SubPartName,Rotation,Mirror,Designator:"R?"};
    },
    modify(id,{designator}) {state.writes++; components[id].Designator=designator;return components[id];}
  };
  eda.sch_PrimitiveWire={
    getAll:()=>Object.values(wires),
    get:id=>wires[id],
    create(Line,Net) {state.writes++; return wires.new={PrimitiveId:"new",Net,Line};},
    modify(id,{net}) {state.writes++; wires[id].Net=net;return wires[id];}
  };
  const prepare=request=>call({op:"schematic_plan",params:request});
  const applySheet=preview=>call({op:"apply_plan",params:{...preview,recovery:plan.recovery}});
  return {...env,components,wires,prepare,applySheet};
}

const place={action:"place",libraryUuid:"lib",uuid:"dev",x:-25,y:10,rotation:90,mirror:true,designator:"R10"};
const wire={action:"wire",net:"DATA",line:[10,30,20,30,20,40]};
const rename={action:"rename",old:"CLK",net:"CLOCK"};

test("place, assign designator and read back with one approval",async()=>{
  const {state,prepare,applySheet,components}=await schematic();
  const preview=await prepare(place);
  assert.equal(preview.ok,true,preview.error);
  assert.equal(state.writes,0);
  const reply=await applySheet(preview.result);
  assert.equal(reply.ok,true,reply.error);
  assert.equal(reply.result[0].status,"completed",reply.result[0].error);
  assert.equal(components.part.Designator,"R10");
  assert.equal(components.part.Mirror,true);
  assert.equal(state.approvals,1);
  assert.equal((await applySheet(preview.result)).ok,false);
  assert.equal(state.writes,2);
});
test("verify new and merged schematic wire paths",async()=>{
  for (const merge of [false,true]) {
    const {eda,wires,prepare,applySheet}=await schematic();
    if(merge) eda.sch_PrimitiveWire.create=line=>{
      wires.a.Line=[wires.a.Line,line];
      return wires.a;
    };
    const preview=await prepare(merge?{...wire,net:"CLK",line:[10,0,10,10]}:wire);
    const reply=await applySheet(preview.result);
    assert.equal(reply.result[0].status,"completed",reply.result[0].error);
  }
});
test("native repeated vertices, point markers and packed branches never relax new paths",async()=>{
  const {wires,prepare,applySheet,eda}=await schematic();
  wires.a.Line=[0,0,10,0,10,0,10,10,0,0,0,-10];
  wires.b.Line=[[30,0,30,0,40,0]];
  wires.c.Line=[40,40,40,40];
  const before=JSON.stringify(wires);
  for(const line of [[10,30,10,30],[10,30,10,30,20,30],[0,30,10,40],[40,30,40,50],[5,-5,5,0]]) {
    assert.equal((await prepare({...wire,line})).ok,false);
  }
  const preview=await prepare(wire);
  assert.equal(preview.ok,true,preview.error);
  assert.equal(JSON.stringify(wires),before);
  eda.sch_PrimitiveWire.create=()=>wires.new={PrimitiveId:"new",Net:"DATA",Line:[10,30,20,30,20,30,20,40]};
  const result=await applySheet(preview.result);
  assert.equal(result.result[0].status,"completed",result.result[0].error);
  wires.a.Line=[0,0,1,1];
  assert.equal((await prepare({...wire,line:[50,50,60,50]})).ok,false);
});

test("rename exact wires, handle propagation and confirm pin nets",async()=>{
  for(const propagate of [true,false]) {
    const {eda,state,wires,prepare,applySheet}=await schematic();
    if(propagate) eda.sch_PrimitiveWire.modify=(id,{net})=>{
      state.writes++; wires.a.Net=wires.b.Net=net; return wires[id];
    };
    const preview=await prepare(rename);
    assert.equal(preview.result.affectedPins.length,2);
    const reply=await applySheet(preview.result);
    assert.deepEqual(reply.result.map(r=>r.status),["completed","completed"]);
    assert.equal(reply.result.flatMap(r=>r.pinChanges).length,2);
    assert.equal(wires.c.Net,"OTHER");
    assert.equal(state.writes,propagate?1:2);
    assert.equal(state.approvals,1);
  }
});
test("reject invalid requests, conflicting destinations and direct writes",async()=>{
  const {state,prepare,call,wires}=await schematic();
  for(const req of [{...place,designator:"U1"},{...place,rotation:77},{...wire,line:[1,2,3]},
                    {...wire,line:[1,1,1,1]},{...wire,line:[0,0,1,1]},{...wire,line:[10,0,0,0]},
                    {...rename,old:"clk"},{...rename,net:"OTHER"},{action:"delete"}])
    assert.equal((await prepare(req)).ok,false);
  for(const line of [[0,0,0,10],[5,0,5,10],[0,20,20,20]])
    assert.equal((await prepare({...wire,line})).ok,false);
  assert.equal((await prepare({...wire,line:[5,-5,5,5]})).ok,true);
  wires.a.Locked=true;
  assert.equal((await prepare(rename)).ok,false);
  for(const path of ["sch_PrimitiveComponent.create","sch_PrimitiveWire.modify","sch_PrimitiveWire.create"])
    assert.equal((await call({op:"call",path,args:[]})).ok,false);
  assert.equal(state.writes,0);
});
test("stale, declined, altered or switched sheet never receives a write",async()=>{
  for (const change of ["tab","geometry","cancel","plan"]) {
    const {state,wires,prepare,applySheet}=await schematic();
    const preview=await prepare(rename);
    if(change==="plan")preview.result.steps.pop();
    state.confirm=()=>{
      if(change==="tab")state.page="other";
      if(change==="geometry")wires.b.Line=[40,0,60,0];
      return change!=="cancel";
    };
    const reply=await applySheet(preview.result);
    assert.ok(!reply.ok || reply.result.every(row=>row.status==="unattempted"));
    assert.equal(state.writes,0);
  }
});
test("unrelated change or missing readback stops the next wire",async()=>{
  for(const failure of ["unrelated","missing","pins"]) {
    const {eda,state,wires,prepare,applySheet}=await schematic();
    const preview=await prepare(rename);
    if(failure==="pins") {
      const frozen=eda.sch_Netlist.getNetlist();
      eda.sch_Netlist.getNetlist=()=>frozen;
    }
    eda.sch_PrimitiveWire.modify=(id,{net})=>{
      state.writes++;
      wires[id].Net=net;
      if(failure==="unrelated")wires.c.Net="oops";
      return failure==="missing"?undefined:wires[id];
    };
    const reply=await applySheet(preview.result);
    assert.equal(reply.result.at(-1).status,failure==="pins"?"uncertain":"unattempted");
    assert.equal(state.writes,failure==="pins"?2:1);
  }
});

async function projectEditor() {
  const env = await editor(), {eda,state} = env;
  state.page="a";
  const pages = ["a","b"].map(uuid=>({uuid,name:uuid,parentSchematicUuid:"s"}));
  eda.dmt_SelectControl.getCurrentDocumentInfo=()=>({documentType:1,uuid:state.page,tabId:"tab-"+state.page});
  eda.dmt_Schematic={
    getAllSchematicsInfo:()=>[{uuid:"s",name:"Parent",page:pages,parentProjectUuid:"p"}],
    getAllSchematicPagesInfo:()=>pages,
    createSchematicPage(parentSchematicUuid) {
      state.writes++;
      pages.push({uuid:"c",name:"Unnamed",parentSchematicUuid});
      return "c";
    },
    modifySchematicPageName(id,name) {pages.find(p=>p.uuid===id).name=name;return true;}
  };
  eda.dmt_EditorControl={
    openDocument:id=>"tab-"+id,
    activateDocument(tab) {state.page=tab.slice(4);return true;},
    waitForDocumentReady:()=>true
  };
  eda.sch_Drc={check:()=>[]};
  eda.sch_Netlist={getNetlist:()=>JSON.stringify({projectId:"p",components:{}})};
  for (const name of ["Component","Wire","Text","Bus","Arc","Circle","Polygon","Rectangle","Object","GenericPort","Attribute"])
    eda["sch_Primitive"+name]={getAll:()=>[]};
  const scan=await env.call({op:"project_snapshot"});
  assert.equal(scan.ok,true,scan.error);
  assert.equal(scan.result.coverage,"complete");
  assert.equal(state.page,"a");
  env.plan={kind:"project-begin",mode:"working-copy",baseline:scan.result.pages,rules:scan.result.rules,
    expected:scan.result.expected,recovery:env.plan.recovery,runId:"b".repeat(32),
    steps:[{action:"create-page",page:"@third",name:"Third",schematic:"s"}]};
  env.apply=params=>env.call({op:"apply_plan",params:params||env.plan});
  env.next={kind:"project-next",runId:env.plan.runId,index:0,expected:env.plan.expected};
  return {...env,pages};
}

test("read two sheets, create a reviewed page once and return to the initial tab",async()=>{
  const {apply,call,next,state}=await projectEditor();
  const begin=await apply();
  assert.equal(begin.ok,true,begin.error);
  const row=await apply(next);
  assert.equal(row.ok,true,row.error);
  assert.equal(row.result.page,"c");
  assert.equal(state.approvals,1);
  assert.equal(state.page,"a");
  assert.equal((await apply(next)).ok,false);
  assert.equal((await call({op:"project_snapshot"})).result.pages[2].name,"Third");
  assert.equal(state.writes,1);
});

test("incomplete page, unready tab, missing capability and drift block project writes",async()=>{
  for (const fault of ["read","ready","capability","drift","order","focus"]) {
    const {apply,eda,pages,state,next}=await projectEditor();
    if (fault==="read") delete eda.sch_PrimitiveText;
    if (fault==="ready") eda.dmt_EditorControl.waitForDocumentReady=()=>false;
    if (fault==="capability") delete eda.dmt_Schematic.modifySchematicPageName;
    let reply=await apply();
    if (["drift","order","focus"].includes(fault)) {
      assert.equal(reply.ok,true,reply.error);
      if (fault==="drift") pages[1].name="Changed";
      if (fault==="order") next.index=2;
      if (fault==="focus") state.page="b";
      reply=await apply(next);
    }
    assert.equal(reply.ok,false,fault);
    assert.equal(state.writes,0);
  }
});

test("v4 inventories component ports without the v5 collection, v5 fails closed",async()=>{
  const {eda,call}=await projectEditor();
  delete eda.sch_PrimitiveGenericPort;
  eda.sys_Environment.getEditorCurrentVersion=()=>"4.1.128";
  assert.equal((await call({op:"project_snapshot"})).result.coverage,"complete");
  eda.sys_Environment.getEditorCurrentVersion=()=>"5.0.0";
  assert.equal((await call({op:"project_snapshot"})).result.coverage,"partial");
});
test("verify project-local part IDs against independently retrieved library pins",async()=>{
  for (const mismatch of [false,true]) {
    const {eda,prepare,applySheet}=await schematic();
    const cls=eda.sch_PrimitiveComponent, create=cls.create;
    cls.create=(...args)=>Object.assign(create(...args),{Designator:"R10",Manufacturer:"EX",ManufacturerId:"A",
      SupplierId:"C1",Component:{libraryUuid:"lib",uuid:"local",name:"device"},Symbol:{uuid:"s"},Footprint:{uuid:"f"}});
    cls.getAllPinsByPrimitiveId=()=>[{PinNumber:"1",PinName:"P"}];
    eda.lib_Device={get:()=>({uuid:"dev",libraryUuid:"lib",name:"device",subPartNames:[],
      property:{manufacturer:"EX",manufacturerId:"A",supplierId:"C1"},association:{symbol:{uuid:"source",libraryUuid:"lib"}}})};
    eda.lib_Symbol={getGeometry:()=>({uuid:"source",pins:[{pinNumber:mismatch?"2":"1",pinName:"P"}]})};
    const reply=await applySheet((await prepare(place)).result);
    assert.equal(reply.result[0].status,mismatch?"uncertain":"completed");
  }
});

test("ignore non-rendered metadata but keep visible attribute owners and bounds",async()=>{
  const {eda,call}=await projectEditor();
  eda.sch_PrimitiveAttribute.getAll=()=>[
    {PrimitiveId:"hidden",X:null,Y:null,KeyVisible:null,ValueVisible:null,Value:"timestamp"},
    {PrimitiveId:"visible",X:4,Y:10,ValueVisible:true,Value:"R1",Key:"Designator",ParentPrimitiveId:"r"}];
  eda.sch_Primitive={getPrimitivesBBox:()=>({minX:4,minY:10,maxX:8,maxY:14})};
  const page=(await call({op:"project_snapshot"})).result.pages[0];
  assert.equal(page.graphics.length,1);
  assert.equal(page.graphics[0].owner,"r");
  assert.deepEqual(page.obstacles,[[4,10,8,14]]);
});

test("an omitted optional native ERC field survives a JSON round trip but a changed rule blocks review",async()=>{
  for(const changed of [false,true]) {
    const {eda,call,plan,apply,state}=await projectEditor();
    const warning={type:"warn",rule:"CHECKFLOATPIN",net:undefined,primitives:[{primitiveId:"x",name:undefined}]};
    eda.sch_Drc.check=()=>[warning];
    plan.rules=(await call({op:"project_snapshot"})).result.rules;
    if(changed) warning.rule="different";
    const reply=await apply();
    assert.equal(reply.ok,!changed,reply.error);
    assert.equal(state.approvals,changed?0:1);
  }
});

// ---------- rc.6: simulated editor (tests/fake_editor.js) ----------
const fake = require("./fake_editor.js");
const POLICY = fake.policy();
const key = fake.pinKey;

async function sheet(opts) {
  const env = await fake.boot(opts);
  env.state = async () => {
    const reply = await env.call({op:"sheet_state"});
    assert.equal(reply.ok,true,reply.error);
    return reply.result;
  };
  env.apply = plan => env.call({op:"apply_plan",params:plan});
  return env;
}
const ncWire = s => [
  {op:"text.modify",id:"t1",before:s.texts.t1,set:{content:"Geändert ✓\nline two"}},
  {op:"pin.noConnect",id:"u1p2",component:"u1",ref:"U1",number:"2",before:s.pinRows.u1[1],set:{noConnected:false}},
  {op:"wire.create",line:[10,10,50,10,50,0],net:null,allowContacts:[[50,0]]}
];
const joinU12 = {pins:{[key("U1","2")]:{sameAs:key("U1","1")}},groups:[],unchanged:"all-other"};
const scoped = (env,extra={}) => env.call({op:"pcb_scoped_read",params:{project:"proj",pcb:"pcb1",
  include:["dump","netlist"],netlistTimeoutMs:5000,readyTimeoutMs:1000,...extra}});

test("sheet_state returns texts, pin rows and NC booleans",async()=>{
  const env=await sheet();
  const s=await env.state();
  assert.equal(s.context.type,1);
  assert.equal(s.texts.t1.Content,"Prüfpunkt Ω\nzweite Zeile");
  assert.deepEqual(s.pinRows.u1.map(r=>r.NoConnected),[false,true,false]);
  assert.deepEqual(s.coverage,{texts:"complete",pinRows:"complete",nc:"complete"});
  assert.equal(s.pins[key("U1","1")],"SIG");
  assert.equal(s.pins[key("R1","2")],"");
  delete env.eda.sch_PrimitiveText;
  const without=await env.state();
  assert.equal(without.coverage.texts,"unavailable");
  assert.deepEqual(without.texts,{});
  env.world.active="pcb1";
  assert.equal((await env.call({op:"sheet_state"})).ok,false);
  assert.equal(env.log.writes.length,0);
});

test("text content, style and Unicode multiline captured in snapshot",async()=>{
  const env=await sheet();
  const reply=await env.call({op:"project_snapshot"});
  assert.equal(reply.ok,true,reply.error);
  assert.equal(reply.result.coverage,"complete");
  const page=reply.result.pages.find(p=>p.id==="page1");
  const text=page.graphics.find(g=>g.id==="t1");
  assert.equal(text.text,"Prüfpunkt Ω\nzweite Zeile");
  assert.deepEqual([text.x,text.y,text.rotation],[40,60,0]);
  assert.deepEqual(text.style,{color:"#000000",font:"Default",size:10,bold:false,italic:true,underline:false,align:0});
  assert.deepEqual(page.annotationCoverage,{Text:"complete",Attribute:"complete",nc:"complete"});
  assert.equal(env.world.active,"page1");
  env.world.texts.t1.Content=7;
  const again=(await env.call({op:"project_snapshot"})).result.pages.find(p=>p.id==="page1");
  assert.equal(again.graphics.find(g=>g.id==="t1").text,null);
  assert.equal(again.annotationCoverage.Text,"partial");
  assert.equal(env.log.writes.length,0);
});

test("undefined NoConnected yields nc unknown and nc coverage partial without throwing",async()=>{
  const env=await sheet();
  delete env.world.pinRows.u1[2].NoConnected;
  const reply=await env.call({op:"project_snapshot"});
  assert.equal(reply.ok,true,reply.error);
  assert.equal(reply.result.coverage,"complete");
  const page=reply.result.pages.find(p=>p.id==="page1");
  assert.deepEqual(page.components.find(c=>c.ref==="U1").pins.map(p=>p.nc),[false,true,"unknown"]);
  assert.equal(page.annotationCoverage.nc,"partial");
  const s=await env.state();
  assert.equal(s.coverage.nc,"partial");
  assert.equal("NoConnected" in s.pinRows.u1[2],false);
});

test("board_inventory lists project, boards, pcbs, tabs and active tab",async()=>{
  const env=await sheet();
  const {ok,error,result:r}=await env.call({op:"board_inventory"});
  assert.equal(ok,true,error);
  assert.deepEqual(r.project,{uuid:"proj",name:"Synthetic Project"});
  assert.equal(r.session,r.live.session);
  assert.equal(r.live.project,"proj");
  assert.deepEqual(r.boards,{state:"complete",rows:[{name:"Board",schematic:"sch1",pcb:"pcb1"}]});
  assert.deepEqual(r.pcbs.rows,[{uuid:"pcb1",name:"Board PCB",parentBoardName:"Board",parentProjectUuid:"proj"}]);
  assert.deepEqual(r.schematics.rows[0].pages,[{uuid:"page1",name:"Sheet One"},{uuid:"page2",name:"Sheet Two"}]);
  assert.equal(r.tabs.state,"complete");
  assert.equal(r.tabs.active,"page1@proj");
  assert.deepEqual(r.tabs.rows.map(t=>[t.tabId,t.splitScreenId]),[["page1@proj","split-root"],["page2@proj","split-root"]]);
  assert.equal(env.world.active,"page1");
  assert.ok(!env.log.calls.some(c=>/openDocument|activateDocument/.test(c)));
  delete env.eda.dmt_Board;
  assert.equal((await env.call({op:"board_inventory"})).result.boards.state,"unavailable");
  assert.equal(env.log.writes.length,0);
});

test("board_inventory rows from another project are errors",async()=>{
  const env=await sheet();
  env.world.pcbs.push({uuid:"pcbX",name:"Foreign",parentProjectUuid:"other"});
  env.world.boards[0].parentProjectUuid="other";
  const r=(await env.call({op:"board_inventory"})).result;
  assert.equal(r.pcbs.state,"error");
  assert.match(r.pcbs.reason,/outside the current project/);
  assert.equal(r.boards.state,"error");
  assert.equal(r.schematics.state,"complete");
});

test("scoped PCB read restores the prior tab",async()=>{
  const env=await sheet();
  const reply=await scoped(env);
  assert.equal(reply.ok,true,reply.error);
  const r=reply.result;
  assert.deepEqual([r.stopped,r.opened,r.restored],[null,true,true]);
  assert.equal(r.prior.tab,"page1@proj");
  assert.equal(r.dump.context.pcb,"pcb1");
  assert.equal(r.dump.coverage.teardrops.state,"unknown");
  assert.deepEqual([r.netlist.state,r.netlist.text],["complete","synthetic pcb netlist"]);
  assert.equal(env.world.active,"page1");
  assert.equal(env.world.docs.pcb1.open,true); // tabs are never closed
  env.world.active="pcb1";
  const here=(await scoped(env,{include:["netlist"]})).result;
  assert.deepEqual([here.opened,here.restored,here.netlist.state],[false,null,"complete"]);
  assert.equal(env.log.writes.length,0);
});

test("scoped PCB read stops on project change and restores",async()=>{
  let env;
  env=await sheet({fail:{"dmt_EditorControl.waitForDocumentReady":()=>{env.world.docs.pcb1.project="other";}}});
  const reply=await scoped(env);
  assert.equal(reply.ok,true,reply.error);
  assert.deepEqual([reply.result.stopped,reply.result.restored],["project_changed",true]);
  assert.equal("dump" in reply.result || "netlist" in reply.result,false);
  assert.equal(env.world.active,"page1");
  assert.equal(env.log.pcbCalls.length,0);
});

test("scoped PCB read stops when the PCB is not ready (prompt)",async()=>{
  const env=await sheet();
  env.world.ready=false;
  const reply=await scoped(env);
  assert.equal(reply.ok,true,reply.error);
  assert.deepEqual([reply.result.stopped,reply.result.opened,reply.result.restored],["not_ready_or_prompt",true,true]);
  assert.equal("dump" in reply.result,false);
  assert.equal(env.world.active,"page1");
  assert.equal(env.log.pcbCalls.length,0);
  assert.equal(env.log.writes.length,0);
});

test("scoped PCB read refuses a PCB outside the project before navigating",async()=>{
  const env=await sheet();
  env.world.pcbs.push({uuid:"pcbF",name:"Foreign",parentProjectUuid:"other"});
  env.world.docs.pcbF={type:3,tab:"pcbF@other",project:"other",title:"Foreign"};
  for (const extra of [{pcb:"pcbF"},{pcb:"missing"},{project:"other",pcb:"pcbF"},{include:["save"]},{readyTimeoutMs:60001}])
    assert.equal((await scoped(env,extra)).ok,false,JSON.stringify(extra));
  assert.match((await scoped(env,{pcb:"pcbF"})).error,/PCB not in current project/);
  assert.ok(!env.log.calls.some(c=>c.startsWith("dmt_EditorControl.")));
  assert.equal(env.world.active,"page1");
});

test("scoped PCB read only calls scopedNavigation functions",async()=>{
  const env=await sheet();
  assert.deepEqual(POLICY.scopedNavigation,["dmt_EditorControl.openDocument","dmt_EditorControl.activateDocument",
    "dmt_EditorControl.waitForDocumentReady"]);
  assert.equal((await scoped(env)).result.restored,true);
  const navigation=env.log.calls.filter(c=>c.startsWith("dmt_EditorControl."));
  assert.deepEqual(navigation,["dmt_EditorControl.openDocument","dmt_EditorControl.waitForDocumentReady",
    "dmt_EditorControl.activateDocument"]);
  assert.ok(navigation.every(c=>POLICY.scopedNavigation.includes(c)));
  assert.ok(!env.log.calls.some(c=>!c.startsWith("sys_") && /save|close|sync|import/i.test(c)));
});

test("pcb_netlist distinguishes timeout, empty, invalid and error",async()=>{
  const env=await sheet();
  const read=(timeoutMs=1000)=>env.call({op:"pcb_netlist",params:{format:"EasyEDA",timeoutMs}});
  assert.equal((await read()).ok,false); // a schematic page is active
  env.world.active="pcb1";
  for (const [value,state] of [["synthetic text","complete"],[" \n ","empty"],[42,"invalid"],[null,"invalid"],
                               [{throw:"export failed"},"error"],[{hang:true},"timeout"]]) {
    env.world.netlists.pcb1=value;
    const reply=await read();
    assert.equal(reply.ok,true,reply.error);
    assert.equal(reply.result.state,state,JSON.stringify(value));
    assert.equal(reply.result.context.pcb,"pcb1");
    assert.equal("text" in reply.result,state==="complete");
    assert.ok(Number.isFinite(reply.result.elapsedMs));
  }
  for (const timeoutMs of [999,600001,1500.5]) assert.equal((await read(timeoutMs)).ok,false);
});

test("sheet-edit: one approval, ordered steps and verified readback",async()=>{
  const env=await sheet();
  const s=await env.state();
  const plan=fake.planFrom(s,{edit:"nc-wire",steps:ncWire(s),expect:joinU12});
  const reply=await env.apply(plan);
  assert.equal(reply.ok,true,reply.error);
  assert.deepEqual(reply.result.rows.map(r=>[r.index,r.op,r.status]),
    [[0,"text.modify","completed"],[1,"pin.noConnect","completed"],[2,"wire.create","completed"]]);
  assert.equal(reply.result.verification.state,"verified",JSON.stringify(reply.result.verification));
  assert.equal(env.log.approvals,1);
  assert.deepEqual(env.log.writes.map(w=>w.path),["sch_PrimitiveText.modify","sch_PrimitivePin.modify","sch_PrimitiveWire.create"]);
  assert.equal(env.world.texts.t1.Content,"Geändert ✓\nline two");
  assert.equal(env.connectivity()[key("U1","2")],"SIG");
  assert.equal(env.world.pinRows.u1[1].NoConnected,false);
  assert.equal((await env.apply(plan)).ok,false); // replaying the same plan is stale
  assert.equal(env.log.writes.length,3);
  assert.equal(env.log.approvals,1);
});

test("sheet-edit: stale baseline, stale target, tampered op, extra field and declined review never write",async()=>{
  for (const fault of ["baseline","target","op","field","structure","contact","declined","during"]) {
    const env=await sheet({confirm:world=>{
      if (fault==="during") world.wires.w1.Net="MOVED";
      return fault!=="declined";
    }});
    const s=await env.state();
    const plan=fake.planFrom(s,{edit:"nc-wire",steps:ncWire(s),expect:joinU12});
    if (fault==="baseline") env.world.texts.t1.Content="edited elsewhere";
    if (fault==="target") plan.steps[1].before.PinName="other";
    if (fault==="op") plan.steps[0].op="text.delete";
    if (fault==="field") plan.steps[2].extra=true;
    if (fault==="structure") plan.unreviewed=true;
    if (fault==="contact") plan.steps[2].allowContacts=[];
    const reply=await env.apply(plan);
    assert.equal(reply.ok,false,fault);
    assert.equal(env.log.writes.length,0,fault);
    assert.equal(env.log.approvals,["declined","during"].includes(fault)?1:0,fault);
  }
});

test("sheet-edit: failure after first step reports completed then unattempted",async()=>{
  for (const fault of ["native","focus"]) {
    let env;
    env=await sheet({fail:fault==="native"?{"sch_PrimitivePin.modify":"pin write failed"}:
      {"sch_PrimitiveText.get":()=>{env.world.active="page2";}}});
    const s=await env.state();
    const reply=await env.apply(fake.planFrom(s,{edit:"nc-wire",steps:ncWire(s),expect:joinU12}));
    assert.equal(reply.ok,true,reply.error);
    assert.deepEqual(reply.result.rows.map(r=>r.status),
      fault==="native"?["completed","uncertain","unattempted"]:["completed","unattempted","unattempted"]);
    assert.match(reply.result.rows[1].error,fault==="native"?/pin write failed/:/expired or changed context/);
    assert.notEqual(reply.result.verification.state,"verified");
    assert.equal(env.log.approvals,1);
    assert.equal(env.log.writes.filter(w=>w.path==="sch_PrimitiveWire.create").length,0);
    assert.equal(env.log.writes.filter(w=>w.path==="sch_PrimitiveText.modify").length,1); // never retried
    assert.ok(!env.log.calls.some(c=>/save|sync|rollback/i.test(c)));
  }
});

test("sheet-edit: unexpected change outside the plan fails verification",async()=>{
  for (const side of ["component","wire","pin","text"]) {
    let env;
    env=await sheet({fail:{"sch_PrimitiveText.modify":()=>{
      if (side==="component") env.world.components.r1.Name="changed";
      if (side==="wire") env.world.wires.w1.Net="RENAMED";
      if (side==="pin") env.world.pinRows.r1[1].NoConnected=true;
      if (side==="text") env.world.texts.t2={...env.world.texts.t1,PrimitiveId:"t2"};
    }}});
    const s=await env.state();
    const reply=await env.apply(fake.planFrom(s,{steps:[ncWire(s)[0]]}));
    assert.equal(reply.ok,true,reply.error);
    assert.equal(reply.result.rows[0].status,"completed");
    assert.equal(reply.result.verification.state,"failed",side);
    assert.ok(reply.result.verification.issues.length>0);
  }
});

test("sheet-edit: never calls pcb_* or library write APIs",async()=>{
  const env=await sheet();
  const s=await env.state();
  const steps=[...ncWire(s),{op:"component.modify",id:"u1",before:s.components.u1,
    set:{manufacturerId:"EX-U1B",supplierId:"S-U1B",footprint:{uuid:"fp-alt",libraryUuid:"lib"}}}];
  const reply=await env.apply(fake.planFrom(s,{edit:"device-replace",steps,expect:joinU12}));
  assert.equal(reply.ok,true,reply.error);
  assert.equal(reply.result.verification.state,"verified",JSON.stringify(reply.result.verification));
  assert.equal(env.world.components.u1.Designator,"U1");
  assert.deepEqual(env.log.pcbCalls,[]);
  assert.ok(env.log.writes.every(w=>w.path.startsWith("sch_Primitive")));
  assert.ok(!env.log.calls.some(c=>/^(lib_|dmt_)/.test(c) && /\.(create|modify|delete|update|save|import)/.test(c)));
  assert.equal(env.log.approvals,1);
});

test("sheet-edit: guarded paths are not callable raw",async()=>{
  const env=await sheet();
  assert.deepEqual(POLICY.guarded.slice().sort(),["sch_PrimitiveComponent.modify","sch_PrimitivePin.modify",
    "sch_PrimitiveText.modify","sch_PrimitiveWire.create","sch_PrimitiveWire.delete","sch_PrimitiveWire.modify"]);
  for (const path of POLICY.guarded) {
    assert.ok(!POLICY.paths.includes(path));
    for (const msg of [{op:"call",path,args:["t1",{content:"x"}]},
                       {op:"call",path:"sch_PrimitiveText.get",args:[{$call:path,args:["t1",{content:"x"}]}]},
                       {op:"invoke",params:{get:"sch_PrimitiveText.get",id:"t1",method:path.split(".")[1]}},
                       {op:"list_api",params:{get:path,id:"t1"}}])
      assert.equal((await env.call(msg)).ok,false,path+" "+msg.op);
  }
  assert.equal(env.log.writes.length,0);
});

test("wire.create refuses contacts outside allowContacts and permits interior crossings",async()=>{
  for (const [line,allow,ok] of [
    [[30,-10,30,10],[],true],          // crosses a wire interior: recorded, never joined
    [[10,10,50,10,50,0],[],false],     // ends on an existing vertex that is not allowed
    [[30,10,30,0],[[30,0]],false],     // allowed point is not an existing vertex
    [[50,-10,50,10],[[50,0]],false]    // existing vertex inside a proposed segment
  ]) {
    const env=await sheet();
    const s=await env.state();
    const reply=await env.apply(fake.planFrom(s,{edit:"wire-split",
      steps:[{op:"wire.create",line,net:null,allowContacts:allow}]}));
    assert.equal(reply.ok,ok,JSON.stringify(line)+" "+reply.error);
    if (ok) {
      assert.deepEqual(reply.result.rows[0].crossings,[[30,0]]);
      assert.equal(reply.result.verification.state,"verified",JSON.stringify(reply.result.verification));
      assert.equal(env.connectivity()[key("U1","1")],"SIG");
    } else {
      assert.match(reply.error,/unintended contact/);
      assert.equal(env.log.approvals,0);
      assert.equal(env.log.writes.length,0);
    }
  }
});

test("component.modify accepts a reassigned project footprint only with identical pads",async()=>{
  for (const variant of ["identical","different","unaccepted"]) {
    const env=await sheet();
    const pads=env.world.footprints["lib/fp-alt"].pads;
    env.world.reassign={"fp-alt":"fp-alt-r"};
    env.world.footprints["lib/fp-alt-r"]={uuid:"fp-alt-r",pads:variant==="different"?pads.map(p=>({...p,x:p.x+1})):pads};
    const s=await env.state();
    const step={op:"component.modify",id:"u1",before:s.components.u1,set:{footprint:{uuid:"fp-alt",libraryUuid:"lib"}}};
    if (variant!=="unaccepted") step.acceptReassignedFootprint={libraryUuid:"lib",pads:pads.map(p=>({number:p.padNumber,
      x:p.x,y:p.y,width:p.width,height:p.height,rotation:p.rotation,layerIds:p.layerIds}))};
    const reply=await env.apply(fake.planFrom(s,{edit:"footprint-bind",steps:[step]}));
    assert.equal(reply.ok,true,reply.error);
    const row=reply.result.rows[0];
    if (variant==="identical") {
      assert.equal(row.status,"completed",row.error);
      assert.deepEqual(row.reassigned,{from:"fp-alt",to:"fp-alt-r"});
      assert.equal(reply.result.verification.state,"verified",JSON.stringify(reply.result.verification));
    } else {
      assert.equal(row.status,"uncertain");
      assert.match(row.error,variant==="different"?/pads differ/:/footprint readback mismatch/);
      assert.notEqual(reply.result.verification.state,"verified");
    }
    assert.deepEqual(env.log.pcbCalls,[]);
  }
});

// Wave-2 slices add tests/ext_*.test.js files; they load here so this file never needs editing.
for (const name of fs.readdirSync(__dirname).filter(n=>/^ext_.+\.test\.js$/.test(n)).sort()) require("./"+name);
