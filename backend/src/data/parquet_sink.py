"""
src/data/parquet_sink.py
Asynchronous tick sink writing daily ticks to Apache Parquet files.
Prevents SQLite database bloat and enables fast historical replay.
"""
from pathlib import Path
from datetime import datetime
from decimal import Decimal
from typing import List, Dict, Any, Optional
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import logging

logger = logging.getLogger("TradeBot.ParquetSink")

class DailyTickParquetSink:
    def __init__(self, base_directory: str = "./data/ticks"):
        self.base_dir = Path(base_directory)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._buffer: List[Dict[str, Any]] = []

    def record_tick(
        self,
        timestamp: datetime,
        symbol: str,
        ltp: Decimal,
        volume: int = 0,
    ) -> None:
        self._buffer.append({
            "timestamp": timestamp,
            "symbol": symbol,
            "ltp": float(ltp),
            "volume": volume
        })

    def flush_to_disk(self, trading_date: str) -> Optional[Path]:
        """Flushes in-memory ticks to {trading_date}.parquet"""
        if not self._buffer:
            logger.info("No ticks buffered to flush.")
            return None

        df = pd.DataFrame(self._buffer)
        output_file = self.base_dir / f"ticks_{trading_date}.parquet"
        # Append to an existing file for the day: a mid-day flush or a restart used to overwrite
        # (and silently lose) everything flushed earlier.
        if output_file.exists():
            df = pd.concat([pd.read_parquet(output_file), df], ignore_index=True)

        table = pa.Table.from_pandas(df)
        tmp = output_file.with_suffix(".parquet.tmp")
        pq.write_table(table, tmp, compression="SNAPPY")
        tmp.replace(output_file)

        logger.info(f"Successfully flushed {len(self._buffer)} ticks to {output_file}")
        self._buffer.clear()
        return output_file

