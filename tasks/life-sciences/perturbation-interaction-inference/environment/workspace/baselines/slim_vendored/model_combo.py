"""BilinearComboModel / TwoModelComboModel - SLIM for single + double perturbations.

BilinearComboModel:  Y = G @ W @ P.T + b
  G, W shared across single- and double-gene perturbations.
  P: mean gene embedding - single pert -> emb(gene); double pert ->
     (emb(gene1) + emb(gene2)) / 2.
  b: config.bias_method == "two_bias" (default) -> separate b_single/b_double;
     "shared" -> one bias for both (folds in run_slim_combo_1bias.py).
  config.basis_method == "nmf" fits NMF directly on the *uncentered*
  pseudobulk Y (already non-negative - no raw-file lookup needed here,
  unlike the single-pert nmf basis; folds in run_slim_combo_nmf.py).

TwoModelComboModel: two independent BilinearComboModel instances - one
fit only on single-gene conditions, one only on double-gene conditions.
Each gets its own basis/weight/bias rather than sharing G/W (folds in
run_slim_combo_two_models.py).
"""

from dataclasses import replace

import numpy as np

from slim_vendored.basis import pca_basis, nmf_basis
from slim_vendored.condition_utils import parse_condition
from slim_vendored.embeddings import load_h5_embeddings
from slim_vendored.model import solve_W


class BilinearComboModel:
    """Fit and predict with the SLIM bilinear model for single + double perturbations."""

    def __init__(self, embeddings_path=None, config=None, *, genes2idx=None, embeddings=None):
        self.config = config
        if genes2idx is not None and embeddings is not None:
            self.genes2idx, self.embeddings = genes2idx, embeddings
        else:
            self.genes2idx, self.embeddings = load_h5_embeddings(embeddings_path, config.string_dim)

    def _mean_embedding(self, genes):
        """Mean of embeddings for 1 or 2 genes (zero-fill if missing)."""
        D = self.embeddings.shape[1]
        embs = [
            self.embeddings[self.genes2idx[g]] if g in self.genes2idx else np.zeros(D)
            for g in genes
        ]
        return np.mean(embs, axis=0) if embs else np.zeros(D)

    def fit(self, adapter, train_conds=None):
        """Fit on training conditions from a loaded DatasetAdapter (combo mode).

        Args:
            adapter: a loaded `slim.datasets.DatasetAdapter` in combo mode
                (perturbation labels are full condition strings, e.g.
                'ATF2+ctrl', 'ATF2+BRAF').
            train_conds: optional override of the condition list to fit on
                (defaults to `adapter.train_perts()`).
        """
        cfg = self.config
        self.var_names = adapter.adata.var_names.tolist()
        if train_conds is None:
            train_conds = adapter.train_perts()
        train_conds = [c for c in train_conds if c != cfg.control_tag]

        adata = adapter.adata
        Y_cols, valid_conds = [], []
        for cond in train_conds:
            cells = adata[adata.obs[cfg.condition_col] == cond]
            if cells.shape[0] == 0:
                print(f"  WARN: no cells for '{cond}', skipping")
                continue
            X = cells.X
            if hasattr(X, "toarray"):
                X = X.toarray()
            Y_cols.append(X.mean(axis=0).ravel())
            valid_conds.append(cond)

        if not valid_conds:
            raise ValueError("No valid training conditions found.")

        Y = np.column_stack(Y_cols)  # (n_genes, n_conds)
        is_single = np.array([len(parse_condition(c, cfg.control_tag)) == 1 for c in valid_conds])
        is_double = ~is_single

        if cfg.bias_method == "two_bias":
            self.b_single = (
                Y[:, is_single].mean(axis=1, keepdims=True) if is_single.any()
                else Y.mean(axis=1, keepdims=True)
            )
            self.b_double = (
                Y[:, is_double].mean(axis=1, keepdims=True) if is_double.any()
                else self.b_single
            )
            Y_centered = Y.copy()
            for i, cond in enumerate(valid_conds):
                b = self.b_single if len(parse_condition(cond, cfg.control_tag)) == 1 else self.b_double
                Y_centered[:, i] -= b.ravel()
        elif cfg.bias_method == "shared":
            b = Y.mean(axis=1, keepdims=True)
            self.b_single = b
            self.b_double = b
            Y_centered = Y - b
        else:
            raise ValueError(f"Unknown bias_method for combo model: {cfg.bias_method!r}")

        if cfg.basis_method == "pca":
            self.G = pca_basis(Y_centered, cfg.K)
        elif cfg.basis_method == "nmf":
            self.G = nmf_basis(Y, cfg.K)  # NMF needs non-negative input -> uncentered Y
        else:
            raise ValueError(f"Unknown basis_method for combo model: {cfg.basis_method!r}")

        P = np.vstack([
            self._mean_embedding(parse_condition(c, cfg.control_tag)) for c in valid_conds
        ])
        self.W = solve_W(self.G, P, Y_centered, cfg.lambda_reg)

        n_single, n_double = int(is_single.sum()), int(is_double.sum())
        print(f"  Fitted on {n_single} single + {n_double} double training perts "
              f"(K={self.G.shape[1]}, bias_method={cfg.bias_method})")

    def predict(self, conditions):
        """Predict mean expression for a list of condition strings.

        Returns:
            dict {condition: predicted_expression (n_genes,)}
        """
        results = {}
        for cond in conditions:
            genes = parse_condition(cond, self.config.control_tag)
            p = self._mean_embedding(genes)
            b = self.b_single if len(genes) == 1 else self.b_double
            y_hat = self.G @ self.W @ p + b.ravel()
            results[cond] = np.maximum(y_hat, 0)
        return results


class TwoModelComboModel:
    """Two independent BilinearComboModel instances, one per perturbation arity.

    Unlike BilinearComboModel (shared G/W, optionally shared bias), each
    sub-model here has its own basis, weight, and bias, fit only on
    conditions of its own arity.
    """

    def __init__(self, embeddings_path, config):
        genes2idx, embeddings = load_h5_embeddings(embeddings_path, config.string_dim)
        sub_config = replace(config, bias_method="shared")
        self.model_single = BilinearComboModel(config=sub_config, genes2idx=genes2idx, embeddings=embeddings)
        self.model_double = BilinearComboModel(config=sub_config, genes2idx=genes2idx, embeddings=embeddings)

    def fit(self, adapter, train_conds=None):
        cfg = self.model_single.config
        if train_conds is None:
            train_conds = adapter.train_perts()
        train_conds = [c for c in train_conds if c != cfg.control_tag]
        single_conds = [c for c in train_conds if len(parse_condition(c, cfg.control_tag)) == 1]
        double_conds = [c for c in train_conds if len(parse_condition(c, cfg.control_tag)) == 2]

        print(f"  Training single model on {len(single_conds)} conditions, "
              f"double model on {len(double_conds)} conditions")

        if single_conds:
            self.model_single.fit(adapter, single_conds)
        else:
            print("  WARN: no single-pert training conditions found")

        if double_conds:
            self.model_double.fit(adapter, double_conds)
        else:
            print("  WARN: no double-pert training conditions found")

    def predict(self, conditions):
        cfg = self.model_single.config
        single_conds = [c for c in conditions if len(parse_condition(c, cfg.control_tag)) == 1]
        double_conds = [c for c in conditions if len(parse_condition(c, cfg.control_tag)) != 1]

        results = {}
        if single_conds:
            results.update(self.model_single.predict(single_conds))
        if double_conds:
            results.update(self.model_double.predict(double_conds))
        return results
