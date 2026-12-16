"""Time the same nearest-copper workload with and without the layer index."""
import json
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter

import shapely
from core import copy_project, load
from geometry import BoardGeometry
from routing import _RoutingView


def profile(source, repeats=5, count=256):
    with tempfile.TemporaryDirectory() as root:
        board = load(copy_project(source, Path(root)/"base"))
        start = perf_counter()
        geom = BoardGeometry(_RoutingView(board))
        build = perf_counter() - start
        tracks = sorted((t.m_Uuid.AsString(), t.GetLayer(), tuple(t.GetStart()))
                        for t in board.GetTracks() if t.GetClass() == "PCB_TRACK")
        samples = [(geom._index[layer], shapely.Point(point)) for _,layer,point in
                   tracks[::max(1,len(tracks)//count)][:count]]
        if not samples:
            raise ValueError("No straight tracks")

        def measure(indexed):
            start = perf_counter()
            results = []
            for index, point in samples:
                if indexed:
                    features = index.nearby(point, 100000)
                else:
                    hits = shapely.dwithin(index.tree.geometries,point,index.reach+100000)
                    features = (index.features[j] for j in hits.nonzero()[0])
                results.append(sorted(map(id,features)))
            return perf_counter()-start, results

        times = {True: [], False: []}
        for n in range(repeats):
            for indexed in (bool(n%2),not n%2):
                elapsed, result = measure(indexed)
                times[indexed].append(elapsed)
                if indexed == bool(n%2):
                    first = result
                elif first != result:
                    raise RuntimeError("Index and linear scan disagree")
        return dict(samples=len(samples), repeats=repeats, build_s=build, indexed_s=times[True],
                    linear_s=times[False], speedup=median(times[False])/median(times[True]))


if __name__ == "__main__":
    print(json.dumps(profile(Path(sys.argv[1]))))
