"""Exercise the packaged extension over isolated loopback ports with synthetic editors."""
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

import eda_client as cli
import automation
from test_engineering import spec as example_spec
import server
import workflow


EDITOR = r"""
const vm = require("node:vm");
const fs = require("node:fs");
let ws;
const line = {PrimitiveId:"x", Net:"A", PrimitiveLock:false, StartX:1, StartY:2, EndX:3, EndY:4};
const empty = {getAll:()=>[]};
const parts={}, wires={};
const exported=()=>JSON.stringify({projectId:"project",components:{}});

const eda = {
  sys_WebSocket:{
    register(id,uri,receive,open) {
      ws=new WebSocket(process.argv[1]);
      ws.onopen=open;
      ws.onmessage=receive;
    },
    close(){}, send(id,text){ws.send(text);}
  },
  dmt_SelectControl:{getCurrentDocumentInfo:()=>({uuid:"board",documentType:Number(process.argv[2]),parentProjectUuid:"project",tabId:"tab"})},
  dmt_Project:{getCurrentProjectInfo:()=>({uuid:"project"})},
  sys_Environment:{getEditorCurrentVersion:()=>"fake"},
  sys_Dialog:{showConfirmationMessage(text,title,yes,no,cb){cb(true);}},
  pcb_PrimitiveLine:{getAll:()=>[line],get:()=>line,modify(id,{net}){line.Net=net;}},
  pcb_PrimitiveArc:empty,pcb_PrimitiveVia:empty,pcb_PrimitivePour:empty,pcb_PrimitivePoured:empty,
  pcb_PrimitiveComponent:empty,pcb_PrimitivePad:empty,pcb_Net:{getAllNetsName:()=>["A","B"]},
  sch_Netlist:{getNetlist:type=>type==="EasyEDA"?exported():type+" net data"},
  sch_PrimitiveComponent:{
    getAll:()=>Object.values(parts), get:id=>parts[id],
    create(Component,X,Y,SubPartName,Rotation,Mirror) {
      return parts.p={PrimitiveId:"p",Component,X,Y,SubPartName,Rotation,Mirror};
    },
    modify(id,{designator}) {parts[id].Designator=designator;return parts[id];}
  },
  sch_PrimitiveWire:{
    getAll:()=>Object.values(wires),get:id=>wires[id],
    create(Line,Net) {return wires.w={PrimitiveId:"w",Line,Net};},
    modify(id,{net}) {wires[id].Net=net;return wires[id];}
  },
  pcb_Drc:{check:()=>[]}
};
if (Number(process.argv[2])>=9) {
  eda.dmt_SelectControl.getCurrentDocumentInfo=()=>({uuid:"board",documentType:1,parentProjectUuid:"project",tabId:"tab"});
  const page={uuid:"board",name:"Primary",parentSchematicUuid:"main"};
  eda.dmt_Schematic={getAllSchematicsInfo:()=>[{uuid:"main",name:"Main",parentProjectUuid:"project",page:[page]}],
    getAllSchematicPagesInfo:()=>[page]};
  eda.dmt_EditorControl={waitForDocumentReady:()=>true};
  eda.sch_Drc={check:()=>[]};
  for (const name of ["Text","Bus","Arc","Circle","Polygon","Rectangle","Object","GenericPort","Attribute"])
    eda["sch_Primitive"+name]=empty;
  for (const [id,x] of [["U1",-20],["R1",200]]) parts[id]={PrimitiveId:id,Designator:id,ComponentType:"part",X:x,Y:0,
    Rotation:0,Mirror:false,Component:{uuid:"dev",libraryUuid:"lib"}};
  eda.sch_PrimitiveComponent.getAllPinsByPrimitiveId=id=>[{PinNumber:"1",X:id==="U1"?0:180,Y:0,NoConnected:false}];
  eda.sch_Primitive={getPrimitivesBBox:([id])=>({minX:parts[id].X-10,minY:-10,maxX:parts[id].X+10,maxY:10})};
  eda.sch_Netlist.getNetlist=()=>JSON.stringify({projectId:"project",components:Object.fromEntries(
    Object.keys(parts).map(id=>[id,{props:{Designator:id},pinInfoMap:{1:{number:"1",net:wires.w?.Net || ""}}}]))});
}
if (process.argv[2]==="10") {
  const d=JSON.parse(process.argv[3]), tabs=eda.dmt_Schematic.getAllSchematicPagesInfo();
  let active="board";
  eda.lib_Device={get:()=>d.item};
  eda.lib_Footprint={getGeometry:()=>d.footprint};
  eda.lib_Symbol={getGeometry:()=>d.symbols[0]};
  eda.dmt_SelectControl.getCurrentDocumentInfo=()=>({uuid:active,documentType:1,parentProjectUuid:"project",tabId:active});
  eda.dmt_EditorControl={waitForDocumentReady:()=>true,openDocument:id=>id,activateDocument(id){active=id;return true;}};
  eda.dmt_Schematic={getAllSchematicsInfo:()=>[{uuid:"main",name:"Main",parentProjectUuid:"project",page:tabs}],
    getAllSchematicPagesInfo:()=>tabs,
    createSchematicPage(parentSchematicUuid){tabs.push({uuid:"second",name:"Sheet",parentSchematicUuid});return "second";},
    modifySchematicPageName(id,name){tabs[1].name=name;return true;}};
  const page=id=>["U1","R1","OUT"].includes(id)?"board":"second";
  const cls=eda.sch_PrimitiveComponent;
  cls.getAll=()=>Object.values(parts).filter(c=>page(c.PrimitiveId)===active);
  const create=cls.create;
  cls.create=(...args)=>Object.assign(create(...args),{ComponentType:"part",Symbol:d.symbols[0],Footprint:d.footprint});
  cls.createNetPort=(Direction,Net,X,Y,Rotation,Mirror)=>parts[Direction]={Direction,Net,X,Y,Rotation,Mirror,
    ComponentType:"netport",PrimitiveId:Direction};
  cls.createNetFlag=(Identification,Net,X,Y,Rotation,Mirror)=>parts.flag={Identification,Net,X,Y,Rotation,Mirror,
    ComponentType:"netflag",PrimitiveId:"flag"};
  const pins=cls.getAllPinsByPrimitiveId;
  cls.getAllPinsByPrimitiveId=id=>id==="p"?d.symbols[0].pins.map(p=>({PinName:p.pinName,PinNumber:p.pinNumber,
    X:p.x+100,Y:p.y,NoConnected:p.pinName==="NC"})):pins(id);
  eda.sch_Netlist.getNetlist=()=>JSON.stringify({projectId:"project",components:Object.fromEntries(
    Object.values(parts).filter(c=>c.ComponentType==="part").map(c=>[c.PrimitiveId,{props:{Designator:c.Designator},
      pinInfoMap:Object.fromEntries(cls.getAllPinsByPrimitiveId(c.PrimitiveId).map(p=>[p.PinNumber,{number:p.PinNumber,
        net:Object.values(parts).find(m=>m.Net && m.X===p.X)?.Net || ""}]))}]))});
}
const ctx = vm.createContext({eda,setTimeout,clearTimeout,setInterval:()=>1});
vm.runInContext(fs.readFileSync(0,"utf8"),ctx);
ctx.edaEsbuildExportName.activate();
"""


@unittest.skipUnless(shutil.which("node"), "requires Node with built-in WebSocket")
class Transport(unittest.TestCase):
    def test_schematic(self):
        self.exercise(1)

    def test_multi_sheet(self):
        self.exercise(10)

    def test_project(self):
        self.exercise(9)

    def test_package(self):
        self.exercise(3)

    def test_build_is_byte_identical(self):
        import build_eext
        with tempfile.TemporaryDirectory() as temp, patch("builtins.print"):
            first, second = Path(temp, "a.eext"), Path(temp, "b.eext")
            build_eext.main(str(first))
            build_eext.main(str(second))
            self.assertEqual(first.read_bytes(), second.read_bytes())
            self.assertEqual(first.read_bytes(), Path("fc_eda_bridge.eext").read_bytes())

    def exercise(self, doc_type):
        with zipfile.ZipFile("fc_eda_bridge.eext") as package:
            source = package.read("dist/index.js")
            self.assertEqual(source, Path("extension/dist/index.js").read_bytes())
            self.assertEqual(package.read("extension.json"), Path("extension/extension.json").read_bytes())
        with (socket.socket() as listener, server.ThreadingHTTPServer(("127.0.0.1",0),server.Http) as http,
              patch.object(server,"BRIDGE",server.Bridge()), patch.object(server,"log"),
              patch.object(server,"HTTP_PORT",http.server_port),
              patch.object(cli,"HTTP",f"http://127.0.0.1:{http.server_port}"),
              patch.dict(os.environ,FC_BRIDGE_TOKEN="synthetic"), tempfile.TemporaryDirectory() as temp):
            listener.bind(("127.0.0.1",0))
            listener.listen(1)
            listener.settimeout(5)
            threading.Thread(target=http.serve_forever, daemon=True).start()
            self.addCleanup(http.shutdown)
            url = f"ws://127.0.0.1:{listener.getsockname()[1]}"
            with subprocess.Popen(["node","-e",EDITOR,url,str(doc_type),json.dumps(example_spec()["parts"][0]["device"])],stdin=subprocess.PIPE) as node:
                try:
                    node.stdin.write(source)
                    node.stdin.close()
                    sock, addr = listener.accept()
                    threading.Thread(target=server.serve_ws_client, args=(sock,addr), daemon=True).start()
                    for _ in range(100):
                        if server.BRIDGE.hello:
                            break
                        time.sleep(.02)
                    def run(*argv):
                        return workflow.execute(cli.build_parser()[0].parse_args(argv),cli._http,cli.rpc)
                    if doc_type in (9,10):
                        def auto(*args):
                            return automation.run(cli.build_parser()[0].parse_args(args), cli.rpc)
                        def write(name,data):
                            dest = Path(temp)/name
                            dest.write_text(json.dumps(data),encoding="utf-8")
                            return str(dest)
                        self.assertEqual(auto("schematic-scan")["pages"][0]["id"],"board")
                        snapshot = auto("schematic-snapshot")
                        self.assertEqual(snapshot["coverage"],"complete",snapshot)
                        recovery = str(Path(temp)/"backup.zip")
                        with zipfile.ZipFile(recovery,"w") as archive:
                            archive.writestr("backup.epru",'{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"board"}|')
                        restored = dict(snapshot,project="restored",recovery=automation.archive(recovery)[0])
                        before = write("before.json",auto("recovery-certify",write("raw",snapshot),write("copy",restored),recovery))
                        if doc_type == 10:
                            request = example_spec()
                            request.pop("existing")
                            request["parts"][0].update(ref="U2",page="@new",x=100,y=0)
                            request["requirements"][0]["ref"]="U2"
                            request.update(newPages=[dict(id="@new",name="Interface",schematic="main")],
                                connections=[],ports=[dict(page="board",x=0,y=0,net="IN",direction="OUT"),
                                                      dict(page="@new",x=90,y=0,net="IN",direction="IN")],
                                flags=[dict(page="@new",x=110,y=0,net="GND",flag="Ground")])
                            plan = write("plan",auto("project-plan",before,write("spec",request)))
                            journal = str(Path(temp)/"journal")
                            result = auto("project-apply",before,plan,"--recovery",recovery,"--original",
                                          write("original",dict(snapshot,project="original")),"--journal",journal)
                            self.assertEqual(result["outcome"],"verified",str(result)[:700])
                            self.assertEqual(auto("recovery-inspect",journal)["completed"],list(range(5)))
                            self.assertEqual(len(result["snapshot"]["pages"]),2)
                            return
                        plan = write("plan",auto("schematic-connect",before,"board","U1.1","R1.1","TX"))
                        svg = str(Path(temp)/"preview.svg")
                        auto("circuit-preview",before,plan,"--out",svg)
                        self.assertIn("<svg",Path(svg).read_text(encoding="utf8"))
                        journal = str(Path(temp)/"journal")
                        args = ("project-apply",before,plan,"--recovery",recovery,"--journal")
                        result = auto(*args,journal)
                        self.assertEqual(result["outcome"],"verified",result)
                        self.assertEqual(result["snapshot"]["pages"][0]["wires"][0]["net"],"TX")
                        with self.assertRaises(ValueError):
                            auto(*args,journal+"2")
                        return
                    if doc_type == 1:
                        report = workflow.doctor(cli._http,cli.rpc,expect_project="project")
                        self.assertEqual(report["state"],"schematic_ready")
                        self.assertEqual(report["writeAuth"],{"tokenPresent":True,"serverAccepts":True,"writesEnabled":True})
                        self.assertTrue(report["project"]["matches"])
                        self.assertEqual(report["handshake"]["source"],"connect-time")
                        self.assertEqual(workflow.schematic_netlist(cli.rpc,"PADS")["netlist"],"PADS net data")
                        with self.assertRaises(ValueError):
                            workflow.Reader(cli.rpc)
                        self.assertFalse(cli._http("/rpc",dict(op="call",path="sch_Netlist.setNetlist"))["ok"])
                        target = Path(temp)/"preview.json"
                        recovery = Path(temp)/"sheet.zip"
                        with zipfile.ZipFile(recovery,"w") as archive:
                            archive.writestr("backup.epru",'{"type":"DOCHEAD"}||{"docType":"SCH_PAGE","uuid":"board"}|')
                        for action in [
                            ("schematic-place","lib","device","10","-20","--designator","R1"),
                            ("schematic-wire","SIGNAL","10","10","20","10"),
                            ("schematic-rename","SIGNAL","CLK"),
                        ]:
                            plan = run(*action)
                            target.write_text(json.dumps(plan),encoding="utf-8")
                            with patch.dict(os.environ,FC_BRIDGE_TOKEN=""):
                                with self.assertRaises(SystemExit):
                                    run("apply",str(target),"--recovery",str(recovery))
                            result = run("apply",str(target),"--recovery",str(recovery))
                            self.assertEqual(result["outcome"],"completed",result)
                            with self.assertRaises((ValueError,SystemExit)):
                                run("apply",str(target),"--recovery",str(recovery))
                        wires = cli.rpc("call",path="sch_PrimitiveWire.getAll",args=[])
                        self.assertEqual(wires[0]["Net"],"CLK")
                        return
                    self.assertEqual(workflow.doctor(cli._http,cli.rpc)["state"],"ready")
                    self.assertEqual(run("drc")["outcome"],"clean")
                    plan = run("retag","A","B")
                    target = Path(temp)/"plan.json"
                    target.write_text(json.dumps(plan),encoding="utf-8")
                    recovery = Path(temp)/"backup.zip"
                    with zipfile.ZipFile(recovery,"w") as archive:
                        archive.writestr("backup.epru",'{"type":"DOCHEAD"}||{"docType":"PCB","uuid":"board"}|')
                    with patch.dict(os.environ,FC_BRIDGE_TOKEN=""):
                        with self.assertRaises(SystemExit):
                            run("apply",str(target),"--recovery",str(recovery))
                    self.assertEqual(run("apply",str(target),"--recovery",str(recovery))["outcome"],"completed")
                    self.assertEqual(workflow.Reader(cli.rpc).dump()["lines"][0]["Net"],"B")
                    with self.assertRaises(ValueError):
                        run("apply",str(target),"--recovery",str(recovery))
                finally:
                    node.terminate()
                    http.shutdown()


class Origin(unittest.TestCase):
    def test_desktop_origin_is_process_bound(self):
        with patch.dict(os.environ, ProgramFiles="apps", FC_BRIDGE_WS_ORIGIN=""):
            origin = "https://pro.easyeda.com"
            with patch.object(server, "windows_peer_image", return_value="browser.exe"):
                self.assertFalse(server.trusted_origin(None, origin))
            with patch.object(server, "windows_peer_image", return_value=os.path.join(
                    "apps", "easyeda-pro", "easyeda-pro.exe")):
                self.assertTrue(server.trusted_origin(None, origin))
                self.assertFalse(server.trusted_origin(None, origin + ".example"))

    @unittest.skipUnless(os.name == "nt", "Windows executable check")
    def test_loopback_owner(self):
        import sys
        with socket.socket() as listener:
            listener.bind(("127.0.0.1",0))
            listener.listen()
            with socket.create_connection(listener.getsockname()):
                peer, _ = listener.accept()
                with peer:
                    self.assertTrue(os.path.samefile(server.windows_peer_image(peer),sys.executable))
