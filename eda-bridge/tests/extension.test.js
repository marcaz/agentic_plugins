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
