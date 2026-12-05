import numpy as np
from numba import njit


@njit(cache=True, nogil=True)
def ranked_indices(scores, count, keep_flat_order=False):
    """Return the leading indices with the C++ solvers' midpoint-pivot tie order."""
    order = np.arange(len(scores))
    if keep_flat_order and scores.min() == scores.max():
        return order[:count]
    ranges = [(0, len(order) - 1)]
    while ranges:
        first, last = ranges.pop()
        left, right = first, last
        pivot = scores[order[(first + last) // 2]]
        while left <= right:
            while scores[order[left]] > pivot:
                left += 1
            while scores[order[right]] < pivot:
                right -= 1
            if left <= right:
                order[left], order[right] = order[right], order[left]
                left += 1
                right -= 1
        if left < last and left < count:
            ranges.append((left, last))
        if first < right:
            ranges.append((first, right))
    return order[:count]
