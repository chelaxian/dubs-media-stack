"""Voice scores with headroom for RU evidence and per-series preferences."""
MAX_STUDIOS = 23
# Two independent Russian evidence formats can contribute 100 points each.
RU_EVIDENCE_HEADROOM = 200
PERSONAL_BONUS = 1 << 29
RU_VETO = -(1 << 30)

def scores(order):
    if len(order) < 3 or len(order) > MAX_STUDIOS or len(set(order)) != len(order):
        raise ValueError('Invalid studio order')
    result = {}
    for i, name in enumerate(order):
        if i == len(order)-1: result[name] = 0
        elif i == len(order)-2: result[name] = 1
        else: result[name] = (RU_EVIDENCE_HEADROOM + 2) << (len(order)-3-i)
    return result
