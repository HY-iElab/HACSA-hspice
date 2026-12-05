# TuRBO

`solver="TuRBO"` fits a local Gaussian process to the observed FoM in each trust region and selects batches by Thompson sampling. The default is five regions with $2d$ initial designs per region in $d$ dimensions. Subsequent batches contain 64 designs by default (`batch_size`). Set `tr_count=1` in the constructor for TuRBO-1. [HACSA implementation](../TuRBO.py) · [Paper](https://proceedings.neurips.cc/paper/2019/hash/6c990b7aca7bc7058f5e98ea909e924b-Abstract.html) · [Authors’ implementation](https://github.com/uber-research/TuRBO)
