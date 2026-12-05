import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
import subprocess
from itertools import repeat
from math import ceil, gcd, isfinite
import numpy as np
from torch.quasirandom import SobolEngine
from .Circuit import Circuit as _Circuit, default_fom


FAILED_SPEC = -1e10


class AutoCircuit(_Circuit):
    def __init__(
        self,
        run_name="",
        deck_path="sample/deck_ts",
        deck_imports=(),
        parallel=True,
        digits=3,
        fom=default_fom,
        post_deck_path=None,
    ):
        with open(deck_path, "r") as file: deck = file.read()
        self.design_structure = self.getDesignStructure(deck)
        self.design_functions = ()
        self.spec_parsers = ()
        self.post_spec_parsers = ()
        self._deck_columns = self._post_columns = np.arange(0)
        self.digits = int(digits)
        self.deck_functions = {"": self._makeDeckFunction(deck)}
        if post_deck_path is not None:
            with open(post_deck_path, "r") as file: post = file.read()
            self.deck_functions["post_"] = self._makeDeckFunction(post, "post_")
        self.post_deck_path = post_deck_path
        self.parallel = parallel
        super().__init__(
            sum(self.design_structure.values()),
            (),
            run_name=run_name,
            deck_path=deck_path,
            deck_imports=deck_imports,
            fom=self.defaultPostFoM if post_deck_path is not None and fom is default_fom else fom,
        )
        if parallel:
            os.environ["META_QUEUE"] = "1"
            self.evaluateSpecBatch = self.evaluateSpecBatchParallel
            self.postEvaluate = self.postEvaluateParallel


    def registerSpecs(self, post=None, **specs):
        parsers, columns = [], []
        spec_names = []
        for group in (specs, post or {}):
            group_parsers, offset = [], len(spec_names)
            for suffix, names in group.items():
                names = tuple(names)
                group_parsers.append(self._makeSpecParser(suffix, names, len(spec_names)))
                spec_names.extend(names)
            parsers.append(tuple(group_parsers))
            columns.append(np.arange(offset, len(spec_names)))

        self.spec_parsers, self.post_spec_parsers = parsers
        self._deck_columns, self._post_columns = columns
        self.spec_names = tuple(spec_names)
        self.spec_dim = len(spec_names)
        self.target_spec = np.zeros(self.spec_dim, dtype=np.float64)
        self.pre_weight = np.ones(self.spec_dim, dtype=np.float64)
        self.post_weight = np.ones(self.spec_dim, dtype=np.float64)

    def _makeSpecParser(self, suffix, names, offset):
        indices = {name.casefold().encode(): offset + index for index, name in enumerate(names)}
        count = len(names)
        suffix = f".{suffix}"

        def parse(path, row, indices=indices, count=count, suffix=suffix):
            path += suffix
            if not os.path.isfile(path): return False
            found = 0
            with open(path, "rb") as file:
                for line in file:
                    equal = line.find(b"=")
                    if equal < 0: continue
                    index = indices.get(line[:equal].strip().lower())
                    if index is None: continue
                    value = line[equal + 1:].strip()
                    value = FAILED_SPEC if value == b"failed" else float(value)
                    row[index] = value if isfinite(value) else FAILED_SPEC
                    found += 1
                    if found == count: break

            return True

        return suffix, parse

    def getDesignStructure(self, deck):
        structure = {}
        for name, index in re.findall(r"'([A-Za-z_]+)([0-9]+)'", deck):
            structure[name] = max(structure.get(name, 0), int(index) + 1)
        return structure

    def _makeDeckFunction(self, deck, prefix=""):
        deck = deck.replace("{", "{{").replace("}", "}}")
        deck = re.sub(
            r"@([A-Za-z0-9_]+)_PATH@",
            lambda m: ("" if m[1].lower() == "param" else prefix) + m[1].lower() + "_{0}",
            deck,
        )
        return deck.format

    def setDesignSpace(self, design_space): # Design Space: (lower, upper, resolution, unit, is_log)
        design_index = 0
        functions = []
        for name, count in self.design_structure.items():
            for parameter_index in range(count):
                parameter = f"{name}{parameter_index}"
                space = design_space[parameter] if parameter in design_space else design_space[name]
                functions.append(self._makeDesignFunction(parameter, design_index, *space))
                design_index += 1
        self.design_functions = tuple(functions)

    def autoFoM(self, k, target=True, weights=True):
        self.design_batch = SobolEngine(self.design_dim).draw_base2(k).numpy()
        self.evaluateSpecBatch()
        columns = self._deck_columns
        valid_spec_columns = tuple(
            self.spec_batch[self.spec_batch[:, i] != FAILED_SPEC, i]
            for i in columns
        )
        assert all(values.size > 0 for values in valid_spec_columns), "autoFoM requires a valid value for every spec"
        if not target:
            target_spec = self.target_spec.copy()
            target_spec[columns] = [values.mean() for values in valid_spec_columns]
            self.setTargetSpec(target_spec)
        if weights:
            spec_min = np.array([values.min() for values in valid_spec_columns])
            spec_max = np.array([values.max() for values in valid_spec_columns])
            pre_weight, post_weight = self.pre_weight.copy(), self.post_weight.copy()
            pre_weight[columns] = 1.0 / np.maximum(self.target_spec[columns] - spec_min, 1e-6)
            post_weight[columns] = 1.0 / np.maximum(spec_max - self.target_spec[columns], 1e-6)
            self.setPreWeight(pre_weight)
            self.setPostWeight(post_weight)

    def _makeDesignFunction(self, name, index, lower, upper, resolution, unit, is_log):
        lower = float(lower)
        upper = float(upper)
        if not lower <= upper or (is_log and lower <= 0):
            raise ValueError(f"{name} requires ordered bounds and a positive lower bound for log scaling")
        unit = str(unit)
        label = f".param {name}="

        if is_log:
            log_lower = np.log10(lower)
            log_span = np.log10(upper) - log_lower

            def scale(v, log_lower=log_lower, log_span=log_span):
                return 10.0 ** (log_lower + v * log_span)

            def unscale(x, log_lower=log_lower, log_span=log_span or 1.0):
                return (np.log10(x) - log_lower) / log_span
        else:
            span = upper - lower

            def scale(v, lower=lower, span=span):
                return lower + v * span

            def unscale(x, lower=lower, span=span or 1.0):
                return (x - lower) / span

        ticks_per_unit = 10 ** self.digits
        lower_ticks = Fraction(str(lower)) * ticks_per_unit
        if resolution is None:
            first_tick, step_ticks = ceil(lower_ticks), 1
        else:
            step = Fraction(str(float(resolution))) * ticks_per_unit
            step_ticks, period = step.numerator, step.denominator
            if step_ticks <= 0:
                raise ValueError(f"{name} resolution must be positive")
            origin = lower_ticks * period
            if origin.denominator != 1:
                raise ValueError(f"{name} has no grid point representable with digits={self.digits}")
            # Use Euler's theorem to invert the step modulo a decimal denominator.
            totient = period
            for prime in (2, 5):
                if period % prime == 0:
                    totient -= totient // prime
            offset = (-origin.numerator * pow(step_ticks, totient - 1, period)) % period
            first_tick = (origin.numerator + offset * step_ticks) // period

        max_index = (Fraction(str(upper)) * ticks_per_unit - first_tick) // step_ticks
        if max_index < 0:
            raise ValueError(f"{name} has no grid point representable with digits={self.digits}")
        first = first_tick / ticks_per_unit
        last = (first_tick + max_index * step_ticks) / ticks_per_unit
        spacing = step_ticks / ticks_per_unit
        common = gcd(gcd(first_tick, step_ticks), ticks_per_unit)
        format_spec = "%d" if common == ticks_per_unit else f"%.{self.digits}f"
        format_parameter = (label + format_spec + unit.replace("%", "%%") + "\n").__mod__
        first_tick, step_ticks, ticks_per_unit = (
            first_tick / common, step_ticks / common, ticks_per_unit / common
        )

        def emit(size):
            v = size[:, index]
            x = np.floor((scale(v.astype(np.float64, copy=False)) - first) / spacing + 0.5)
            x *= step_ticks
            x += first_tick
            x /= ticks_per_unit
            x.clip(first, last, out=x)
            v[:] = unscale(x)
            return tuple(map(format_parameter, x))

        def from_index(index):
            return unscale((first_tick + step_ticks * index) / ticks_per_unit)

        emit.grid = max_index, from_index
        return emit

    def setSizeFromDesignBatch(self): pass
    def renormalizeDesignBatch(self): pass

    def writeCircuit(self, folder="temp"):
        size = self.design_batch
        blocks = tuple(emit(size) for emit in self.design_functions)
        for i in range(self.batch_size):
            with open(os.path.join(folder, f"param_{i}"), "w") as file:
                file.write("".join(block[i] for block in blocks))

    def evaluateSpec(self, i, folder="temp"):
        path = os.path.join(folder, str(i))
        row = self.spec_batch[i]
        row[self._deck_columns] = FAILED_SPEC
        complete = True
        for _, parse in self.spec_parsers: complete &= parse(path, row)
        if not complete:
            error_folder = os.path.join(folder, "error")
            shutil.copyfile(os.path.join(folder, f"param_{i}"), os.path.join(error_folder, f"param_{len(os.listdir(error_folder))}_{i}"))

    def evaluatePostSpec(self, i, folder="temp"):
        path = os.path.join(folder, f"post_{i}")
        row = self.spec_batch[i]
        row[self._post_columns] = FAILED_SPEC
        for _, parse in self.post_spec_parsers: parse(path, row)

    def defaultPostFoM(self, spec_batch, target_spec, pre_weight, post_weight):
        columns = self._deck_columns
        margins = spec_batch[:, columns] - target_spec[columns]
        pre = np.minimum(margins, 0.0) @ pre_weight[columns]
        indices = np.flatnonzero(pre == 0.0)
        post_floor = -0.1
        fom_batch = pre + post_floor
        if indices.size:
            self.postEvaluate(indices)
            specs = spec_batch[indices]
            scores = default_fom(specs, target_spec, pre_weight, post_weight)
            scores[np.any(specs[:, self._post_columns] == FAILED_SPEC, axis=1)] = post_floor
            fom_batch[indices] = np.maximum(scores, post_floor)
        return fom_batch

    def postEvaluate(self, indices):
        for i in indices: self.postSimulateEvaluate(i)

    def postSimulateEvaluate(self, i):
        self.clearSpecFiles(os.path.join(self.temp_folder, f"post_{i}"), self.post_spec_parsers)
        self.simulateCircuit(f"post_{i}")
        self.evaluatePostSpec(i, self.temp_folder)

    def clearSpecFiles(self, path, parsers):
        for suffix, _ in parsers:
            filename = path + suffix
            if os.path.isfile(filename): os.remove(filename)

    def reserveDesignBatch(self):
        batch_size = self.design_batch.shape[0]
        if self.batch_size != batch_size:
            for prefix, render in self.deck_functions.items():
                for i in range(self.batch_size, batch_size):
                    path = os.path.join(self.temp_folder, f"{prefix}{i}")
                    if not os.path.exists(path):
                        with open(path, "w", buffering=1024*1024) as file: file.write(render(i))
            self.batch_size = batch_size
            self.spec_batch = np.empty((self.batch_size, self.spec_dim), dtype=np.float64)
            self.fom_batch = np.empty(self.batch_size, dtype=np.float64)
            self.valid_batch = np.ones(self.batch_size, dtype=np.bool_)

        self.spec_batch[:, self._post_columns] = -np.inf
        for i in range(self.batch_size):
            self.clearSpecFiles(os.path.join(self.temp_folder, str(i)), self.spec_parsers)

    def testDeck(self):
        size = np.array([[0.0] * self.design_dim, [1.0] * self.design_dim])
        blocks = tuple(emit(size) for emit in self.design_functions)
        for i, name in enumerate(("low", "high")):
            with open(os.path.join(self.temp_folder, f"param_{name}"), "w") as file:
                file.write("".join(block[i] for block in blocks))
            for prefix, render in self.deck_functions.items():
                path = os.path.join(self.temp_folder, f"{prefix}{name}")
                with open(path, "w") as file: file.write(render(name))
                subprocess.Popen((self.simulator, "-i", f"{prefix}{name}"), cwd=self.temp_folder).wait()


# Only used for parallel evaluation
    def writeSimulateEvaluate(self, i, blocks):
        with open(os.path.join(self.temp_folder, f"param_{i}"), "w") as file:
            file.write("".join(block[i] for block in blocks))
        self.simulateCircuit(i)
        self.evaluateSpec(i, self.temp_folder)

    def evaluateSpecBatchParallel(self):
        self.reserveDesignBatch()
        size = self.design_batch
        blocks = tuple(emit(size) for emit in self.design_functions)
        with ThreadPoolExecutor() as executor:
            for _ in executor.map(self.writeSimulateEvaluate, range(self.batch_size), repeat(blocks)): pass

    def postEvaluateParallel(self, indices):
        with ThreadPoolExecutor() as executor:
            for _ in executor.map(self.postSimulateEvaluate, indices): pass
