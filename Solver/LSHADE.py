from math import atan, floor, log, pi, sqrt, tan
import numpy as np
from numba import njit

from Solver.Solver import Solver as _Solver
from Solver._random import _randint, _random, _random53, _random_open, _seed_rng
from Solver._ranking import ranked_indices


MEMORY_SIZE = 5
P_BEST_RATE = 0.11
ARC_RATE = 1.4


def _cxx_round(value):
    return int(floor(value + 0.5))


@njit(cache=True, nogil=True, error_model="numpy", boundscheck=False, fastmath={"contract"})
def _generate_children(population, fitness, n, archive, arc_n, memory_sf, memory_cr, p_num,
                       seed, children, parameters, sf_cdf0, rng_state):
    _seed_rng(rng_state, seed)
    dim = population.shape[1]
    total = n + arc_n
    pbest_indices = ranked_indices(fitness[:n], p_num)
    for i in range(MEMORY_SIZE):
        sf_cdf0[i] = 0.5 - atan(memory_sf[i] * 10.0) / pi
    has_normal = 0
    spare_normal = 0.0
    for target in range(n):
        period = _randint(rng_state, MEMORY_SIZE)
        mu_sf = memory_sf[period]
        mu_cr = memory_cr[period]
        if mu_cr < 0.0:
            cr = 0.0
        else:
            if has_normal:
                normal = spare_normal
                has_normal = 0
            else:
                radius_sq = 2.0
                while radius_sq >= 1.0 or radius_sq == 0.0:
                    u = 2.0 * _random(rng_state) - 1.0
                    v = 2.0 * _random(rng_state) - 1.0
                    radius_sq = u * u + v * v
                scale = sqrt(-2.0 * log(radius_sq) / radius_sq)
                normal = u * scale
                spare_normal = v * scale
                has_normal = 1
            cr = mu_cr + 0.1 * normal
            if cr > 1.0:
                cr = 1.0
            elif cr < 0.0:
                cr = 0.0

        cdf0 = sf_cdf0[period]
        sf = mu_sf + 0.1 * tan(pi * (cdf0 + (1.0 - cdf0) * _random_open(rng_state) - 0.5))
        if sf > 1.0:
            sf = 1.0

        pbest = pbest_indices[_randint(rng_state, pbest_indices.size)]
        r1 = _randint(rng_state, n - 1)
        r1 += r1 >= target
        lo = min(target, r1)
        hi = max(target, r1)
        r2 = _randint(rng_state, total - 2)
        r2 += r2 >= lo
        r2 += r2 >= hi
        forced = _randint(rng_state, dim)
        cr_threshold = np.uint64(cr * 9007199254740992.0)
        parent, elite, first = population[target], population[pbest], population[r1]
        second = archive[r2 - n] if r2 >= n else population[r2]
        child = children[target]
        for j in range(dim):
            value = parent[j]
            if j == forced or _random53(rng_state) < cr_threshold:
                value += sf * (elite[j] - value)
                value += sf * (first[j] - second[j])
                if value < 0.0:
                    value = 0.5 * parent[j]
                elif value > 1.0:
                    value = 0.5 * (1.0 + parent[j])
            child[j] = value
        parameters[0, target], parameters[1, target] = sf, cr


@njit(cache=True, nogil=True, error_model="numpy", boundscheck=False, fastmath={"contract"})
def _select_and_adapt(population, fitness, children, child_fitness, n, target, archive, arc_size,
                      arc_n, parameters, memory_sf, memory_cr, memory_pos, seed, rng_state):
    _seed_rng(rng_state, seed)
    sf_num = sf_den = cr_num = cr_den = 0.0
    dim = population.shape[1]
    peak = 0.0
    for i in range(n):
        peak = max(peak, child_fitness[i] - fitness[i])
    rescale = 0 < peak < 1e-100 or peak > 1e100
    for i in range(n):
        child_fit = np.maximum(-1e3, child_fitness[i])
        parent_fit = fitness[i]
        if child_fit >= parent_fit:
            if child_fit > parent_fit:
                if arc_n < arc_size:
                    archive_index = arc_n
                    arc_n += 1
                else:
                    archive_index = _randint(rng_state, arc_size)
                for j in range(dim):
                    archive[archive_index, j] = population[i, j]
                diff = child_fit - parent_fit
                if rescale:
                    diff /= peak
                sf, cr = parameters[0, i], parameters[1, i]
                sf_num += diff * sf * sf
                sf_den += diff * sf
                cr_num += diff * cr * cr
                cr_den += diff * cr
            for j in range(dim):
                population[i, j] = children[i, j]
            fitness[i] = child_fit

    if sf_den > 0.0:
        memory_sf[memory_pos] = sf_num / sf_den
        memory_cr[memory_pos] = cr_num / cr_den if cr_den > 0.0 else -1.0
        memory_pos = (memory_pos + 1) % MEMORY_SIZE

    if target < n:
        remove = n - target
        cutoff = np.partition(fitness[:n], remove - 1)[remove - 1]
        ties = remove - np.count_nonzero(fitness[:n] < cutoff)
        dst = 0
        for src in range(n):
            if fitness[src] < cutoff:
                continue
            if fitness[src] == cutoff and ties:
                ties -= 1
                continue
            if dst != src:
                fitness[dst] = fitness[src]
                for j in range(dim):
                    population[dst, j] = population[src, j]
            dst += 1
    return arc_n, memory_pos


class LSHADE(_Solver):
    def __init__(self, dim, MAX_EVALS, circuit=None):
        super().__init__(dim, MAX_EVALS)
        self.max_pop_size = self.dim * 18
        self.population_size = self.max_pop_size
        self.min_pop_size = 4
        shape = (self.max_pop_size, self.dim)
        self.population = np.empty(shape, dtype=self.dtype)
        self.rng.random(shape, dtype=self.dtype, out=self.population)
        self.fitness = np.empty(self.max_pop_size, dtype=self.dtype)
        self.arc_size = max(1, _cxx_round(self.max_pop_size * ARC_RATE))
        self.archive = np.empty((self.arc_size, self.dim), dtype=self.dtype)
        self.arc_ind_count = 0
        self.memory_sf = np.full(MEMORY_SIZE, 0.5, dtype=self.dtype)
        self.memory_cr = np.full(MEMORY_SIZE, 0.5, dtype=self.dtype)
        self.memory_pos = self.eval_count = 0
        self._children = np.empty(shape, dtype=self.dtype)
        self._parameters = np.empty((2, self.max_pop_size), dtype=self.dtype)
        self._sf_cdf0 = np.empty(MEMORY_SIZE, dtype=self.dtype)
        self._rng_state = np.empty(4, dtype=np.uint64)

    def ask(self):
        n = self.population_size
        if not self.eval_count:
            return self.population[:n]
        p_num = max(2, _cxx_round(n * P_BEST_RATE))
        _generate_children(
            self.population, self.fitness, n, self.archive, self.arc_ind_count, self.memory_sf, self.memory_cr,
            p_num, self.rng.bit_generator.random_raw() >> 1, self._children, self._parameters,
            self._sf_cdf0, self._rng_state,
        )
        return self._children[:n]

    def tell(self, x, fitness):
        n = self.population_size
        if not self.eval_count:
            self.population[:n] = x
            np.maximum(-1e3, fitness, out=self.fitness[:n])
            self.eval_count = n
            return

        self.eval_count += n
        target = max(self.min_pop_size, _cxx_round(
            (self.min_pop_size - self.max_pop_size) * self.eval_count / self.MAX_EVALS + self.max_pop_size
        ))
        self.arc_ind_count, self.memory_pos = _select_and_adapt(
            self.population, self.fitness, x, fitness, n, target, self.archive, self.arc_size,
            self.arc_ind_count, self._parameters, self.memory_sf, self.memory_cr,
            self.memory_pos, self.rng.bit_generator.random_raw() >> 1, self._rng_state,
        )
        if n > target:
            self.population_size = target
            self.arc_size = int(target * ARC_RATE)
            self.arc_ind_count = min(self.arc_ind_count, self.arc_size)
