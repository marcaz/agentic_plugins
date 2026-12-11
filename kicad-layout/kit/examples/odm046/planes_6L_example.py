import pcbnew,sys
src,dst=sys.argv[1],sys.argv[2]
b=pcbnew.LoadBoard(src); mm=pcbnew.FromMM; nets=b.GetNetsByName()
bb=b.GetBoardEdgesBoundingBox()
x0,y0,x1,y1=bb.GetX()/1e6-1,bb.GetY()/1e6-1,bb.GetRight()/1e6+1,bb.GetBottom()/1e6+1
def zone(net,layer,pts,prio,clr=0.2,name=''):
    z=pcbnew.ZONE(b); z.SetLayer(b.GetLayerID(layer)); z.SetNet(nets[net])
    o=z.Outline(); o.NewOutline()
    for x,y in pts: o.Append(mm(x),mm(y))
    z.SetAssignedPriority(prio); z.SetLocalClearance(mm(clr)); z.SetMinThickness(mm(0.2))
    z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL); z.SetZoneName(name or f'{net}_{layer}')
    z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_ALWAYS)
    b.Add(z)
full=[(x0,y0),(x1,y0),(x1,y1),(x0,y1)]
zone('GND','In1.Cu',full,0,0.2,'L2_GND_plane')
zone('GND','In4.Cu',full,0,0.2,'L5_GND_plane')
zone('VBAT','In3.Cu',full,0,0.3,'L4_VBAT_sheet')
zone('12V','In3.Cu',[(146.3,88.8),(157.3,88.8),(157.3,91.6),(156.3,91.6),(156.3,101.6),(158.0,101.6),(158.0,109.9),(146.3,109.9)],1,0.3,'L4_12V_island')
zone('5V','In3.Cu',[(158.6,103.3),(165.2,103.3),(165.2,110.6),(158.6,110.6)],1,0.3,'L4_5V_island')
# outer GND fill, lowest priority, below the reused power polygons
zone('GND','F.Cu',full,0,0.2,'F_GND_fill')
zone('GND','B.Cu',full,0,0.2,'B_GND_fill')
f=pcbnew.ZONE_FILLER(b); f.Fill(b.Zones())
pcbnew.SaveBoard(dst,b)
print('ok')
