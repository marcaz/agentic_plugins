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
