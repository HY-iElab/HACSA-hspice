# CMA-ES

`solver="CMAES"` ranks candidates by descending FoM and updates the Gaussian mean, covariance, and step size. The search starts at the center of the normalized design space with `sigma0=0.3`. Set `batch_size` in the constructor to choose the population size. [HACSA implementation](../CMAES.py) · [CMA-ES tutorial](https://arxiv.org/abs/1604.00772) · [pycma](https://github.com/CMA-ES/pycma)
