import numpy as np
import torch
from numba import njit
from gpytorch.settings import max_cholesky_size
from torch.quasirandom import SobolEngine

from Solver.Solver import Solver as _Solver
from Solver._gp import MaternGP
from Solver._random import _randint, _random, _random53, _seed_rng


DEFAULT_TR_COUNT = 5
DEFAULT_BATCH_SIZE = 64
L_INIT = 0.8
L_MIN = 0.5**7
L_MAX = 1.6
TAU_SUCC = 3
N_TRAINING_STEPS = 50
MAX_CHOLESKY_SIZE = 2000
DTYPE = torch.float64


@njit(cache=True, nogil=True, error_model="numpy", boundscheck=False, fastmath={"contract"})
def _lhs(out, perm, lower, upper, seed, rng_state):
    _seed_rng(rng_state, seed)
    n, dim = out.shape
    for j in range(dim):
        for i in range(n):
            perm[i] = i
        for i in range(n - 1, 0, -1):
            k = _randint(rng_state, i + 1)
            perm[i], perm[k] = perm[k], perm[i]
        scale = (upper[j] - lower[j]) / n
        for i in range(n):
            out[i, j] = lower[j] + (perm[i] + _random(rng_state)) * scale


@njit(cache=True, nogil=True, error_model="numpy", boundscheck=False, fastmath={"contract"})
def _fill_candidates(best_x, lengthscale, length, lower, upper, sobol, seed, out):
    rows, dim = out.shape
    low, span = np.empty(dim), np.empty(dim)
    log_sum = 0.0
    for j in range(dim):
        log_sum += np.log(lengthscale[j])
    geometric_mean = np.exp(log_sum / dim)
    for j in range(dim):
        half = lengthscale[j] / geometric_mean * length * 0.5
        low[j] = max(lower[j], best_x[j] - half)
        span[j] = min(upper[j], best_x[j] + half) - low[j]
    if dim <= 20:
        for i in range(rows):
            for j in range(dim):
                out[i, j] = low[j] + sobol[i, j] * span[j]
        return
    rng_state = np.empty(4, dtype=np.uint64)
    _seed_rng(rng_state, seed)
    threshold = np.uint64((20.0 / dim) * 9007199254740992.0)
    for i in range(rows):
        changed = False
        for j in range(dim):
            if _random53(rng_state) <= threshold:
                out[i, j] = low[j] + sobol[i, j] * span[j]
                changed = True
            else:
                out[i, j] = best_x[j]
        if not changed:
            # The release uses randint(0, dim - 1) only for an empty mask.
            j = _randint(rng_state, dim - 1)
            out[i, j] = low[j] + sobol[i, j] * span[j]


@njit(cache=True, nogil=True, error_model="numpy", boundscheck=False, fastmath={"contract"})
def _select_candidates(samples, candidates, medians, stds, selected, selected_tr):
    batch_size = selected.shape[0]
    for k in range(batch_size):
        best, best_tr, best_value = 0, 0, -np.inf
        for tr, scores in enumerate(samples):
            row = scores[k]
            index = row.argmax()
            value = medians[tr] + stds[tr] * row[index]
            if value > best_value:
                best, best_tr, best_value = index, tr, value
        selected[k] = candidates[best_tr, best]
        selected_tr[k] = best_tr
        samples[best_tr][k+1:, best] = -np.inf


@njit(cache=True, nogil=True, error_model="numpy", boundscheck=False)
def _normalize(y, median, std):
    for i in range(y.size):
        y[i] = (y[i] - median) / std


@njit(cache=True, nogil=True, error_model="numpy", boundscheck=True, fastmath={"contract"})
def _update_tr(x, y, assignments, region, x_store, y_store, n_data, best_x, best_y, succ, fail, length, tau_fail):
    end, best_index = n_data, -1
    for i in range(x.shape[0]):
        if assignments[i] == region:
            if best_index < 0 or y[i] > y[best_index]:
                best_index = i
            x_store[end], y_store[end] = x[i], y[i]
            end += 1
    if best_index < 0:
        return end, best_y, succ, fail, length, False

    batch_best = y[best_index]
    if batch_best > best_y + 1e-3 * abs(best_y):
        succ += 1
        fail = 0
    else:
        succ = 0
        fail += end - n_data
    if batch_best > best_y:
        best_y = batch_best
        best_x[:] = x[best_index]
    if succ >= TAU_SUCC:
        length = min(length * 2.0, L_MAX)
        succ = 0
    if fail >= tau_fail:
        length *= 0.5
        fail = 0

    return end, best_y, succ, fail, length, True


class _TrustRegion:
    def __init__(self, x_init, y_init, lower, upper, capacity, candidate_count, tau_fail, device):
        self.dim = x_init.shape[1]
        self.lower = lower
        self.upper = upper
        self.candidate_count = candidate_count
        self.tau_fail = tau_fail
        self.device = device
        self.rng = np.random.default_rng()
        self._x_store = np.empty((capacity, self.dim), dtype=np.float64)
        self._y_store = np.empty(capacity, dtype=np.float64)
        self._normalized_y = np.empty(capacity, dtype=np.float64)
        self._x_tensor = torch.from_numpy(self._x_store)
        self._y_tensor = torch.from_numpy(self._normalized_y)
        self.best_x = np.empty(self.dim, dtype=np.float64)
        self.gp = None
        self.initialize(x_init, y_init)

    def initialize(self, x_init, y_init):
        n = len(x_init)
        self._x_store[:n] = x_init
        self._y_store[:n] = y_init
        self._n_data = n
        self.length = L_INIT
        self.succ = self.fail = 0
        best = self._y_store[:n].argmax()
        self.best_x[:] = self._x_store[best]
        self.best_y = float(self._y_store[best])
        self.needs_training = True

    def _fit_gp(self):
        n = self._n_data
        observed, y = self._y_store[:n], self._normalized_y[:n]
        unit = np.ldexp(1., max(0, np.frexp(np.abs(observed).max())[1] - 1))
        np.divide(observed, unit, out=y)
        median, std = float(np.median(y)), float(np.std(y))
        if std < 1e-6 / unit:
            std = 1. / unit
        self.y_median, self.y_std = median * unit, std * unit
        _normalize(y, median, std)
        train_x, train_y = self._x_tensor[:n], self._y_tensor[:n]
        if self.gp is None:
            self.gp = MaternGP(train_x, train_y, 2.).to(train_x)
        else:
            self.gp.train().cpu().set_train_data(inputs=train_x, targets=train_y, strict=False)
        gp = self.gp.initialize(**{
            "mean_module.constant": 0.0,
            "covar_module.outputscale": 1.0,
            "covar_module.base_kernel.lengthscale": 0.5,
            "likelihood.noise": 0.005,
        })
        with max_cholesky_size(MAX_CHOLESKY_SIZE):
            gp.fit(N_TRAINING_STEPS)
        self.lengthscale = gp.covar_module.base_kernel.lengthscale.detach().numpy().ravel()
        gp.to(self.device)
        self.needs_training = False

    def suggest_candidates(self, n_samples, out):
        if self.needs_training:
            self._fit_gp()
        seed = self.rng.bit_generator.random_raw() % 1_000_000
        sobol = SobolEngine(self.dim, scramble=True, seed=seed).draw(self.candidate_count, dtype=DTYPE)
        _fill_candidates(self.best_x, self.lengthscale, self.length, self.lower, self.upper,
                         sobol.numpy(), self.rng.bit_generator.random_raw() >> 1, out)
        with max_cholesky_size(MAX_CHOLESKY_SIZE), torch.inference_mode():
            posterior = self.gp.likelihood(self.gp(torch.as_tensor(out, device=self.device)))
            return posterior.sample(torch.Size([n_samples])).contiguous().cpu().numpy()

    def update(self, x, y, assignments, region):
        self._n_data, self.best_y, self.succ, self.fail, self.length, updated = _update_tr(
            x, y, assignments, region, self._x_store, self._y_store, self._n_data, self.best_x,
            self.best_y, self.succ, self.fail, self.length, self.tau_fail,
        )
        self.needs_training |= updated


class TuRBO(_Solver):
    def __init__(self, dim, MAX_EVALS, tr_count=DEFAULT_TR_COUNT, batch_size=DEFAULT_BATCH_SIZE,
                 device="cpu", circuit=None):
        super().__init__(dim, MAX_EVALS)
        self.tr_count = int(tr_count)
        self.batch_size = int(batch_size)
        self.init_per_tr = self.dim * 2
        self.candidate_count = min(100 * self.dim, 5000)
        if self.tr_count < 1 or not 0 < self.batch_size <= self.tr_count * self.candidate_count:
            raise ValueError("TuRBO requires a positive trust-region count and a batch that fits the candidate pool")
        self.device = torch.device(device)
        self._tr_list = []
        self._reinit_queue = []
        self._init_buffer = np.empty((self.tr_count, self.init_per_tr, self.dim), dtype=np.float64)
        self._lhs_perm = np.empty(self.init_per_tr, dtype=np.intp)
        self._rng_state = np.empty(4, dtype=np.uint64)
        self._candidate_pool = np.empty((self.tr_count, self.candidate_count, self.dim), dtype=np.float64)
        self._sample_median = np.empty(self.tr_count, dtype=np.float64)
        self._sample_std = np.empty(self.tr_count, dtype=np.float64)
        self._selected_candidates = np.empty((self.batch_size, self.dim), dtype=np.float64)
        self._selected_tr_indices = np.empty(self.batch_size, dtype=np.intp)

    def ask(self):
        count = 1 if len(self._tr_list) < self.tr_count else len(self._reinit_queue)
        if count:
            for points in self._init_buffer[:count]:
                seed = self.rng.bit_generator.random_raw() >> 1
                _lhs(points, self._lhs_perm, self.lower, self.upper, seed, self._rng_state)
            return self._init_buffer[:count].reshape(-1, self.dim)

        samples = []
        for i, tr in enumerate(self._tr_list):
            samples.append(tr.suggest_candidates(self.batch_size, self._candidate_pool[i]))
            self._sample_median[i], self._sample_std[i] = tr.y_median, tr.y_std
        magnitude = max(np.abs(self._sample_median).max(), self._sample_std.max())
        unit = np.ldexp(1., max(0, np.frexp(magnitude)[1] - 1))
        self._sample_median /= unit
        self._sample_std /= unit
        _select_candidates(tuple(samples), self._candidate_pool, self._sample_median, self._sample_std,
                           self._selected_candidates, self._selected_tr_indices)
        return self._selected_candidates

    def tell(self, x, fitness):
        x, fitness = super().tell(x, fitness)
        if len(self._tr_list) < self.tr_count:
            tau_fail = max(4 if self.tr_count == 1 else 5, self.dim)
            # Other regions already spent their initial evaluations before a regular batch.
            capacity = max(self.init_per_tr, self.MAX_EVALS + self.batch_size - 1
                           - (self.tr_count - 1) * self.init_per_tr)
            self._tr_list.append(_TrustRegion(
                x, fitness, self.lower, self.upper, capacity, self.candidate_count, tau_fail, self.device
            ))
        elif self._reinit_queue:
            for i, tr_idx in enumerate(self._reinit_queue):
                start = i * self.init_per_tr
                self._tr_list[tr_idx].initialize(x[start:start + self.init_per_tr], fitness[start:start + self.init_per_tr])
            self._reinit_queue.clear()
        else:
            for tr_idx, tr in enumerate(self._tr_list):
                tr.update(x, fitness, self._selected_tr_indices, tr_idx)
                if tr.length < L_MIN:
                    self._reinit_queue.append(tr_idx)
