//! Replays APEX's recorded book tape (data/hl/tape/book/<day>/<HH>.csv.gz, written by apex/hl_recorder.py) into one L2Book per coin.
//!
//! The file: gzip CSV, one gzip member per 15-second flush (so a crash loses only the last flush), a header row
//! `time,coin,side,level,px,sz,n`, then one row per level. One l2Book message is a run of consecutive rows with the same coin and
//! time: bids (side B) then asks (side A), level 0 best. Prices and sizes are the venue's own decimal strings, read here exactly.
//! A compacted hour is parquet plus perhaps a CSV tail; apex/tape_io.csv_bytes rebuilds its logical CSV, and the Python bridge
//! passes those bytes in, so this module only ever reads CSV.
//!
//! The tape has no sequence numbers, so time is the sequence (book.rs, Sequencing::Clock): a time that does not rise is marked
//! OutOfOrder or Duplicate and dropped; a silence longer than `max_gap_ms` (default 30 s, three missed snapshots) is marked Gap.
//! A message whose levels are not numbered 0, 1, 2 ... on each side, or do not parse, is marked Malformed.

use std::collections::BTreeMap;
use std::io::Read;

use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::book::{hex, BookSide, L2Book, Mark, Sequencing};
use crate::fixed::{Price, Qty};

pub const DEFAULT_MAX_GAP_MS: i64 = 30_000;

#[derive(Debug)]
pub enum TapeError {
    Io(String),
    Header(String),
}

impl std::fmt::Display for TapeError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            TapeError::Io(s) => write!(f, "tape read failed: {s}"),
            TapeError::Header(s) => write!(f, "tape header: {s}"),
        }
    }
}

impl std::error::Error for TapeError {}

struct Pending {
    coin: String,
    time: i64,
    rows: Vec<(u8, i64, String, String)>, // side, level, px, sz
}

/// One coin's replay, as reported.
#[derive(Debug, Clone, Serialize)]
pub struct CoinSummary {
    pub coin: String,
    pub snapshots: u64,
    pub dropped: u64,
    pub marks: Vec<Mark>,
    pub valid: bool,
    pub last_time: i64,
    pub best_bid: Option<String>,
    pub best_ask: Option<String>,
    pub level_changes: u64,
    pub state_hash: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct ReplaySummary {
    pub rows: u64,
    pub messages: u64,
    pub max_gap_ms: i64,
    pub coins: Vec<CoinSummary>,
    /// SHA-256 over every coin's state hash, coins in name order.
    pub tape_hash: String,
}

pub struct TapeReplay {
    pub max_gap_ms: i64,
    books: BTreeMap<String, L2Book>,
    level_changes: BTreeMap<String, u64>,
    pending: Option<Pending>,
    rows: u64,
    messages: u64,
}

impl TapeReplay {
    pub fn new(max_gap_ms: i64) -> TapeReplay {
        TapeReplay { max_gap_ms, books: BTreeMap::new(), level_changes: BTreeMap::new(), pending: None, rows: 0, messages: 0 }
    }

    /// Feed one logical CSV (an hour file's content). Hours must be fed in order; a message may not span two feeds.
    pub fn feed<R: Read>(&mut self, reader: R) -> Result<(), TapeError> {
        let mut rdr = csv::ReaderBuilder::new().has_headers(true).flexible(true).from_reader(reader);
        let head = rdr.headers().map_err(|e| TapeError::Header(e.to_string()))?.clone();
        let col = |name: &str| head.iter().position(|h| h == name).ok_or_else(|| TapeError::Header(format!("no column {name}")));
        let (it, ic, is, il, ip, iz) = (col("time")?, col("coin")?, col("side")?, col("level")?, col("px")?, col("sz")?);
        let mut rec = csv::StringRecord::new();
        loop {
            match rdr.read_record(&mut rec) {
                Ok(false) => break,
                Ok(true) => {}
                Err(e) => return Err(TapeError::Io(e.to_string())),
            }
            self.rows += 1;
            let get = |i: usize| rec.get(i).unwrap_or("");
            let coin = get(ic);
            let time = get(it).trim().parse::<i64>().unwrap_or(i64::MIN);
            let side = match get(is) {
                "B" => b'B',
                "A" => b'A',
                _ => b'?',
            };
            let level = get(il).trim().parse::<i64>().unwrap_or(-1);
            // a new message: another coin or time, or the same ones again from level 0 (a replayed snapshot right after itself)
            let same = matches!(&self.pending, Some(p) if p.coin == coin && p.time == time && !p.rows.iter().any(|r| r.0 == side && r.1 == level));
            if !same {
                self.flush();
                self.pending = Some(Pending { coin: coin.to_string(), time, rows: Vec::new() });
            }
            if let Some(p) = self.pending.as_mut() {
                p.rows.push((side, level, get(ip).to_string(), get(iz).to_string()));
            }
        }
        Ok(())
    }

    /// Feed a gzip file (multi-member, as the recorder writes it).
    pub fn feed_gz_file(&mut self, path: &std::path::Path) -> Result<(), TapeError> {
        let f = std::fs::File::open(path).map_err(|e| TapeError::Io(format!("{}: {e}", path.display())))?;
        self.feed(flate2::read::MultiGzDecoder::new(std::io::BufReader::new(f)))
    }

    fn flush(&mut self) {
        let Some(p) = self.pending.take() else { return };
        self.messages += 1;
        let book = self.books.entry(p.coin.clone()).or_insert_with(|| L2Book::new(Sequencing::Clock { max_gap_ms: self.max_gap_ms }));
        let parsed = parse_levels(&p.rows);
        let before = book.clone();
        match parsed {
            Some((bids, asks)) => {
                book.snapshot(p.time, p.time, &bids, &asks);
            }
            None => {
                book.malformed(p.time, p.time);
            }
        }
        let n = crate::book::diff(&before, book).len() as u64;
        *self.level_changes.entry(p.coin).or_insert(0) += n;
    }

    pub fn finish(mut self) -> ReplaySummary {
        self.flush();
        let mut coins = Vec::new();
        let mut all = Sha256::new();
        all.update(b"apex.tape.v1\0");
        for (coin, b) in &self.books {
            let h = b.state_hash();
            all.update((coin.len() as u64).to_le_bytes());
            all.update(coin.as_bytes());
            all.update(h);
            coins.push(CoinSummary {
                coin: coin.clone(),
                snapshots: b.snapshots,
                dropped: b.dropped,
                marks: b.marks.clone(),
                valid: b.is_valid(),
                last_time: b.last_time(),
                best_bid: b.best_bid().map(|(p, _)| p.to_string()),
                best_ask: b.best_ask().map(|(p, _)| p.to_string()),
                level_changes: self.level_changes.get(coin).copied().unwrap_or(0),
                state_hash: hex(&h),
            });
        }
        ReplaySummary { rows: self.rows, messages: self.messages, max_gap_ms: self.max_gap_ms, coins, tape_hash: hex(&all.finalize()) }
    }

    pub fn book(&self, coin: &str) -> Option<&L2Book> {
        self.books.get(coin)
    }
}

/// Levels 0..n on each side, each once, parsed exactly; None if anything is off.
fn parse_levels(rows: &[(u8, i64, String, String)]) -> Option<(Vec<(Price, Qty)>, Vec<(Price, Qty)>)> {
    let mut sides: [Vec<(i64, Price, Qty)>; 2] = [Vec::new(), Vec::new()];
    for (side, level, px, sz) in rows {
        let i = match side {
            b'B' => 0,
            b'A' => 1,
            _ => return None,
        };
        let p = Price::parse(px).ok()?;
        let q = Qty::parse(sz).ok()?;
        sides[i].push((*level, p, q));
    }
    let mut out: [Vec<(Price, Qty)>; 2] = [Vec::new(), Vec::new()];
    for (i, s) in sides.iter_mut().enumerate() {
        s.sort_by_key(|x| x.0);
        for (k, (level, p, q)) in s.iter().enumerate() {
            if *level != k as i64 {
                return None;
            }
            out[i].push((*p, *q));
        }
    }
    let [b, a] = out;
    Some((b, a))
}

/// Replay one logical CSV held in memory.
pub fn replay_csv_bytes(data: &[u8], max_gap_ms: i64) -> Result<ReplaySummary, TapeError> {
    let mut r = TapeReplay::new(max_gap_ms);
    r.feed(data)?;
    Ok(r.finish())
}

/// Replay hour files in the order given (.csv.gz, or plain .csv).
pub fn replay_files(paths: &[std::path::PathBuf], max_gap_ms: i64) -> Result<ReplaySummary, TapeError> {
    let mut r = TapeReplay::new(max_gap_ms);
    for p in paths {
        if p.extension().map(|e| e == "gz").unwrap_or(false) {
            r.feed_gz_file(p)?;
        } else {
            let f = std::fs::File::open(p).map_err(|e| TapeError::Io(format!("{}: {e}", p.display())))?;
            r.feed(std::io::BufReader::new(f))?;
        }
    }
    Ok(r.finish())
}

pub fn side_of(b: u8) -> Option<BookSide> {
    match b {
        b'B' => Some(BookSide::Bid),
        b'A' => Some(BookSide::Ask),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::book::MarkKind;
    use std::io::Write;

    fn snap(t: i64, coin: &str, bid: &str, ask: &str) -> String {
        format!("{t},{coin},B,0,{bid},1.5,3\n{t},{coin},B,1,{},2,1\n{t},{coin},A,0,{ask},0.25,1\n", (bid.parse::<f64>().unwrap() - 1.0))
    }

    fn tape() -> String {
        let mut s = String::from("time,coin,side,level,px,sz,n\n");
        s += &snap(10_000, "BTC", "97000", "97001");
        s += &snap(10_000, "ETH", "3000.5", "3000.6");
        s += &snap(20_000, "BTC", "97002", "97003");
        s += &snap(90_000, "BTC", "97004", "97005"); // 70 s silence: a gap
        s += &snap(80_000, "BTC", "97004", "97005"); // older than the last: out of order
        s += &snap(90_000, "ETH", "3001", "3001.1");
        s
    }

    #[test]
    fn marks_and_identical_hashes() {
        let a = replay_csv_bytes(tape().as_bytes(), DEFAULT_MAX_GAP_MS).unwrap();
        let b = replay_csv_bytes(tape().as_bytes(), DEFAULT_MAX_GAP_MS).unwrap();
        assert_eq!(a.tape_hash, b.tape_hash);
        let btc = &a.coins[0];
        assert_eq!(btc.coin, "BTC");
        assert_eq!(btc.snapshots, 3);
        let kinds: Vec<MarkKind> = btc.marks.iter().map(|m| m.kind).collect();
        assert_eq!(kinds, vec![MarkKind::Gap, MarkKind::OutOfOrder]);
        assert_eq!(btc.best_bid.as_deref(), Some("97004"));
        let eth = &a.coins[1];
        assert_eq!(eth.marks.len(), 1); // 80 s between its two snapshots
        assert_eq!(a.messages, 6);
        let other = replay_csv_bytes(tape().replace("97004,1.5", "97004,1.6").as_bytes(), DEFAULT_MAX_GAP_MS).unwrap();
        assert_ne!(other.tape_hash, a.tape_hash);
    }

    #[test]
    fn gzip_members_and_bad_rows() {
        let dir = std::env::temp_dir().join(format!("apex_core_tape_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let p = dir.join("00.csv.gz");
        let t = tape();
        let (head, rest) = t.split_at(t.find("20000").unwrap());
        let mut f = std::fs::File::create(&p).unwrap();
        for part in [head, rest] {
            let mut e = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
            e.write_all(part.as_bytes()).unwrap();
            f.write_all(&e.finish().unwrap()).unwrap();
        }
        drop(f);
        let a = replay_files(&[p.clone()], DEFAULT_MAX_GAP_MS).unwrap();
        assert_eq!(a.tape_hash, replay_csv_bytes(t.as_bytes(), DEFAULT_MAX_GAP_MS).unwrap().tape_hash);
        let bad = "time,coin,side,level,px,sz,n\n1000,X,B,0,abc,1,1\n1000,X,A,0,2,1,1\n2000,X,B,1,1,1,1\n";
        let r = replay_csv_bytes(bad.as_bytes(), DEFAULT_MAX_GAP_MS).unwrap();
        let kinds: Vec<MarkKind> = r.coins[0].marks.iter().map(|m| m.kind).collect();
        assert_eq!(kinds, vec![MarkKind::Malformed, MarkKind::Malformed]);
        std::fs::remove_dir_all(&dir).ok();
    }
}
