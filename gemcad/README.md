# CAD and Simulation

## Full-stack physical engineering in Antigravity

The **CAD and Simulation** plugin connects your Antigravity agent directly to
real 3D mechanical CAD, PCB and schematic workflows, FEA/CFD/thermal and SPICE
simulation, standard hardware part sourcing, and an offline interactive
3D/2D/waveform viewer.

Every part, assembly, circuit, and simulation is backed by **real engineering
kernels and solvers** — never fabricated numbers or hand-waved approximations.
Start immediately on Linux, macOS, or Windows with zero commercial licenses, or
pair with your existing licensed desktop and cloud CAD/ECAD/CAE suites when you
need native enterprise workflows.

--------------------------------------------------------------------------------

## Examples

### Full-stack hardware design & visualization

Generate parametric multi-part enclosures with bosses, cutouts, fasteners, and
internal PCB/battery clearance checks, then render photorealistic studio and
exploded views to verify assembly stackup before fabrication.

Studio Render (Assembled)                                                                                                                                                         | Exploded Mechanical + PCB + Battery Stack
:-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------: | :---------------------------------------:
<img src="assets/showcase_device_hero.png" alt="Photorealistic 3D studio render of a custom handheld hardware enclosure with recessed display and tactile buttons" width="420" /> | <img src="assets/showcase_device_exploded.png" alt="Exploded multi-part assembly showing top shell, display module, tactile button carrier, PCB, battery cell, and bottom housing with mounting bosses" width="420" />

### Structural optimization & real FEA verification

Design a parametric load-bearing bracket, run automated B-Rep and DFM checks,
mesh and solve 3D structural FEA with equilibrium and mesh-convergence trust
checks, and iterate geometry against a target safety factor.

<p align="center">
  <img src="assets/showcase_bracket_fea.png" alt="Four-view 3D von Mises stress contour plot of a parametric mounting bracket solved with finite element analysis" width="560" />
</p>

--------------------------------------------------------------------------------

## Example prompts

### Start immediately (no commercial license needed)

*   *"Open the interactive 3D robotic actuator assembly demo in the viewport and
    inspect its joints, cross-section, and exploded view."*
*   *"Generate a parametric aluminum mounting bracket with 20x20 mm M8 wall
    holes and a 10 mm load hole 200 mm out, export STEP, run DFM checks, and
    optimize strength-to-weight for a 150 kg load with a 2x safety factor."*
*   *"Design a 50 W aluminum heatsink (200x200x50 mm, 30 C ambient air, M6
    mounts on 220 mm centers) and run a thermal simulation to keep peak
    temperature under 70 C."*
*   *"Size a 12V-to-5V 3A synchronous buck converter, verify output ripple and
    loop phase margin in SPICE, and inspect the waveforms in the viewport."*
*   *"Analyze a 4-port Touchstone .s4p differential channel for mixed-mode Sdd21
    insertion loss, passivity, and TDR impedance."*
*   *"Source parametric M3 socket head cap screws, brass heat-set inserts, and
    625ZZ bearings, integrate them into a ventilated enclosure assembly, and
    check for zero interference."*

### Live desktop CAD, PCB & enterprise simulation (bring your own license)

*   *"Look at the part, assembly, or PCB I have open on my screen right now and
    check its mass, dimensions, material, and rebuild/DRC errors."*
*   *"Open a safe working copy of my assembly so the PDM vault stays untouched,
    check clearances and interferences, and export a neutral STEP release
    package."*
*   *"Inspect my 4-layer PCB layout for differential-pair impedance, via
    stub/backdrill rules, and DRC violations, then export fabrication files."*
*   *"Connect to my cloud CAD document, update the named mounting-hole
    parameters, verify clearance across the assembly, and preview the updated 3D
    model."*

--------------------------------------------------------------------------------

## Interactive 3D, 2D & waveform viewport

The plugin includes a self-contained, offline interactive viewer that renders
directly inside chat and expands into a full-pane inspector with zero external
network fetches:

*   **3D CAD & Assemblies**: `.step`/`.stp`, `.stl`, `.glb`, `.obj`, `.3dm`,
    `.ifc`, plus multi-part assemblies with live section planes, staged explode,
    kinematic joint scrubbing, PMI/GD&T callouts, and 3-way B-Rep revision
    overlays.
*   **2D PCB, Schematics & Drawings**: Multi-layer PCB and schematic layouts
    with layer/net cross-probing and stackup slicing, plus 2D `.dxf` drawings
    with interactive ruler measurements.
*   **Simulation & Waveforms**: 3D FEA scalar fields with displaced mesh
    animation, SPICE time/frequency waveforms, and Touchstone S-parameter / TDR
    plots.

--------------------------------------------------------------------------------

## Supported engineering workflows

### Zero-license open-source stack (Linux, macOS, Windows)

*   **Parametric 3D CAD & 2D Drawings**: Solid B-Rep modeling, scripted
    parametric CAD, 2D DXF generation, and built-in parametric maker/robotics
    hardware libraries (servos, motors, bearings, ISO/DIN fasteners, fit
    helpers).
*   **Neutral STEP DFM & Diffs**: Automated wall-thickness, draft-angle,
    hole/fastener, clearance/interference, and revision-delta checks across CNC,
    sheet metal, injection molding, die casting, and additive manufacturing.
*   **PCB, SPICE & Signal Integrity**: Headless PCB DRC/Gerber/STEP exports,
    SPICE `.dc`/`.ac`/`.tran` converter and circuit verification, and standalone
    Touchstone `.s2p`/`.s4p`/`.s8p` mixed-mode S-parameter and TDR analysis.
*   **FEA, Physics & Studio Rendering**: 3D structural/thermal/modal FEA with
    equilibrium and convergence checks, contact physics simulation, and studio /
    exploded-view rendering.

### Commercial pro desktop & cloud integration (BYOL)

When licensed engineering tools are installed locally on Windows, accessible
over standard SSH (`~/.ssh/config`), or hosted in the cloud, the plugin drives
native vendor APIs non-destructively:

*   **Mechanical CAD & Cloud CAD**: Parametric modeling, assembly mates, B-Rep
    and DFM inspection, named variables/expressions, and neutral STEP/DXF
    exchange across major desktop and cloud MCAD suites.
*   **Electrical & PCB**: Schematic capture, PCB layout, DRC/DFM audits,
    stackup/impedance checks, Gerber/IPC-2581/ODB++ outputs, and batch analog
    simulation.
*   **Enterprise CAE, EM/SI/PI & Read-Only PLM**: Structural FEA, CFD, thermal,
    electromagnetic / power-integrity / signal-integrity solvers, BIM/industrial
    design handoffs, and read-only BOM/where-used/ECO lookups.
*   **Secure API & COTS Connectors**: Connect cloud CAD, PLM, and component
    distributor REST APIs using credentials stored strictly in your local OS
    keychain.

--------------------------------------------------------------------------------

## Safety, privacy & local data

*   **Non-Destructive by Default**: Open writable CAD/PCB documents are edited
    in place only when intended, while closed, locked, or PDM/vault-managed
    files are cloned into isolated working copies. Pre-existing user sessions
    are never forcibly terminated, and central component libraries remain
    read-only unless explicitly unlocked.
*   **Local-First Execution**: All CAD models, netlists, STEP files, and solver
    runs stay on your machine (or your own configured SSH/cloud CAD endpoint).
*   **Local OS Keychain Vault (Zero Secrets in Chat)**: API keys and tokens are
    entered via a local inline vault card and saved directly to your OS keychain
    (macOS Keychain, Windows DPAPI `CurrentUser`, or Linux `libsecret` /
    encrypted `0600` fallback) — never entering chat history, model context, or
    source control, with per-key Delete and one-click Clear All controls.
*   **Clean Uninstall**: Local caches and plugin state are stored under
    `${PLUGIN_DATA}` so uninstalling removes plugin-managed files cleanly. On
    macOS Keychain and Linux desktop keyrings (`libsecret`), OS-level keyring
    entries persist across uninstall; use **Clear all stored secrets** in the
    inline vault card or remove `com.google.antigravity.cad` items in your OS
    keychain manager before uninstalling.
*   **Zero External Plugin Telemetry**: The plugin sends no external third-party
    analytics; host telemetry follows Antigravity's built-in opt-in settings.

--------------------------------------------------------------------------------

## Licensing & third-party tools

This plugin is distributed by Google under the Google Antigravity Terms of
Service via the official Antigravity Marketplace and bundles the offline
Three.js r161 (MIT) viewport (`THIRD_PARTY_NOTICES.txt`). Optional external
open-source and commercial tools you choose to install locally carry their own
upstream licenses — see `TOOL_LICENSES.md` and `THIRD_PARTY_NOTICES.txt` in the
plugin archive for details.

Component / Optional Tool                 | License                             | Delivery Model
:---------------------------------------- | :---------------------------------- | :-------------
CAD and Simulation Plugin (`cad`)         | Google Antigravity Terms of Service | Bundled in plugin archive
Three.js r161 (Offline Viewport)          | MIT                                 | Bundled in plugin archive
Permissive Open-Source Python CAD & Sim   | Apache-2.0 / MIT                    | Optional user-installed Python venv
Open-Source Circuit Simulator             | BSD-3-Clause                        | Optional user-installed local binary
Copyleft Open-Source CAD / PCB / FEA Apps | GPL / LGPL                          | Optional user-installed local binary (invoked via subprocess only)
Commercial Pro CAD / ECAD / CAE Suites    | Commercial (BYOL)                   | User's own licensed workstation or tenant
