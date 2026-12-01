"""PyTorch GPU/CPU training pipeline for BattlePolicyValueNet.

Features:
  - Leakage-free battle-level train/validation split (all turns of a battle stay in one split)
  - Joint Policy (CrossEntropy with label smoothing + ELO/winner weighting) + Value (BCE) loss
  - AdamW + CosineAnnealingLR + best validation checkpoint saving
  - Saves ``checkpoints/policy_value_net.pt`` (with embedded vocabs & hyperparams) + ``train_metrics.json``
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Dict, Tuple

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from torch.utils.data import DataLoader, TensorDataset

from .model import BattlePolicyValueNet

ENGINE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATASET_PATH = ENGINE_ROOT / "data" / "dataset.npz"
DEFAULT_CHECKPOINT_PATH = ENGINE_ROOT / "checkpoints" / "policy_value_net.pt"
DEFAULT_METRICS_PATH = ENGINE_ROOT / "checkpoints" / "train_metrics.json"


def _split_by_battle(battle_ids: np.ndarray, val_ratio: float = 0.12, seed: int = 42) -> Tuple[np.ndarray, np.ndarray]:
    unique_battles = np.unique(battle_ids)
    rng = np.random.default_rng(seed)
    rng.shuffle(unique_battles)
    n_val = max(1, int(len(unique_battles) * val_ratio))
    val_set = set(unique_battles[:n_val].tolist())
    is_val = np.array([bid in val_set for bid in battle_ids], dtype=np.bool_)
    train_idx = np.where(~is_val)[0]
    val_idx = np.where(is_val)[0]
    return train_idx, val_idx


@torch.no_grad()
def _evaluate(model: nn.Module, loader: DataLoader, device: torch.device) -> Dict[str, float]:
    model.eval()
    total = 0
    top1_hits = 0
    top3_hits = 0
    move_vs_sw_hits = 0
    val_hits = 0
    pol_loss_sum = 0.0
    val_loss_sum = 0.0
    brier_sum = 0.0

    for batch in loader:
        st, msp, osp, act, mask, is_sw, ent, tgt, win, _w = [b.to(device) for b in batch]
        logits, v_logit = model(st, msp, osp, act, mask, is_sw, ent)
        p_loss = F.cross_entropy(logits, tgt, reduction="sum")
        v_loss = F.binary_cross_entropy_with_logits(v_logit, win, reduction="sum")
        pol_loss_sum += float(p_loss.item())
        val_loss_sum += float(v_loss.item())

        pred1 = logits.argmax(dim=-1)
        top1_hits += int((pred1 == tgt).sum().item())

        k = min(3, logits.shape[-1])
        topk = logits.topk(k, dim=-1).indices
        top3_hits += int((topk == tgt.unsqueeze(-1)).any(dim=-1).sum().item())

        # Move-vs-Switch agreement
        pred_is_sw = is_sw.gather(1, pred1.unsqueeze(1)).squeeze(1)
        tgt_is_sw = is_sw.gather(1, tgt.unsqueeze(1)).squeeze(1)
        move_vs_sw_hits += int((pred_is_sw == tgt_is_sw).sum().item())

        v_prob = torch.sigmoid(v_logit)
        val_hits += int(((v_prob >= 0.5).float() == win).sum().item())
        brier_sum += float(((v_prob - win) ** 2).sum().item())
        total += int(st.shape[0])

    total = max(1, total)
    return {
        "samples": total,
        "policy_loss": round(pol_loss_sum / total, 4),
        "value_loss": round(val_loss_sum / total, 4),
        "top1_acc": round(top1_hits / total, 4),
        "top3_acc": round(top3_hits / total, 4),
        "move_vs_switch_acc": round(move_vs_sw_hits / total, 4),
        "value_acc": round(val_hits / total, 4),
        "value_brier": round(brier_sum / total, 4),
    }


def train_policy_value_model(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    checkpoint_path: Path = DEFAULT_CHECKPOINT_PATH,
    metrics_path: Path = DEFAULT_METRICS_PATH,
    epochs: int = 24,
    batch_size: int = 256,
    lr: float = 1.5e-3,
    weight_decay: float = 1e-4,
    d_model: int = 128,
    seed: int = 42,
) -> Dict[str, Any]:
    torch.manual_seed(seed)
    np.random.seed(seed)

    raw = np.load(dataset_path, allow_pickle=True)
    states = raw["states"].astype(np.float32)
    my_sp = raw["my_sp_ids"].astype(np.int64)
    opp_sp = raw["opp_sp_ids"].astype(np.int64)
    actions = raw["actions"].astype(np.float32)
    action_mask = raw["action_mask"].astype(np.bool_)
    action_is_sw = raw["action_is_switch"].astype(np.bool_)
    action_ent = raw["action_entity_ids"].astype(np.int64)
    targets = raw["targets"].astype(np.int64)
    win_labels = raw["win_labels"].astype(np.float32)
    battle_ids = raw["battle_ids"]
    ratings = raw["ratings"].astype(np.float32)
    species_vocab = json.loads(str(raw["species_vocab_json"]))
    move_vocab = json.loads(str(raw["move_vocab_json"]))

    # Slightly upweight winners (1.15x vs 0.85x) and higher-ELO games
    sample_weights = (0.85 + 0.30 * win_labels) * np.clip(ratings / 1600.0, 0.85, 1.35)
    sample_weights = sample_weights.astype(np.float32)

    train_idx, val_idx = _split_by_battle(battle_ids, val_ratio=0.12, seed=seed)

    def _make_ds(indices: np.ndarray) -> TensorDataset:
        return TensorDataset(
            torch.from_numpy(states[indices]),
            torch.from_numpy(my_sp[indices]),
            torch.from_numpy(opp_sp[indices]),
            torch.from_numpy(actions[indices]),
            torch.from_numpy(action_mask[indices]),
            torch.from_numpy(action_is_sw[indices]),
            torch.from_numpy(action_ent[indices]),
            torch.from_numpy(targets[indices]),
            torch.from_numpy(win_labels[indices]),
            torch.from_numpy(sample_weights[indices]),
        )

    train_loader = DataLoader(_make_ds(train_idx), batch_size=batch_size, shuffle=True, drop_last=False)
    val_loader = DataLoader(_make_ds(val_idx), batch_size=batch_size, shuffle=False)

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    device_name = torch.cuda.get_device_name(0) if device.type == "cuda" else "CPU"
    print(f"[train] device={device} ({device_name}) | train={len(train_idx)} | val={len(val_idx)}")

    model = BattlePolicyValueNet(
        species_vocab_size=len(species_vocab),
        move_vocab_size=len(move_vocab),
        d_model=d_model,
    ).to(device)

    optimizer = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=weight_decay)
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(optimizer, T_max=max(1, epochs), eta_min=lr * 0.05)

    best_score = -1.0
    best_metrics: Dict[str, Any] = {}
    t0 = time.time()

    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    for ep in range(1, epochs + 1):
        model.train()
        for batch in train_loader:
            st, msp, osp, act, mask, is_sw, ent, tgt, win, sw = [b.to(device) for b in batch]
            optimizer.zero_grad(set_to_none=True)
            logits, v_logit = model(st, msp, osp, act, mask, is_sw, ent)
            p_loss_vec = F.cross_entropy(logits, tgt, reduction="none", label_smoothing=0.04)
            p_loss = (p_loss_vec * sw).mean()
            v_loss = F.binary_cross_entropy_with_logits(v_logit, win)
            loss = p_loss + 0.35 * v_loss
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), 2.0)
            optimizer.step()
        scheduler.step()

        val_m = _evaluate(model, val_loader, device)
        composite = val_m["top1_acc"] + 0.25 * val_m["top3_acc"] - 0.15 * val_m["value_brier"]
        if composite > best_score:
            best_score = composite
            best_metrics = dict(val_m)
            best_metrics["best_epoch"] = ep
            torch.save(
                {
                    "model_state": model.state_dict(),
                    "config": {
                        "species_vocab_size": len(species_vocab),
                        "move_vocab_size": len(move_vocab),
                        "d_model": d_model,
                    },
                    "species_vocab": species_vocab,
                    "move_vocab": move_vocab,
                    "metrics": best_metrics,
                },
                checkpoint_path,
            )
        if ep == 1 or ep % 4 == 0 or ep == epochs:
            print(
                f"[train] ep {ep:02d}/{epochs} | val top1={val_m['top1_acc']*100:.1f}% "
                f"top3={val_m['top3_acc']*100:.1f}% mv/sw={val_m['move_vs_switch_acc']*100:.1f}% "
                f"val_win_acc={val_m['value_acc']*100:.1f}% brier={val_m['value_brier']:.4f}"
            )

    elapsed = round(time.time() - t0, 2)
    # Also export zero-PyTorch .npz weights for lightweight runtimes without torch
    npz_path = checkpoint_path.with_name(f"{checkpoint_path.stem}_np.npz")
    try:
        from .inference import export_pt_to_npz

        export_pt_to_npz(checkpoint_path, npz_path)
    except Exception:
        pass
    report = {
        "device": device_name,
        "train_samples": int(len(train_idx)),
        "val_samples": int(len(val_idx)),
        "unique_battles": int(len(np.unique(battle_ids))),
        "avg_rating": round(float(ratings.mean()), 1),
        "epochs": epochs,
        "elapsed_sec": elapsed,
        "checkpoint_path": str(checkpoint_path),
        "best_val": best_metrics,
    }
    metrics_path.parent.mkdir(parents=True, exist_ok=True)
    metrics_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[train] DONE:", json.dumps(report, ensure_ascii=False))
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Train BattlePolicyValueNet on parsed PS replay dataset")
    ap.add_argument("--dataset", type=str, default=str(DEFAULT_DATASET_PATH))
    ap.add_argument("--out", type=str, default=str(DEFAULT_CHECKPOINT_PATH))
    ap.add_argument("--epochs", type=int, default=24)
    ap.add_argument("--batch-size", type=int, default=256)
    ap.add_argument("--lr", type=float, default=1.5e-3)
    ap.add_argument("--d-model", type=int, default=128)
    args = ap.parse_args()
    train_policy_value_model(
        dataset_path=Path(args.dataset),
        checkpoint_path=Path(args.out),
        epochs=args.epochs,
        batch_size=args.batch_size,
        lr=args.lr,
        d_model=args.d_model,
    )


if __name__ == "__main__":
    main()
