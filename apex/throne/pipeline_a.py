"""Vendored from Throne / the crypto bot, read only, engine/trading/strategy_/features.py (create_lstm_features). Logic unchanged; only imports rewritten. 2026-11-08."""
import logging
import pandas as pd
import numpy as np
from typing import Dict
import sys
import os
from .ti import TechnicalIndicators
from datetime import datetime

_log = logging.getLogger(__name__)

def create_lstm_features(multi_tf_data: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """
    Create LSTM features from multi-timeframe data dengan real-time logic
    """
    
    # 1. Validate input
    required_tfs = ['1m', '5m', '30m', '1h']
    missing_tfs = [tf for tf in required_tfs if tf not in multi_tf_data]
    if missing_tfs:
        raise ValueError(f"Missing timeframes: {missing_tfs}")
    
    _log.debug("Creating LSTM features with real-time logic...")
    
    # 2. Helper functions (same as before)
    def get_close_price(df, tf):
        """Extract close price dari dataframe"""
        for col_name in ['close', 'Close', f'close_{tf}', f'Close_{tf}']:
            if col_name in df.columns:
                return df[col_name]
        
        for col in df.columns:
            if 'close' in col.lower():
                return df[col]
        
        raise ValueError(f"Close price column not found in {tf} data")
    
    def get_basic_ohlcv(df, tf):
        """Extract basic OHLCV data"""
        ohlcv = {}
        base_cols = ['open', 'high', 'low', 'close', 'volume']
        
        for col in base_cols:
            for variant in [col, col.title(), f'{col}_{tf}', f'{col.title()}_{tf}']:
                if variant in df.columns:
                    ohlcv[col.title()] = df[variant]
                    break
            else:
                raise ValueError(f"Column '{col}' not found in {tf} data")
        
        return pd.DataFrame(ohlcv, index=df.index)
    
    def apply_realtime_logic(df_tf, tf, close_1m_series):
        """Apply real-time close price update logic WITH proper alignment"""
        if tf == '1m':
            return df_tf  # No changes needed for 1m
        
        _log.debug("Applying real-time logic for %s (%d bars)", tf, len(df_tf))
        
        # Create new dataframe with 1-minute frequency index
        # Use the same index as close_1m_series to ensure alignment
        updated_df = pd.DataFrame(index=close_1m_series.index)
        
        # First, forward fill the original timeframe data to 1-minute intervals
        # This preserves the OHLV structure from original timeframe
        for col in ['Open', 'High', 'Low', 'Close', 'Volume']:
            if col in df_tf.columns:
                # Reindex to 1-minute frequency and forward fill
                updated_df[col] = df_tf[col].reindex(close_1m_series.index, method='ffill')
        
        # Now update the close price with real-time 1m close
        # This is the key: every minute gets the actual 1m close price
        updated_df['Close'] = close_1m_series.values

        # Update High/Low if the new close exceeds the boundaries
        # Vectorized (was a row-by-row loop — 100x faster on 130K rows)
        updated_df['High'] = updated_df[['High', 'Close']].max(axis=1)
        updated_df['Low'] = updated_df[['Low', 'Close']].min(axis=1)
        
        # For any remaining NaN values (shouldn't happen if data is complete)
        for col in ['Open', 'High', 'Low', 'Volume']:
            if col in updated_df.columns:
                updated_df[col] = updated_df[col].ffill()
        
        _log.debug("%s: resampled to %d 1-minute intervals", tf, len(updated_df))
        
        return updated_df
    # 3. Get base data dari 1m timeframe
    base_1m = multi_tf_data['1m'].copy()
    features_df = pd.DataFrame(index=base_1m.index)
    
    # 4. Get 1m close prices untuk update logic
    close_1m = get_close_price(base_1m, '1m')
    
    # 5. Process each timeframe dengan real-time logic + DEBUG
    
    # 1H timeframe (2 features)
    ohlcv_1h = get_basic_ohlcv(multi_tf_data['1h'], '1h')
    ohlcv_1h_updated = apply_realtime_logic(ohlcv_1h, '1h', close_1m)
    
    ti_1h = TechnicalIndicators(ohlcv_1h_updated)
    features_df['rsi_norm_1h'] = ti_1h.rsi_norm
    features_df['macd_norm_1h'] = ti_1h.macd_norm
    features_df['rsi_norm_1h'] = features_df['rsi_norm_1h'].rolling(window=60, min_periods=1).mean()
    features_df['macd_norm_1h'] = features_df['macd_norm_1h'].rolling(window=60, min_periods=1).mean()
    
    # 30M timeframe (2 features)
    ohlcv_30m = get_basic_ohlcv(multi_tf_data['30m'], '30m')
    ohlcv_30m_updated = apply_realtime_logic(ohlcv_30m, '30m', close_1m)
    
    ti_30m = TechnicalIndicators(ohlcv_30m_updated)
    features_df['rsi_norm_30m'] = ti_30m.rsi_norm
    features_df['bb_position_30m'] = ti_30m.bb_position
    features_df['rsi_norm_30m'] = features_df['rsi_norm_30m'].rolling(window=30, min_periods=1).mean()
    features_df['bb_position_30m'] = features_df['bb_position_30m'].rolling(window=30, min_periods=1).mean()
    
    # 5M timeframe (2 features)
    ohlcv_5m = get_basic_ohlcv(multi_tf_data['5m'], '5m')
    ohlcv_5m_updated = apply_realtime_logic(ohlcv_5m, '5m', close_1m)
    
    ti_5m = TechnicalIndicators(ohlcv_5m_updated)
    features_df['macd_norm_5m'] = ti_5m.macd_norm
    features_df['adx_norm_5m'] = ti_5m.adx_norm
    features_df['macd_norm_5m'] = features_df['macd_norm_5m'].rolling(window=5, min_periods=1).mean()
    features_df['adx_norm_5m'] = features_df['adx_norm_5m'].rolling(window=5, min_periods=1).mean()
    
    # 6. Derived features (1 feature)
    
    # Momentum convergence (MACD 1h+5m)
    features_df['momentum_convergence'] = (
        features_df['macd_norm_1h'] * 0.6 + 
        features_df['macd_norm_5m'] * 0.4
    )
    
    # 7. Final cleanup
    
    # Replace infinite values
    features_df = features_df.replace([np.inf, -np.inf], np.nan)
    
    # Forward fill untuk continuity (fixed deprecation warning)
    features_df = features_df.ffill().bfill().fillna(0.5)
    
    # Ensure all values are dalam 0-1 range
    features_df = features_df.clip(0, 1)
    
    # 8. Reorder columns (FIXED: 7 features total)
    final_features = [
        'rsi_norm_1h', 'macd_norm_1h',           # 2 features
        'rsi_norm_30m', 'bb_position_30m',       # 2 features
        'macd_norm_5m', 'adx_norm_5m',           # 2 features
        'momentum_convergence'                   # 1 feature
    ]
    
    features_df = features_df[final_features]
    
    # 9. Quality check
    _log.debug("Features created: %d samples x %d features, range=%.3f-%.3f",
               features_df.shape[0], features_df.shape[1],
               features_df.min().min(), features_df.max().max())
    
    return features_df

