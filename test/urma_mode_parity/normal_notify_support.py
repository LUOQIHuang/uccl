"""Matched four-thread/eight-lane Normal notification plan."""
MODES=[('write',0,False),('fadd',1,False),('write_fadd',2,False),('gpu_flag',2,True)]
def points(geometries,repeat=1):
    order=MODES[repeat-1:]+MODES[:repeat-1]
    return [dict(label=g['label']+'_'+name,geometry=g,operation=op,visible=visible,
                 window=1,messages=8,fadd=op!=0,observation='flag' if visible else 'cqe',direction='bidir',local=False)
            for g in geometries for name,op,visible in order]


WRITE_GEOMETRIES = [
    dict(label=f'write_{size}', bytes=size, src_mod=0, dst_mod=0)
    for size in (459264, 229888)
]


def write_isolation_points(repeat):
    plan = [dict(label=f"{g['label']}_{name}", geometry=g, operation=op, visible=False,
                 window=1, messages=8, fadd=op==2, observation='cqe', direction='bidir', local=False)
            for g in WRITE_GEOMETRIES for name, op in (('only', 0), ('fadd', 2))]
    orders = {1: (0, 1, 2, 3), 2: (3, 2, 1, 0), 3: (2, 0, 3, 1)}
    return [plan[i] for i in orders[repeat]]
