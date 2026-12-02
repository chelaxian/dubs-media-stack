"""Bounded superincreasing scores, one personal bonus and a hard RU veto."""
MAX_STUDIOS = 24
PERSONAL_BONUS = 1 << 25
RU_VETO = -(1 << 29)

def scores(order):
    if not order or len(order) > MAX_STUDIOS or len(set(order)) != len(order):
        raise ValueError('Invalid studio order')
    return {name: (0 if i == len(order)-1 else 1 << (len(order)-2-i))
            for i, name in enumerate(order)}
