"""PyTorch Candidate-Attention Policy & Value Network for Pokemon Showdown battles.

Architecture:
  - Learned Species & Move embeddings (handles unseen mons/moves via <UNK>=0)
  - Residual State Encoder (global board + active matchup + weather/hazards)
  - Per-Candidate Action Encoder fused with state context
  - 2-Layer Multi-Head Self-Attention across all legal candidates in the turn
    (so moves and bench switches directly compare against each other)
  - Policy Head: masked logits over legal candidates
  - Value Head: win probability logit V(s) in [0, 1]
"""

from __future__ import annotations

from typing import Tuple

import torch
import torch.nn as nn
import torch.nn.functional as F

from .features import ACTION_DIM, STATE_DIM


class _ResBlock(nn.Module):
    def __init__(self, dim: int, dropout: float = 0.15):
        super().__init__()
        self.norm = nn.LayerNorm(dim)
        self.fc1 = nn.Linear(dim, dim)
        self.fc2 = nn.Linear(dim, dim)
        self.drop = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.norm(x)
        h = F.gelu(self.fc1(h))
        h = self.drop(h)
        h = self.fc2(h)
        return x + self.drop(h)


class BattlePolicyValueNet(nn.Module):
    def __init__(
        self,
        *,
        species_vocab_size: int,
        move_vocab_size: int,
        state_dim: int = STATE_DIM,
        action_dim: int = ACTION_DIM,
        emb_dim: int = 32,
        d_model: int = 128,
        nhead: int = 4,
        num_attn_layers: int = 2,
        dropout: float = 0.15,
    ):
        super().__init__()
        self.species_vocab_size = int(species_vocab_size)
        self.move_vocab_size = int(move_vocab_size)
        self.state_dim = int(state_dim)
        self.action_dim = int(action_dim)
        self.emb_dim = int(emb_dim)
        self.d_model = int(d_model)

        self.species_emb = nn.Embedding(self.species_vocab_size + 1, emb_dim, padding_idx=0)
        self.move_emb = nn.Embedding(self.move_vocab_size + 1, emb_dim, padding_idx=0)

        self.state_in = nn.Sequential(
            nn.Linear(state_dim + emb_dim * 2, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
        )
        self.state_res = _ResBlock(d_model, dropout=dropout)

        self.action_in = nn.Sequential(
            nn.Linear(action_dim + emb_dim + d_model, d_model),
            nn.LayerNorm(d_model),
            nn.GELU(),
        )
        self.action_res = _ResBlock(d_model, dropout=dropout)

        enc_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=nhead,
            dim_feedforward=d_model * 2,
            dropout=dropout,
            activation="gelu",
            batch_first=True,
            norm_first=True,
        )
        self.candidate_attn = nn.TransformerEncoder(
            enc_layer,
            num_layers=num_attn_layers,
            enable_nested_tensor=False,
        )

        self.policy_head = nn.Sequential(
            nn.LayerNorm(d_model),
            nn.Linear(d_model, d_model // 2),
            nn.GELU(),
            nn.Linear(d_model // 2, 1),
        )

        self.pool_gate = nn.Linear(d_model, 1)
        self.value_head = nn.Sequential(
            nn.LayerNorm(d_model * 2),
            nn.Linear(d_model * 2, d_model // 2),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model // 2, 1),
        )

    def forward(
        self,
        states: torch.Tensor,            # [B, STATE_DIM]
        my_sp_ids: torch.Tensor,         # [B]
        opp_sp_ids: torch.Tensor,        # [B]
        actions: torch.Tensor,           # [B, A, ACTION_DIM]
        action_mask: torch.Tensor,       # [B, A] bool (True = legal)
        action_is_switch: torch.Tensor,  # [B, A] bool
        action_entity_ids: torch.Tensor, # [B, A] int64
    ) -> Tuple[torch.Tensor, torch.Tensor]:
        B, A, _ = actions.shape

        my_e = self.species_emb(my_sp_ids.clamp(0, self.species_vocab_size))
        opp_e = self.species_emb(opp_sp_ids.clamp(0, self.species_vocab_size))
        h_state = self.state_res(self.state_in(torch.cat([states, my_e, opp_e], dim=-1)))  # [B, D]

        # Entity embedding per candidate (species_emb for switches, move_emb for moves)
        sw_ids = action_entity_ids.clamp(0, self.species_vocab_size)
        mv_ids = action_entity_ids.clamp(0, self.move_vocab_size)
        e_sw = self.species_emb(sw_ids)
        e_mv = self.move_emb(mv_ids)
        act_e = torch.where(action_is_switch.unsqueeze(-1), e_sw, e_mv)  # [B, A, emb_dim]

        h_state_exp = h_state.unsqueeze(1).expand(B, A, self.d_model)
        h_act = self.action_res(self.action_in(torch.cat([actions, act_e, h_state_exp], dim=-1)))

        # Candidate self-attention comparing all legal options against each other
        pad_mask = ~action_mask
        h_ctx = self.candidate_attn(h_act, src_key_padding_mask=pad_mask)  # [B, A, D]

        # Masked policy logits
        logits = self.policy_head(h_ctx).squeeze(-1)  # [B, A]
        logits = logits.masked_fill(pad_mask, -1e9)

        # Attention-pooled value prediction
        pool_w = self.pool_gate(h_ctx).squeeze(-1).masked_fill(pad_mask, -1e9)
        pool_probs = F.softmax(pool_w, dim=-1).unsqueeze(-1)
        pooled_act = (h_ctx * pool_probs).sum(dim=1)  # [B, D]
        value_logit = self.value_head(torch.cat([h_state, pooled_act], dim=-1)).squeeze(-1)  # [B]
        return logits, value_logit
