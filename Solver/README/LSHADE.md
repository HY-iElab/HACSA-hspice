# L-SHADE

`solver="LSHADE"` uses differential evolution to maximize the circuit FoM. The initial population requires $18d$ evaluations in $d$ dimensions. The solver adapts mutation factors and crossover rates from successful trials and reduces the population linearly with the evaluation count. [HACSA implementation](../LSHADE.py) · [Paper](https://doi.org/10.1109/CEC.2014.6900380) · [Authors’ release](https://ryojitanabe.github.io/code/LSHADE1.0.1_CEC2014.zip)
