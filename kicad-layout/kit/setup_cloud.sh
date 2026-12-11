#!/usr/bin/env bash
# One-time environment setup for a Linux (Ubuntu 24.04) workspace: KiCad 10 CLI + pcbnew python,
# KiCadRoutingTools (router CLI), and the Python deps the kit uses. Idempotent.
set -e
if ! command -v kicad-cli >/dev/null || ! kicad-cli version | grep -q '^10'; then
  curl -sS "https://keyserver.ubuntu.com/pks/lookup?op=get&search=0xFDA854F61C4D0D9572BB95E5245D5502FAD7A805" | gpg --dearmor > /usr/share/keyrings/kicad.gpg
  echo "deb [signed-by=/usr/share/keyrings/kicad.gpg] https://ppa.launchpadcontent.net/kicad/kicad-10.0-releases/ubuntu noble main" > /etc/apt/sources.list.d/kicad.list
  apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q --no-install-recommends kicad librsvg2-bin
fi
command -v rsvg-convert >/dev/null || apt-get install -y -q librsvg2-bin
pip install --break-system-packages -q scipy shapely sexpdata pillow numpy
KRT=${KRT:-$HOME/krt}
if [ ! -d "$KRT" ]; then git clone -q https://github.com/drandyhaas/KiCadRoutingTools.git "$KRT"; fi
( cd "$KRT" && git fetch -q --tags && git checkout -q "${KRT_TAG:-v0.22.1}" && python3 build_router.py >/dev/null && echo "KiCadRoutingTools $(cat VERSION) ready at $KRT" )
python3 -c "import pcbnew;print('pcbnew', pcbnew.GetBuildVersion())"
