import torch
from gpytorch.constraints import Interval
from gpytorch.distributions import MultivariateNormal
from gpytorch.kernels import MaternKernel, ScaleKernel
from gpytorch.likelihoods import GaussianLikelihood
from gpytorch.means import ConstantMean
from gpytorch.mlls import ExactMarginalLogLikelihood
from gpytorch.models import ExactGP
from gpytorch.settings import lazily_evaluate_kernels


class MaternGP(ExactGP):
    def __init__(self, x, y, max_lengthscale):
        shape = y.shape[:-1]
        likelihood = GaussianLikelihood(batch_shape=shape, noise_constraint=Interval(5e-4, .2))
        super().__init__(x, y, likelihood)
        self.mean_module = ConstantMean(batch_shape=shape)
        self.covar_module = ScaleKernel(
            MaternKernel(nu=2.5, ard_num_dims=x.shape[-1], batch_shape=shape,
                         lengthscale_constraint=Interval(.005, max_lengthscale)),
            batch_shape=shape, outputscale_constraint=Interval(.05, 20),
        )

    def forward(self, x):
        return MultivariateNormal(self.mean_module(x), self.covar_module(x))

    def fit(self, steps):
        x, = self.train_inputs
        y = self.train_targets
        objective = ExactMarginalLogLikelihood(self.likelihood, self)
        optimizer = torch.optim.Adam(self.parameters(), lr=.1)
        with lazily_evaluate_kernels(False):
            for _ in range(steps):
                optimizer.zero_grad(set_to_none=True)
                (-objective(self.forward(x), y).sum()).backward()
                optimizer.step()
        return self.eval()
