from __future__ import annotations
"""Vendored from Throne / the crypto bot, read only, engine/trading/strategy_/model.py. Logic unchanged; only imports rewritten. 2026-11-08."""
"""
LSTM model architecture for the MT5-native trading bot.

Contains only the broker-agnostic PyTorch architecture and configuration.
No Binance imports. No data fetching. No live connectivity.

Training is offline-only (see archive/model_original.py and strategy_/train.py).
Inference is handled by strategy_/signal_service.py.
"""

import torch
import torch.nn as nn
import numpy as np

torch.serialization.add_safe_globals([
    np.dtypes.Int64DType,
    np.dtypes.Float64DType,
    np.dtypes.Float32DType,
])
torch.serialization.add_safe_globals([np._core.multiarray._reconstruct])


# ---------------------------------------------------------------------------
# Model configuration constants (must match saved checkpoint)
# ---------------------------------------------------------------------------

class ModelConfig:
    INPUT_SIZE:     int   = 7        # 7 broker-agnostic features
    HIDDEN_SIZE:    int   = 128
    NUM_LAYERS:     int   = 3
    DROPOUT_LSTM:   float = 0.3
    DROPOUT_FC:     float = 0.4
    SEQUENCE_LENGTH: int  = 60

    # Decision thresholds — used by signal_service.py
    BUY_THRESHOLD:  float =  0.7
    SELL_THRESHOLD: float = -0.7
    NEUTRAL_HIGH:   float =  0.6
    NEUTRAL_LOW:    float = -0.6

    USE_CONFIDENCE_SCALING: bool = False


# ---------------------------------------------------------------------------
# Temporal Attention
# ---------------------------------------------------------------------------

class TemporalAttention(nn.Module):
    """
    Scaled dot-product self-attention over LSTM hidden states.
    Input:  (batch, seq_len, hidden_size)
    Output: (batch, hidden_size)  — attention-weighted summary
    """

    def __init__(self, hidden_size: int) -> None:
        super().__init__()
        self.query = nn.Linear(hidden_size, hidden_size)
        self.key = nn.Linear(hidden_size, hidden_size)
        self.value = nn.Linear(hidden_size, hidden_size)
        self.scale = hidden_size ** 0.5

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        # x: (batch, seq_len, hidden)
        Q = self.query(x)
        K = self.key(x)
        V = self.value(x)

        # (batch, seq_len, seq_len)
        attn_weights = torch.bmm(Q, K.transpose(1, 2)) / self.scale
        attn_weights = torch.softmax(attn_weights, dim=-1)

        # (batch, seq_len, hidden)
        context = torch.bmm(attn_weights, V)

        # Take weighted mean across time (more robust than last-step only)
        return context.mean(dim=1)  # (batch, hidden)


# ---------------------------------------------------------------------------
# Neural network architectures
# ---------------------------------------------------------------------------

class ImprovedLSTM(nn.Module):
    """
    LSTM model trained on 7 normalised technical features.
    Output: single scalar in range [-1, 1] via tanh activation.
    Positive → bullish signal, negative → bearish signal.
    """

    def __init__(
        self,
        input_size:  int = ModelConfig.INPUT_SIZE,
        hidden_size: int = ModelConfig.HIDDEN_SIZE,
        num_layers:  int = ModelConfig.NUM_LAYERS,
    ) -> None:
        super().__init__()

        self.lstm = nn.LSTM(
            input_size=input_size,
            hidden_size=hidden_size,
            num_layers=num_layers,
            batch_first=True,
            dropout=ModelConfig.DROPOUT_LSTM if num_layers > 1 else 0,
        )

        self.fc1 = nn.Linear(hidden_size, hidden_size // 2)
        self.fc2 = nn.Linear(hidden_size // 2, 32)
        self.dropout1 = nn.Dropout(ModelConfig.DROPOUT_FC)
        self.dropout2 = nn.Dropout(ModelConfig.DROPOUT_FC * 0.7)
        self.decision_head = nn.Linear(32, 1)

        self.confidence_head = (
            nn.Linear(32, 1) if ModelConfig.USE_CONFIDENCE_SCALING else None
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        lstm_out, _ = self.lstm(x)
        last = lstm_out[:, -1, :]

        x = torch.relu(self.fc1(last))
        x = self.dropout1(x)
        x = torch.relu(self.fc2(x))
        x = self.dropout2(x)

        decision = torch.tanh(self.decision_head(x)).squeeze(-1)

        if ModelConfig.USE_CONFIDENCE_SCALING and self.confidence_head is not None:
            confidence = torch.sigmoid(self.confidence_head(x)).squeeze(-1)
            return decision * confidence

        return decision


class AttentionLSTM(nn.Module):
    """
    LSTM + Temporal Attention for new per-asset-class models.

    Instead of using only the last hidden state, applies self-attention
    across all time steps to capture long-range dependencies.

    Same input/output contract as ImprovedLSTM:
      Input:  (batch, seq_len, input_size)
      Output: scalar in [-1, 1] via tanh
    """

    def __init__(
        self,
        input_size:  int = ModelConfig.INPUT_SIZE,
        hidden_size: int = ModelConfig.HIDDEN_SIZE,
        num_layers:  int = ModelConfig.NUM_LAYERS,
    ) -> None:
        super().__init__()

        self.lstm = nn.LSTM(
            input_size=input_size,
            hidden_size=hidden_size,
            num_layers=num_layers,
            batch_first=True,
            dropout=ModelConfig.DROPOUT_LSTM if num_layers > 1 else 0,
        )

        self.attention = TemporalAttention(hidden_size)
        self.layer_norm = nn.LayerNorm(hidden_size)

        self.fc1 = nn.Linear(hidden_size, hidden_size // 2)
        self.fc2 = nn.Linear(hidden_size // 2, 32)
        self.dropout1 = nn.Dropout(ModelConfig.DROPOUT_FC)
        self.dropout2 = nn.Dropout(ModelConfig.DROPOUT_FC * 0.7)
        self.decision_head = nn.Linear(32, 1)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        lstm_out, _ = self.lstm(x)  # (batch, seq_len, hidden)

        # Attention-weighted context instead of last-step only
        context = self.attention(lstm_out)  # (batch, hidden)
        context = self.layer_norm(context)

        x = torch.relu(self.fc1(context))
        x = self.dropout1(x)
        x = torch.relu(self.fc2(x))
        x = self.dropout2(x)

        return torch.tanh(self.decision_head(x)).squeeze(-1)
