"""Loading and lookup of per-gene embedding vectors (STRING/SPACE/DepMap/GenePT/...).

Embeddings are stored as HDF5 files with one dataset per gene symbol
(``f[gene_name][:]`` -> 1D vector). All SLIM model variants use the same
loader and lookup logic; this module is the single implementation that used
to be copy-pasted (verbatim) into every ``run_slim*.py`` script.
"""

import h5py
import numpy as np


def load_h5_embeddings(filepath, dim=None):
    """Load a gene -> embedding-vector table from an HDF5 file.

    Args:
        filepath: path to an HDF5 file with one dataset per gene symbol.
        dim: if given, truncate each embedding vector to its first `dim`
            entries (used to cap STRING/SPACE embeddings at a working size).

    Returns:
        (genes2idx, embeddings): `genes2idx` maps gene symbol -> row index,
        `embeddings` is an (n_genes, dim) array.
    """
    with h5py.File(filepath, "r") as f:
        genes = list(f.keys())
        emb = np.array([f[g][:] for g in genes])
    if dim:
        emb = emb[:, :dim]
    return {g: i for i, g in enumerate(genes)}, emb


def normalize_block(emb, method):
    """Rescale one embedding block so sources are comparable when concatenated.

    Genes missing from a source are all-zero rows and stay zero under every
    method (they carry no information and must not be turned into a signal).

    Args:
        emb: (n_genes, dim) block.
        method: "none" (leave as-is), "l2" (unit-norm each gene vector) or
            "std" (divide the whole block by the std of its present rows).
    """
    if method == "none":
        return emb
    if method == "l2":
        norms = np.linalg.norm(emb, axis=1, keepdims=True)
        return emb / np.where(norms == 0, 1.0, norms)
    if method == "std":
        present = np.abs(emb).sum(axis=1) > 0
        std = emb[present].std() if present.any() else 0.0
        return emb if std == 0 else emb / std
    raise ValueError(f"Unknown block normalization: {method!r}")


def load_concat_h5_embeddings(filepaths, dims=None, block_norm="none"):
    """Load several per-gene HDF5 embedding tables and concatenate them.

    The gene set is the *union* over sources: a gene present in at least one
    source gets a row, and the blocks of the sources that don't have it are
    filled with zeros. Block order follows `filepaths`, so the resulting
    vector is [source_1 | source_2 | ... ] for every gene.

    Args:
        filepaths: list of HDF5 paths (see `load_h5_embeddings`).
        dims: optional per-source truncation - an int applied to all sources,
            or a list of ints/None matching `filepaths`.
        block_norm: per-source rescaling before concatenation, see
            `normalize_block` ("none" | "l2" | "std").

    Returns:
        (genes2idx, embeddings, info): `genes2idx` maps gene symbol -> row
        index into the (n_union_genes, sum_of_dims) `embeddings` matrix;
        `info` is a list of per-source dicts (path, dim, slice, n_genes,
        n_covered) for logging.
    """
    if isinstance(dims, int) or dims is None:
        dims = [dims] * len(filepaths)
    if len(dims) != len(filepaths):
        raise ValueError(f"Got {len(dims)} dims for {len(filepaths)} embedding files")

    tables = [load_h5_embeddings(p, d) for p, d in zip(filepaths, dims)]
    tables = [(g2i, normalize_block(emb, block_norm)) for g2i, emb in tables]

    genes = sorted(set().union(*[set(g2i) for g2i, _ in tables]))
    genes2idx = {g: i for i, g in enumerate(genes)}

    block_dims = [emb.shape[1] for _, emb in tables]
    out = np.zeros((len(genes), sum(block_dims)))

    info, offset = [], 0
    for path, (src_genes2idx, emb), dim in zip(filepaths, tables, block_dims):
        covered = [g for g in genes if g in src_genes2idx]
        rows = [genes2idx[g] for g in covered]
        src_rows = [src_genes2idx[g] for g in covered]
        out[np.ix_(rows, range(offset, offset + dim))] = emb[src_rows]
        info.append({"path": path, "dim": dim, "slice": (offset, offset + dim),
                     "n_genes": len(src_genes2idx), "n_covered": len(covered)})
        offset += dim

    return genes2idx, out, info


def select_embeddings(genes, genes2idx, embeddings, zero_fill=False):
    """Look up embedding rows for a list of gene symbols.

    Args:
        genes: list of gene symbols to look up.
        genes2idx: gene -> row index, as returned by `load_h5_embeddings`.
        embeddings: (n_genes, dim) embedding matrix.
        zero_fill: if True, genes missing from `genes2idx` get a zero vector
            instead of being dropped (used at inference time so every
            requested perturbation gets a prediction).

    Returns:
        (rows, valid_idx): `rows` is an (n_selected, dim) array, `valid_idx`
        are the positions in `genes` that were included in `rows`.
    """
    rows, valid_idx = [], []
    dim = embeddings.shape[1]
    for i, gene in enumerate(genes):
        if gene in genes2idx:
            rows.append(embeddings[genes2idx[gene]])
            valid_idx.append(i)
        elif zero_fill:
            rows.append(np.zeros(dim))
            valid_idx.append(i)
    return np.array(rows), valid_idx
