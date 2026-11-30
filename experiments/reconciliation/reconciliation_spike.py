"""Bounded, non-authoritative alignment spike for synthetic fixtures only.

Inputs are chronological (timestamp, sender, exact parsed content) tuples from
one owner-selected conversation. Indices are local observations, NOT IDs.
No persistence, deletion, edit acceptance or production identity guarantee.
"""


def propose(previous, incoming):
    n, m = len(previous), len(incoming)
    if n > 1000 or m > 1000:
        raise ValueError('synthetic alignment bound exceeded')
    for rows in (previous, incoming):
        if any(a[0] > b[0] for a, b in zip(rows, rows[1:])):
            raise ValueError('chronological order required')
    if not previous:
        return [('new', ()) for _ in incoming]

    # Forward and backward LCS lengths. A pair is feasible if it belongs to
    # at least one maximum ordered exact alignment. A row can be skipped if
    # a maximum alignment exists across that row without matching it.
    f = [[0] * (m + 1) for _ in range(n + 1)]
    b = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n):
        for j in range(m):
            f[i+1][j+1] = max(f[i][j+1], f[i+1][j],
                f[i][j] + int(previous[i] == incoming[j]))
    for i in range(n-1, -1, -1):
        for j in range(m-1, -1, -1):
            b[i][j] = max(b[i+1][j], b[i][j+1],
                b[i+1][j+1] + int(previous[i] == incoming[j]))
    optimum = f[n][m]
    result = []
    for j, row in enumerate(incoming):
        feasible = tuple(i for i in range(n) if previous[i] == row
                         and f[i][j] + 1 + b[i+1][j+1] == optimum)
        skippable = any(f[i][j] + b[i][j+1] == optimum
                        for i in range(n+1))
        if len(feasible) == 1 and not skippable:
            result.append(('match', feasible))
            continue
        collisions = tuple(i for i, old in enumerate(previous)
                           if old[:2] == row[:2])
        if collisions:
            result.append(('conflict', collisions))
        elif row[0] > previous[-1][0]:
            result.append(('new', ()))
        else:
            result.append(('conflict', ()))  # historical row needs anchors
    # Backfill proposals only between uniquely aligned neighbors. Never
    # classify missing prior observations as deletions.
    anchors = [j for j, (kind, _) in enumerate(result) if kind == 'match']
    for j, (kind, candidates) in enumerate(result):
        if kind == 'conflict' and not candidates and anchors and anchors[0] < j < anchors[-1]:
            result[j] = ('new', ())
    return result
