from math import exp, floor, frexp, isfinite, ldexp, lgamma, log, sqrt
import numpy as np
from numba import njit

from Solver.Solver import Solver as _Solver


def default_population_size(dim):
    return 4 + int(floor(3 * log(dim)))


def _strategy(dim, popsize, dtype):
    weights = np.log((popsize + 1) / 2.0) - np.log(np.arange(1, popsize + 1, dtype=dtype))
    mu = popsize // 2
    positive, negative = weights[:mu], weights[mu:]
    positive /= positive.sum()
    negative /= -negative.sum()
    mueff = float(positive.sum() ** 2 / np.square(positive).sum())
    mueffminus = float(negative.sum() ** 2 / np.square(negative).sum())
    cc = (4 + mueff / dim) / (dim + 4 + 2 * mueff / dim)
    cs = (mueff + 2) / (dim + mueff + 3)
    c1 = 2 * min(1.0, popsize / 6.0) / ((dim + 1.3) ** 2 + mueff)
    cmu = min(1 - c1, 2 * (mueff - 1.75 + 1 / mueff) / ((dim + 2) ** 2 + mueff))
    negative *= min(1 + c1 / cmu, (1 - c1 - cmu) / (dim * cmu),
                    1 + 2 * mueffminus / (mueff + 2))
    mirrors = int(popsize < 6)
    damps = (.5 + .5 * min(1., (mirrors / (.159 * popsize) - 1)**2)
             + 2 * max(0., sqrt((mueff - 1) / (dim + 1)) - 1.) + cs)
    return (weights, mu, 1 - cs, sqrt(cs * (2 - cs) * mueff), 1 - cc,
            sqrt(cc * (2 - cc) * mueff), cc * (2 - cc), c1, cmu, float(weights.sum()), cs / damps)


@njit(inline="always")
def _wrapped_step(mean, sigma, step):
    fraction, exponent = frexp(sigma)
    remainder = fraction * step
    if exponent > 0:
        remainder = np.fmod(remainder, 2.2)
    while exponent > 512:
        remainder = np.fmod(ldexp(remainder, 512), 2.2)
        exponent -= 512
    remainder = np.fmod(ldexp(remainder, exponent), 2.2)
    return (np.fmod(mean, 2.2) + remainder + 0.6) % 2.2 - 0.6


@njit(cache=True, nogil=True, error_model="numpy", boundscheck=False)
def _finish_candidates(steps, z, mean, axis_sigma, returned, z_norm_sq):
    rows, dim = steps.shape
    for row in range(rows):
        norm_sq = 0.0
        for j in range(dim):
            zv = z[row, j]
            norm_sq += zv * zv
            sigma = axis_sigma[j]
            value = mean[j] + sigma * steps[row, j]
            if value < -0.6 or value > 1.6:
                value = ((value + 0.6) % 2.2 - 0.6 if isfinite(value)
                         else _wrapped_step(mean[j], sigma, steps[row, j]))
            if value > 1.05:
                value -= 2.0 * (value - 1.05)
            elif value < -0.05:
                value += 2.0 * (-0.05 - value)
            if value < 0.05:
                value = (value + 0.05) ** 2 / 0.2
            elif value > 0.95:
                value = 1.0 - (value - 1.05) ** 2 / 0.2
            returned[row, j] = value
        z_norm_sq[row] = norm_sq


@njit(cache=True, nogil=True, error_model="numpy", boundscheck=False, fastmath={"contract"})
def _tell_update(ranks, steps, mahal_sq, mean, B, D, ps, pc, C,
                 axis_sigma, mirrored, generation, strategy, chiN, hsig_limit, mean_limit, work, scales):
    n, dim = steps.shape
    shift, tmp = work

    weights, mu, ps_decay, ps_gain, pc_decay, pc_gain, cc2, c1, cmu, weight_sum, sigma_gain = strategy
    for j in range(dim):
        value = 0.0
        for k in range(mu):
            value += weights[k] * steps[ranks[k], j]
        shift[j] = value
        center = mean[j] + axis_sigma[j] * value
        mean[j] = center if abs(center) <= mean_limit else _wrapped_step(mean[j], axis_sigma[j], value)

    for i in range(dim):
        value = 0.0
        for j in range(dim):
            value += B[j, i] * shift[j]
        tmp[i] = value / D[i]

    ps_norm_sq = 0.0
    for i in range(dim):
        value = 0.0
        for j in range(dim):
            value += B[i, j] * tmp[j]
        ps[i] = ps_decay * ps[i] + ps_gain * value
        ps_norm_sq += ps[i] * ps[i]

    hsig_left = ps_norm_sq / (1.0 - ps_decay ** (2 * (generation + 1))) / dim - 1.0
    hsig = hsig_left < hsig_limit
    for i in range(dim):
        pc[i] = pc_decay * pc[i] + hsig * pc_gain * shift[i]

    for k in range(n):
        wk = weights[k]
        if wk < 0.0 and mirrored and ranks[k] == 0:
            weight_sum -= wk
            wk = 0.
        elif wk < 0.0:
            mah = sqrt(mahal_sq[ranks[k]]) + 1e-9
            wk *= dim / (mah * mah)
        scales[k] = cmu * wk

    c1a = c1 * (1.0 - (not hsig) * cc2)
    cov_scale = 1.0 - c1a - cmu * weight_sum
    for i in range(dim):
        for j in range(i + 1):
            C[i, j] = cov_scale * C[i, j] + c1 * pc[i] * pc[j]
        for k in range(n):
            row = steps[ranks[k]]
            scale = scales[k] * row[i]
            for j in range(i + 1):
                C[i, j] += scale * row[j]
        for j in range(i):
            C[j, i] = C[i, j]

    sigma_step = sigma_gain * (sqrt(ps_norm_sq) / chiN - 1.0)
    return exp(min(max(sigma_step, -1.), 1.))


class CMAES(_Solver):
    """Adapt the sampled genotypes using scores in proposal order."""

    def __init__(self, dim, MAX_EVALS, sigma0=0.3, batch_size=None, dtype=np.float64, circuit=None):
        super().__init__(dim, MAX_EVALS, dtype=dtype)
        self.batch_size = default_population_size(self.dim) if batch_size is None else int(batch_size)
        self.mean = (self.lower + self.upper) * 0.5
        self.sigma = self.sigma0 = float(sigma0)
        if self.batch_size < 2 or not 0 < self.sigma < float("inf"):
            raise ValueError("CMAES requires batch_size >= 2 and a finite positive sigma0")
        self._mirror = None
        self.strategy = _strategy(self.dim, self.batch_size, self.dtype)
        self.pc = np.zeros(self.dim, dtype=self.dtype)
        self.ps = np.zeros(self.dim, dtype=self.dtype)
        self._transform = None
        self._reset_covariance()
        self._axis_sigma = np.where(self.sigma > (exp(1e-4) / 3) / self.D,
                                    (1 / 3) / self.D, self.sigma).astype(np.float64)
        self.lazy_update_gap = 1.0 / (self.strategy[7] + self.strategy[8] + 1e-23) / self.dim / 10.0
        self.generation = self.last_update = 0
        d = self.dim
        self.chiN = (sqrt(2.) * exp(lgamma((d + 1) / 2) - lgamma(d / 2)) if d <= 100 else
                     sqrt(d) * (1 - 1 / (4 * d) + 1 / (26 * d**2)))
        self._hsig_limit = 1.0 + 4.0 / (self.dim + 1.0)
        self._mean_limit = np.finfo(self.dtype).max
        shape = (self.batch_size, self.dim)
        self._z = np.empty(shape, dtype=self.dtype)
        self._steps = np.empty(shape, dtype=self.dtype)
        self._return_x = np.empty(shape, dtype=self.dtype)
        self._z_norm_sq = np.empty(self.batch_size, dtype=self.dtype)
        self._scales = np.empty(self.batch_size)
        self._work = np.empty((2, self.dim), dtype=self.dtype)

    def _reset_covariance(self):
        diagonal = np.exp((1e-4 / self.dim) * np.arange(self.dim, dtype=self.dtype))
        self.B = np.eye(self.dim, dtype=self.dtype, order="F")
        self.D = np.sqrt(diagonal)
        self.C = np.diag(diagonal)
        self.BD = np.diag(self.D)

    def _decompose(self):
        eigvals, eigvecs = np.linalg.eigh(self.C)
        shift = float(self.D[0]) ** 2
        while eigvals[0] <= 0:
            self.C.flat[::self.dim + 1] += shift
            eigvals, eigvecs = np.linalg.eigh(self.C)
            shift *= 2
        np.sqrt(eigvals, out=self.D)
        self.B[:] = eigvecs
        np.multiply(self.B, self.D, out=self.BD)
        self.last_update = self.generation

    def ask(self):
        if not 0 < self.sigma < np.inf:
            return self._return_x[:0]
        variances = self.C.diagonal()
        smallest = variances.min()
        if 0 <= smallest <= variances.max() * 1e-8:
            if self.generation != self.last_update:
                self._decompose()
            factors = np.sqrt(variances)
            self.C /= factors[:, None]
            self.C /= factors
            self._axis_sigma *= factors
            self.pc /= factors
            self._decompose()
        if self._transform is None and self.D[0] <= 1e-6 * self.D[-1]:
            scaling = self._axis_sigma / self.sigma
            self._transform = scaling[:, None] * (self.BD @ self.B.T)
            inverse_root = (self.B / self.D) @ self.B.T
            self.mean = inverse_root @ (self.mean / scaling)
            self.pc = inverse_root @ self.pc
            if self._mirror is not None:
                self._mirror = inverse_root @ (self._mirror / scaling)
            self._axis_sigma.fill(self.sigma)
            self._reset_covariance()
            self.last_update = self.generation
        if self.generation >= self.last_update + self.lazy_update_gap:
            self._decompose()
        self.rng.standard_normal(out=self._z, dtype=self.dtype)
        if self._mirror is not None:
            z = (self.B.T @ (self._mirror / self._axis_sigma)) / self.D
            norm = np.linalg.norm(z)
            if norm > sqrt(self.dim):
                z *= np.linalg.norm(self._z[0]) / norm
            self._z[0] = z
        np.matmul(self._z, self.BD.T, out=self._steps)
        mean, steps, scales = self.mean, self._steps, self._axis_sigma
        if self._transform is not None:
            mean = self._transform @ mean
            steps = (steps * scales) @ self._transform.T
            scales = self.upper
        _finish_candidates(steps, self._z, mean, scales, self._return_x, self._z_norm_sq)
        return self._return_x

    def tell(self, x, fitness):
        # CMA-ES intentionally bypasses the base fitness clamp.
        scores = np.asarray(fitness)
        # Complementing integer scores reverses their order without overflowing at either endpoint.
        if scores.dtype.kind in "biu":
            losses = ~scores
        else:
            losses = -scores
            missing = np.isnan(losses)
            if 0 < missing.sum() < len(losses):
                losses[missing] = np.median(losses[~missing])
        ranks = np.argsort(losses)
        factor = _tell_update(
            ranks, self._steps, self._z_norm_sq, self.mean, self.B, self.D,
            self.ps, self.pc, self.C, self._axis_sigma, self._mirror is not None,
            self.generation, self.strategy, self.chiN, self._hsig_limit, self._mean_limit, self._work, self._scales,
        )
        if self.batch_size < 6:
            worst = ranks[-1]
            self._mirror = (-self._axis_sigma * self._steps[worst]
                            if self._mirror is None or worst != 0 else None)
        self.generation += 1
        self.sigma *= factor
        self._axis_sigma *= factor
        excess = 3 * self._axis_sigma * np.sqrt(np.maximum(0., self.C.diagonal()))
        np.divide(self._axis_sigma, excess, out=self._axis_sigma,
                  where=excess > (exp(1e-4) if self.generation <= 2 else 1.))
        if self.sigma > 1e9 * self.sigma0:
            variance_factor = self.sigma / sqrt(self.C.diagonal().max())
            if variance_factor > 1:
                scale = sqrt(variance_factor)
                self.C *= variance_factor
                self.D *= scale
                self.BD *= scale
                self.sigma /= scale
                self._axis_sigma /= scale
