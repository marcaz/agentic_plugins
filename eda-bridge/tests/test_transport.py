"""Exercise the packaged extension over isolated loopback ports with a synthetic PCB."""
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
import server
import workflow


EDITOR = r"""
const vm = require("node:vm");
const fs = require("node:fs");
let ws;
const line = {PrimitiveId:"x", Net:"A", PrimitiveLock:false, StartX:1, StartY:2, EndX:3, EndY:4};
const empty = {getAll:()=>[]};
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
  sch_Netlist:{getNetlist:type=>type+" net data"},
  pcb_Drc:{check:()=>[]}
};
const ctx = vm.createContext({eda,setTimeout,clearTimeout,setInterval:()=>1});
vm.runInContext(fs.readFileSync(0,"utf8"),ctx);
ctx.edaEsbuildExportName.activate();
"""


@unittest.skipUnless(shutil.which("node"), "requires Node with built-in WebSocket")
class Transport(unittest.TestCase):
    def test_schematic(self):
        self.exercise(1)

    def test_package(self):
        self.exercise(3)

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
            with subprocess.Popen(["node","-e",EDITOR,url,str(doc_type)],stdin=subprocess.PIPE) as node:
                try:
                    node.stdin.write(source)
                    node.stdin.close()
                    sock, addr = listener.accept()
                    threading.Thread(target=server.serve_ws_client, args=(sock,addr), daemon=True).start()
                    for _ in range(100):
                        if server.BRIDGE.hello:
                            break
                        time.sleep(.02)
                    if doc_type == 1:
                        self.assertEqual(workflow.doctor(cli._http,cli.rpc)["state"],"schematic_ready")
                        self.assertEqual(workflow.schematic_netlist(cli.rpc,"EasyEDA")["netlist"],"EasyEDA net data")
                        with self.assertRaises(ValueError):
                            workflow.Reader(cli.rpc)
                        self.assertFalse(cli._http("/rpc",dict(op="call",path="sch_Netlist.setNetlist"))["ok"])
                        return
                    self.assertEqual(workflow.doctor(cli._http,cli.rpc)["state"],"ready")
                    def run(*argv):
                        return workflow.execute(cli.build_parser()[0].parse_args(argv),cli._http,cli.rpc)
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
