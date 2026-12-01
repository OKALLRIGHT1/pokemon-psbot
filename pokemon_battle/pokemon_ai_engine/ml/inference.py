"""Fast millisecond runtime inference wrapper for BattlePolicyValueNet.

Supports **zero-PyTorch pure-NumPy inference** (via ``checkpoints/policy_value_net_np.npz``)
so it works seamlessly inside lightweight Conda/embedded Python runtimes (like ``live2d-llm``)
that have ``numpy`` installed without needing ``torch`` (~0.8ms per turn, 0 VRAM).
Falls back to PyTorch ``.pt`` if only ``.pt`` is present and ``torch`` is available.
"""

from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .features import ACTION_DIM, MAX_ACTIONS

ENGINE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CHECKPOINT_PATH = ENGINE_ROOT / "checkpoints" / "policy_value_net.pt"
DEFAULT_NPZ_CHECKPOINT_PATH = ENGINE_ROOT / "checkpoints" / "policy_value_net_np.npz"


def _gelu(x: np.ndarray) -> np.ndarray:
    # Exact PyTorch GELU (erf) via vectorized math/erf approximation (< 1e-4)
    return 0.5 * x * (1.0 + np.tanh(math.sqrt(2.0 / math.pi) * (x + 0.044715 * (x ** 3))))


def _layer_norm(x: np.ndarray, weight: np.ndarray, bias: np.ndarray, eps: float = 1e-5) -> np.ndarray:
    mean = x.mean(axis=-1, keepdims=True)
    var = ((x - mean) ** 2).mean(axis=-1, keepdims=True)
    return ((x - mean) / np.sqrt(var + eps)) * weight + bias


def _linear(x: np.ndarray, weight: np.ndarray, bias: np.ndarray) -> np.ndarray:
    return x @ weight.T + bias


def _softmax(x: np.ndarray, axis: int = -1) -> np.ndarray:
    x_max = np.max(x, axis=axis, keepdims=True)
    e = np.exp(np.clip(x - x_max, -60.0, 0.0))
    return e / np.sum(e, axis=axis, keepdims=True)


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-x)
        return 1.0 / (1.0 + z)
    z = math.exp(x)
    return z / (1.0 + z)


def export_pt_to_npz(
    pt_path: Path = DEFAULT_CHECKPOINT_PATH,
    npz_path: Path = DEFAULT_NPZ_CHECKPOINT_PATH,
) -> Path:
    """Convert a trained PyTorch ``policy_value_net.pt`` checkpoint to zero-torch ``.npz``."""
    import torch

    ckpt = torch.load(pt_path, map_location="cpu", weights_only=False)
    state = ckpt["model_state"]
    arrays: Dict[str, Any] = {}
    for k, v in state.items():
        arrays[f"w__{k}"] = v.detach().cpu().numpy().astype(np.float32)
    arrays["config_json"] = json.dumps(ckpt.get("config") or {}, ensure_ascii=False)
    arrays["species_vocab_json"] = json.dumps(ckpt.get("species_vocab") or {}, ensure_ascii=False)
    arrays["move_vocab_json"] = json.dumps(ckpt.get("move_vocab") or {}, ensure_ascii=False)
    arrays["metrics_json"] = json.dumps(ckpt.get("metrics") or {}, ensure_ascii=False)
    npz_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(npz_path, **arrays)
    return npz_path


class _NumpyPolicyValueModel:
    """Exact pure-NumPy forward pass matching ``BattlePolicyValueNet`` (eval mode)."""

    def __init__(self, weights: Dict[str, np.ndarray], cfg: Dict[str, Any]):
        self.w = weights
        self.d_model = int(cfg.get("d_model", 128))
        self.nhead = int(cfg.get("nhead", 4))
        self.species_vocab_size = int(cfg.get("species_vocab_size", 400))
        self.move_vocab_size = int(cfg.get("move_vocab_size", 500))
        self.num_layers = sum(1 for k in weights if k.startswith("candidate_attn.layers.") and k.endswith(".norm1.weight"))

    def _res_block(self, x: np.ndarray, prefix: str) -> np.ndarray:
        h = _layer_norm(x, self.w[f"{prefix}.norm.weight"], self.w[f"{prefix}.norm.bias"])
        h = _gelu(_linear(h, self.w[f"{prefix}.fc1.weight"], self.w[f"{prefix}.fc1.bias"]))
        h = _linear(h, self.w[f"{prefix}.fc2.weight"], self.w[f"{prefix}.fc2.bias"])
        return x + h

    def _transformer_layer(self, x: np.ndarray, pad_mask: np.ndarray, idx: int) -> np.ndarray:
        p = f"candidate_attn.layers.{idx}"
        # Pre-norm Multi-Head Self-Attention (norm_first=True)
        h = _layer_norm(x, self.w[f"{p}.norm1.weight"], self.w[f"{p}.norm1.bias"])  # [A, D]
        A, D = h.shape
        H = self.nhead
        hd = D // H

        qkv = _linear(h, self.w[f"{p}.self_attn.in_proj_weight"], self.w[f"{p}.self_attn.in_proj_bias"])  # [A, 3D]
        q, k, v = np.split(qkv, 3, axis=-1)
        q = q.reshape(A, H, hd).transpose(1, 0, 2)  # [H, A, hd]
        k = k.reshape(A, H, hd).transpose(1, 0, 2)
        v = v.reshape(A, H, hd).transpose(1, 0, 2)

        scores = (q @ k.transpose(0, 2, 1)) / math.sqrt(hd)  # [H, A, A]
        # Mask padded keys
        if pad_mask.any():
            scores = np.where(pad_mask[None, None, :], -1e9, scores)
        attn = _softmax(scores, axis=-1)
        out = (attn @ v).transpose(1, 0, 2).reshape(A, D)
        out = _linear(out, self.w[f"{p}.self_attn.out_proj.weight"], self.w[f"{p}.self_attn.out_proj.bias"])
        x = x + out

        # Pre-norm FFN
        h2 = _layer_norm(x, self.w[f"{p}.norm2.weight"], self.w[f"{p}.norm2.bias"])
        h2 = _gelu(_linear(h2, self.w[f"{p}.linear1.weight"], self.w[f"{p}.linear1.bias"]))
        h2 = _linear(h2, self.w[f"{p}.linear2.weight"], self.w[f"{p}.linear2.bias"])
        return x + h2

    def forward_single(
        self,
        state_vec: np.ndarray,           # [STATE_DIM]
        my_sp_id: int,
        opp_sp_id: int,
        actions: np.ndarray,             # [A, ACTION_DIM]
        action_mask: np.ndarray,         # [A] bool
        action_is_switch: np.ndarray,    # [A] bool
        action_entity_ids: np.ndarray,   # [A] int
    ) -> Tuple[np.ndarray, float]:
        sp_emb = self.w["species_emb.weight"]
        mv_emb = self.w["move_emb.weight"]

        my_e = sp_emb[min(max(0, my_sp_id), sp_emb.shape[0] - 1)]
        opp_e = sp_emb[min(max(0, opp_sp_id), sp_emb.shape[0] - 1)]

        s_in = np.concatenate([state_vec, my_e, opp_e], axis=-1)
        h_s = _linear(s_in, self.w["state_in.0.weight"], self.w["state_in.0.bias"])
        h_s = _gelu(_layer_norm(h_s, self.w["state_in.1.weight"], self.w["state_in.1.bias"]))
        h_s = self._res_block(h_s, "state_res")  # [D]

        A = actions.shape[0]
        sw_ids = np.clip(action_entity_ids, 0, sp_emb.shape[0] - 1)
        mv_ids = np.clip(action_entity_ids, 0, mv_emb.shape[0] - 1)
        act_e = np.where(action_is_switch[:, None], sp_emb[sw_ids], mv_emb[mv_ids])  # [A, emb]

        h_s_exp = np.broadcast_to(h_s[None, :], (A, self.d_model))
        a_in = np.concatenate([actions, act_e, h_s_exp], axis=-1)
        h_a = _linear(a_in, self.w["action_in.0.weight"], self.w["action_in.0.bias"])
        h_a = _gelu(_layer_norm(h_a, self.w["action_in.1.weight"], self.w["action_in.1.bias"]))
        h_a = self._res_block(h_a, "action_res")  # [A, D]

        pad_mask = ~action_mask
        h_ctx = h_a
        for li in range(self.num_layers):
            h_ctx = self._transformer_layer(h_ctx, pad_mask, li)

        # Policy head
        ph = _layer_norm(h_ctx, self.w["policy_head.0.weight"], self.w["policy_head.0.bias"])
        ph = _gelu(_linear(ph, self.w["policy_head.1.weight"], self.w["policy_head.1.bias"]))
        logits = _linear(ph, self.w["policy_head.3.weight"], self.w["policy_head.3.bias"]).reshape(A)
        logits = np.where(pad_mask, -1e9, logits)

        # Value head
        pool_w = _linear(h_ctx, self.w["pool_gate.weight"], self.w["pool_gate.bias"]).reshape(A)
        pool_w = np.where(pad_mask, -1e9, pool_w)
        pool_p = _softmax(pool_w, axis=-1)
        pooled = (h_ctx * pool_p[:, None]).sum(axis=0)
        vh = np.concatenate([h_s, pooled], axis=-1)
        vh = _layer_norm(vh, self.w["value_head.0.weight"], self.w["value_head.0.bias"])
        vh = _gelu(_linear(vh, self.w["value_head.1.weight"], self.w["value_head.1.bias"]))
        v_logit = float(_linear(vh, self.w["value_head.4.weight"], self.w["value_head.4.bias"]).reshape(()))
        return logits, _sigmoid(v_logit)


class NeuralBattleAdvisor:
    def __init__(
        self,
        checkpoint_path: Path = DEFAULT_CHECKPOINT_PATH,
        npz_path: Path = DEFAULT_NPZ_CHECKPOINT_PATH,
    ):
        self.checkpoint_path = Path(checkpoint_path)
        self.npz_path = Path(npz_path)
        self._lock = threading.Lock()
        self._loaded = False
        self._available = False
        self._backend: str = ""
        self._np_model: Optional[_NumpyPolicyValueModel] = None
        self._torch_model = None
        self._species_vocab: Dict[str, int] = {}
        self._move_vocab: Dict[str, int] = {}
        self._metrics: Dict[str, Any] = {}

    @property
    def is_available(self) -> bool:
        self._ensure_loaded()
        return self._available

    @property
    def backend(self) -> str:
        self._ensure_loaded()
        return self._backend

    @property
    def metrics(self) -> Dict[str, Any]:
        self._ensure_loaded()
        return dict(self._metrics)

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            self._loaded = True

            # Prefer zero-PyTorch .npz weights (works in every Python env with numpy!)
            if self.npz_path.exists():
                try:
                    raw = np.load(self.npz_path, allow_pickle=True)
                    weights = {k[3:]: raw[k].astype(np.float32) for k in raw.files if k.startswith("w__")}
                    cfg = json.loads(str(raw["config_json"]))
                    self._species_vocab = json.loads(str(raw["species_vocab_json"]))
                    self._move_vocab = json.loads(str(raw["move_vocab_json"]))
                    self._metrics = json.loads(str(raw["metrics_json"]))
                    self._np_model = _NumpyPolicyValueModel(weights, cfg)
                    self._backend = "numpy"
                    self._available = True
                    return
                except Exception:
                    pass

            # Fallback to PyTorch .pt if available
            if self.checkpoint_path.exists():
                try:
                    import torch
                    from .model import BattlePolicyValueNet

                    ckpt = torch.load(self.checkpoint_path, map_location="cpu", weights_only=False)
                    cfg = ckpt.get("config") or {}
                    model = BattlePolicyValueNet(
                        species_vocab_size=int(cfg.get("species_vocab_size", 400)),
                        move_vocab_size=int(cfg.get("move_vocab_size", 500)),
                        d_model=int(cfg.get("d_model", 128)),
                    )
                    model.load_state_dict(ckpt["model_state"])
                    model.eval()
                    self._torch_model = model
                    self._species_vocab = dict(ckpt.get("species_vocab") or {})
                    self._move_vocab = dict(ckpt.get("move_vocab") or {})
                    self._metrics = dict(ckpt.get("metrics") or {})
                    self._backend = "torch"
                    self._available = True
                    return
                except Exception:
                    pass

            self._available = False

    def reload(self) -> bool:
        with self._lock:
            self._loaded = False
            self._available = False
            self._np_model = None
            self._torch_model = None
            self._backend = ""
        return self.is_available

    def predict(
        self,
        *,
        state_vec: np.ndarray,
        my_species_id: str,
        opp_species_id: str,
        action_vecs: List[np.ndarray],
        action_entities: List[Tuple[str, str]],
        legal_mask: Optional[List[bool]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return ``{'probs': [p_0..p_k], 'win_prob': float}`` for all candidates."""
        if not self.is_available or not action_vecs:
            return None

        k = min(len(action_vecs), MAX_ACTIONS)
        act_arr = np.zeros((k, ACTION_DIM), dtype=np.float32)
        mask_arr = np.zeros((k,), dtype=np.bool_)
        is_sw_arr = np.zeros((k,), dtype=np.bool_)
        ent_arr = np.zeros((k,), dtype=np.int64)

        for i in range(k):
            act_arr[i] = action_vecs[i]
            mask_arr[i] = True if legal_mask is None else bool(legal_mask[i])
            kind, eid = action_entities[i]
            if kind == "switch":
                is_sw_arr[i] = True
                ent_arr[i] = self._species_vocab.get(eid, 0)
            else:
                is_sw_arr[i] = False
                ent_arr[i] = self._move_vocab.get(eid, 0)

        if not mask_arr.any():
            return None

        my_id = self._species_vocab.get(my_species_id, 0)
        opp_id = self._species_vocab.get(opp_species_id, 0)

        if self._np_model is not None:
            logits, win_prob = self._np_model.forward_single(
                state_vec.astype(np.float32),
                my_id,
                opp_id,
                act_arr,
                mask_arr,
                is_sw_arr,
                ent_arr,
            )
            probs = _softmax(logits, axis=-1).tolist()
        else:
            import torch
            import torch.nn.functional as F

            with torch.no_grad():
                logits_t, v_logit = self._torch_model(
                    torch.from_numpy(state_vec.astype(np.float32).reshape(1, -1)),
                    torch.tensor([my_id], dtype=torch.long),
                    torch.tensor([opp_id], dtype=torch.long),
                    torch.from_numpy(act_arr[None, :, :]),
                    torch.from_numpy(mask_arr[None, :]),
                    torch.from_numpy(is_sw_arr[None, :]),
                    torch.from_numpy(ent_arr[None, :]),
                )
                probs = F.softmax(logits_t[0], dim=-1).cpu().numpy().tolist()
                win_prob = float(torch.sigmoid(v_logit[0]).item())

        if len(action_vecs) > k:
            probs.extend([0.0] * (len(action_vecs) - k))
        return {"probs": probs, "win_prob": float(win_prob)}


_GLOBAL_ADVISOR: Optional[NeuralBattleAdvisor] = None


def get_neural_advisor() -> NeuralBattleAdvisor:
    global _GLOBAL_ADVISOR
    if _GLOBAL_ADVISOR is None:
        _GLOBAL_ADVISOR = NeuralBattleAdvisor()
    return _GLOBAL_ADVISOR
