//! An L2 order book built from snapshots and deltas, that marks every sequence gap and out-of-order message and never applies a
//! delta across one.
//!
//! Two kinds of feed:
//!   - Strict: messages carry a sequence number that must rise by exactly one (a venue's diff feed, or the matching engine's own
//!     level events, engine.rs). A gap makes the book invalid: later deltas are dropped and counted until a snapshot arrives.
//!   - Clock: snapshots ordered by time, where a gap is a silence longer than `max_gap_ms`. This is APEX's tape: the recorder keeps a
//!     20-level snapshot per coin every 10 s (hl_recorder.BOOK_EVERY_MS) and no deltas or sequence numbers, so a reconnect shows up
//!     as missing snapshots, and a replayed or re-merged file as a time that does not rise.
//! A message that does not move the sequence forward (duplicate or older) is marked and dropped, never applied.
//!
//! The state hash is SHA-256 over a fixed binary layout of integers only, so one input gives one hash on every machine.

use std::collections::BTreeMap;

use serde::Serialize;
use sha2::{Digest, Sha256};

use crate::fixed::{Price, Qty};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub enum BookSide {
    Bid,
    Ask,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Sequencing {
    /// Each message's seq must be the last + 1.
    Strict,
    /// seq is a time in ms; a rise of more than max_gap_ms is a gap.
    Clock { max_gap_ms: i64 },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum MarkKind {
    Gap,
    OutOfOrder,
    Duplicate,
    DeltaBeforeSnapshot,
    Crossed,
    Malformed,
}

impl MarkKind {
    fn code(self) -> u8 {
        match self {
            MarkKind::Gap => 1,
            MarkKind::OutOfOrder => 2,
            MarkKind::Duplicate => 3,
            MarkKind::DeltaBeforeSnapshot => 4,
            MarkKind::Crossed => 5,
            MarkKind::Malformed => 6,
        }
    }
}

/// One thing the replay refused to pass over silently.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Mark {
    pub kind: MarkKind,
    /// The message's sequence (a time in ms on the tape).
    pub seq: i64,
    /// The sequence before it, if any.
    pub last: Option<i64>,
    pub time_ms: i64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Applied {
    Applied,
    /// Applied, after marking a gap before it (a snapshot heals a gap).
    AppliedAfterGap,
    Dropped(MarkKind),
    /// In sequence, but the book is invalid after a gap and only a snapshot can repair it.
    SkippedWhileInvalid,
}

enum Verdict {
    First,
    InOrder,
    Gap,
    Duplicate,
    OutOfOrder,
}

#[derive(Debug, Clone)]
pub struct L2Book {
    pub sequencing: Sequencing,
    bids: BTreeMap<Price, Qty>,
    asks: BTreeMap<Price, Qty>,
    last_seq: Option<i64>,
    last_time: i64,
    had_snapshot: bool,
    valid: bool,
    pub marks: Vec<Mark>,
    pub snapshots: u64,
    pub deltas: u64,
    pub dropped: u64,
    pub skipped_while_invalid: u64,
    rolling: [u8; 32],
}

fn ordered(levels: &[(Price, Qty)], descending: bool) -> bool {
    levels.windows(2).all(|w| if descending { w[0].0 > w[1].0 } else { w[0].0 < w[1].0 })
}

impl L2Book {
    pub fn new(sequencing: Sequencing) -> L2Book {
        L2Book {
            sequencing,
            bids: BTreeMap::new(),
            asks: BTreeMap::new(),
            last_seq: None,
            last_time: i64::MIN,
            had_snapshot: false,
            valid: false,
            marks: Vec::new(),
            snapshots: 0,
            deltas: 0,
            dropped: 0,
            skipped_while_invalid: 0,
            rolling: [0u8; 32],
        }
    }

    fn verdict(&self, seq: i64) -> Verdict {
        let Some(last) = self.last_seq else { return Verdict::First };
        if seq == last {
            return Verdict::Duplicate;
        }
        if seq < last {
            return Verdict::OutOfOrder;
        }
        let gap = match self.sequencing {
            Sequencing::Strict => seq != last + 1,
            Sequencing::Clock { max_gap_ms } => seq - last > max_gap_ms,
        };
        if gap {
            Verdict::Gap
        } else {
            Verdict::InOrder
        }
    }

    fn mark(&mut self, kind: MarkKind, seq: i64, time_ms: i64) {
        self.marks.push(Mark { kind, seq, last: self.last_seq, time_ms });
    }

    fn roll(&mut self, tag: u8, seq: i64, time_ms: i64, body: &[(Price, Qty)], body2: &[(Price, Qty)]) {
        let mut h = Sha256::new();
        h.update(self.rolling);
        h.update([tag]);
        h.update(seq.to_le_bytes());
        h.update(time_ms.to_le_bytes());
        for part in [body, body2] {
            h.update((part.len() as u64).to_le_bytes());
            for (p, q) in part {
                h.update(p.0.to_le_bytes());
                h.update(q.0.to_le_bytes());
            }
        }
        self.rolling = h.finalize().into();
    }

    fn check_crossed(&mut self, seq: i64, time_ms: i64) {
        if let (Some(b), Some(a)) = (self.best_bid(), self.best_ask()) {
            if b.0 >= a.0 {
                self.mark(MarkKind::Crossed, seq, time_ms);
            }
        }
    }

    /// A full book. bids best (highest) first, asks best (lowest) first, as the venue sends them.
    pub fn snapshot(&mut self, seq: i64, time_ms: i64, bids: &[(Price, Qty)], asks: &[(Price, Qty)]) -> Applied {
        let v = self.verdict(seq);
        match v {
            Verdict::Duplicate | Verdict::OutOfOrder => {
                let k = if matches!(v, Verdict::Duplicate) { MarkKind::Duplicate } else { MarkKind::OutOfOrder };
                self.mark(k, seq, time_ms);
                self.dropped += 1;
                return Applied::Dropped(k);
            }
            Verdict::Gap => self.mark(MarkKind::Gap, seq, time_ms),
            Verdict::First | Verdict::InOrder => {}
        }
        let sane = ordered(bids, true)
            && ordered(asks, false)
            && bids.iter().chain(asks.iter()).all(|(p, q)| p.0 > 0 && q.0 > 0);
        if !sane {
            self.mark(MarkKind::Malformed, seq, time_ms);
            self.last_seq = Some(seq);
            self.last_time = time_ms;
            self.valid = false;
            self.dropped += 1;
            return Applied::Dropped(MarkKind::Malformed);
        }
        self.bids = bids.iter().copied().collect();
        self.asks = asks.iter().copied().collect();
        self.last_seq = Some(seq);
        self.last_time = time_ms;
        self.had_snapshot = true;
        self.valid = true;
        self.snapshots += 1;
        self.roll(b'S', seq, time_ms, bids, asks);
        self.check_crossed(seq, time_ms);
        if matches!(v, Verdict::Gap) {
            Applied::AppliedAfterGap
        } else {
            Applied::Applied
        }
    }

    /// A message that could not be read: it still takes its place in the sequence, so order and gap checks stay honest, and it
    /// makes the book invalid until the next good snapshot.
    pub fn malformed(&mut self, seq: i64, time_ms: i64) -> Applied {
        match self.verdict(seq) {
            Verdict::Duplicate => {
                self.mark(MarkKind::Duplicate, seq, time_ms);
                self.dropped += 1;
                return Applied::Dropped(MarkKind::Duplicate);
            }
            Verdict::OutOfOrder => {
                self.mark(MarkKind::OutOfOrder, seq, time_ms);
                self.dropped += 1;
                return Applied::Dropped(MarkKind::OutOfOrder);
            }
            Verdict::Gap => self.mark(MarkKind::Gap, seq, time_ms),
            Verdict::First | Verdict::InOrder => {}
        }
        self.mark(MarkKind::Malformed, seq, time_ms);
        self.last_seq = Some(seq);
        self.last_time = time_ms;
        self.valid = false;
        self.dropped += 1;
        Applied::Dropped(MarkKind::Malformed)
    }

    /// One level's new total size (zero removes it).
    pub fn delta(&mut self, seq: i64, time_ms: i64, side: BookSide, px: Price, sz: Qty) -> Applied {
        if !self.had_snapshot {
            self.mark(MarkKind::DeltaBeforeSnapshot, seq, time_ms);
            self.dropped += 1;
            return Applied::Dropped(MarkKind::DeltaBeforeSnapshot);
        }
        match self.verdict(seq) {
            Verdict::Duplicate => {
                self.mark(MarkKind::Duplicate, seq, time_ms);
                self.dropped += 1;
                return Applied::Dropped(MarkKind::Duplicate);
            }
            Verdict::OutOfOrder => {
                self.mark(MarkKind::OutOfOrder, seq, time_ms);
                self.dropped += 1;
                return Applied::Dropped(MarkKind::OutOfOrder);
            }
            Verdict::Gap => {
                self.mark(MarkKind::Gap, seq, time_ms);
                self.last_seq = Some(seq);
                self.last_time = time_ms;
                self.valid = false;
                self.dropped += 1;
                return Applied::Dropped(MarkKind::Gap);
            }
            Verdict::First | Verdict::InOrder => {}
        }
        self.last_seq = Some(seq);
        self.last_time = time_ms;
        if !self.valid {
            self.skipped_while_invalid += 1;
            return Applied::SkippedWhileInvalid;
        }
        if px.0 <= 0 || sz.0 < 0 {
            self.mark(MarkKind::Malformed, seq, time_ms);
            self.valid = false;
            self.dropped += 1;
            return Applied::Dropped(MarkKind::Malformed);
        }
        let map = match side {
            BookSide::Bid => &mut self.bids,
            BookSide::Ask => &mut self.asks,
        };
        if sz.0 == 0 {
            map.remove(&px);
        } else {
            map.insert(px, sz);
        }
        self.deltas += 1;
        let tag = if side == BookSide::Bid { b'b' } else { b'a' };
        self.roll(tag, seq, time_ms, &[(px, sz)], &[]);
        self.check_crossed(seq, time_ms);
        Applied::Applied
    }

    pub fn is_valid(&self) -> bool {
        self.valid
    }

    pub fn last_seq(&self) -> Option<i64> {
        self.last_seq
    }

    pub fn last_time(&self) -> i64 {
        self.last_time
    }

    pub fn best_bid(&self) -> Option<(Price, Qty)> {
        self.bids.iter().next_back().map(|(p, q)| (*p, *q))
    }

    pub fn best_ask(&self) -> Option<(Price, Qty)> {
        self.asks.iter().next().map(|(p, q)| (*p, *q))
    }

    /// Best first.
    pub fn levels(&self, side: BookSide) -> Vec<(Price, Qty)> {
        match side {
            BookSide::Bid => self.bids.iter().rev().map(|(p, q)| (*p, *q)).collect(),
            BookSide::Ask => self.asks.iter().map(|(p, q)| (*p, *q)).collect(),
        }
    }

    /// Hash of the whole state: the book, the sequence position, the counters, every mark and the rolling hash of what was applied.
    pub fn state_hash(&self) -> [u8; 32] {
        let mut h = Sha256::new();
        h.update(b"apex.l2book.v1\0");
        h.update([self.valid as u8, self.had_snapshot as u8]);
        h.update(self.last_seq.unwrap_or(i64::MIN).to_le_bytes());
        h.update(self.last_time.to_le_bytes());
        for side in [BookSide::Bid, BookSide::Ask] {
            let lv = self.levels(side);
            h.update((lv.len() as u64).to_le_bytes());
            for (p, q) in lv {
                h.update(p.0.to_le_bytes());
                h.update(q.0.to_le_bytes());
            }
        }
        for n in [self.snapshots, self.deltas, self.dropped, self.skipped_while_invalid, self.marks.len() as u64] {
            h.update(n.to_le_bytes());
        }
        for m in &self.marks {
            h.update([m.kind.code()]);
            h.update(m.seq.to_le_bytes());
            h.update(m.last.unwrap_or(i64::MIN).to_le_bytes());
            h.update(m.time_ms.to_le_bytes());
        }
        h.update(self.rolling);
        h.finalize().into()
    }
}

/// The deltas that turn book `a` into book `b` (zero size removes a level), bids then asks, each by price ascending.
pub fn diff(a: &L2Book, b: &L2Book) -> Vec<(BookSide, Price, Qty)> {
    let mut out = Vec::new();
    for (side, x, y) in [(BookSide::Bid, &a.bids, &b.bids), (BookSide::Ask, &a.asks, &b.asks)] {
        let mut keys: Vec<Price> = x.keys().chain(y.keys()).copied().collect();
        keys.sort();
        keys.dedup();
        for k in keys {
            match (x.get(&k), y.get(&k)) {
                (Some(q1), Some(q2)) if q1 == q2 => {}
                (_, Some(q2)) => out.push((side, k, *q2)),
                (Some(_), None) => out.push((side, k, Qty::ZERO)),
                (None, None) => {}
            }
        }
    }
    out
}

pub fn hex(h: &[u8]) -> String {
    h.iter().map(|b| format!("{b:02x}")).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lv(v: &[(&str, &str)]) -> Vec<(Price, Qty)> {
        v.iter().map(|(p, q)| (Price::parse(p).unwrap(), Qty::parse(q).unwrap())).collect()
    }

    #[test]
    fn strict_gap_invalidates_until_snapshot() {
        let mut b = L2Book::new(Sequencing::Strict);
        assert_eq!(b.snapshot(1, 0, &lv(&[("100", "1")]), &lv(&[("101", "2")])), Applied::Applied);
        assert_eq!(b.delta(2, 0, BookSide::Bid, Price::parse("100").unwrap(), Qty::parse("3").unwrap()), Applied::Applied);
        assert_eq!(b.delta(4, 0, BookSide::Bid, Price::parse("99").unwrap(), Qty::parse("1").unwrap()), Applied::Dropped(MarkKind::Gap));
        assert!(!b.is_valid());
        assert_eq!(b.delta(5, 0, BookSide::Bid, Price::parse("98").unwrap(), Qty::parse("1").unwrap()), Applied::SkippedWhileInvalid);
        assert_eq!(b.delta(5, 0, BookSide::Bid, Price::parse("98").unwrap(), Qty::parse("1").unwrap()), Applied::Dropped(MarkKind::Duplicate));
        assert_eq!(b.delta(3, 0, BookSide::Bid, Price::parse("98").unwrap(), Qty::parse("1").unwrap()), Applied::Dropped(MarkKind::OutOfOrder));
        assert_eq!(b.snapshot(9, 0, &lv(&[("100", "1")]), &lv(&[("101", "2")])), Applied::AppliedAfterGap);
        assert!(b.is_valid());
        let kinds: Vec<MarkKind> = b.marks.iter().map(|m| m.kind).collect();
        assert_eq!(kinds, vec![MarkKind::Gap, MarkKind::Duplicate, MarkKind::OutOfOrder, MarkKind::Gap]);
        assert_eq!(b.best_bid().unwrap().1, Qty::parse("1").unwrap());
    }

    #[test]
    fn clock_feed_and_malformed() {
        let mut b = L2Book::new(Sequencing::Clock { max_gap_ms: 30_000 });
        b.snapshot(10_000, 10_000, &lv(&[("100", "1")]), &lv(&[("101", "1")]));
        assert_eq!(b.snapshot(20_000, 20_000, &lv(&[("100", "1")]), &lv(&[("101", "1")])), Applied::Applied);
        assert_eq!(b.snapshot(90_000, 90_000, &lv(&[("100", "1")]), &lv(&[("101", "1")])), Applied::AppliedAfterGap);
        assert_eq!(b.snapshot(80_000, 80_000, &lv(&[("100", "1")]), &lv(&[("101", "1")])), Applied::Dropped(MarkKind::OutOfOrder));
        assert_eq!(b.snapshot(95_000, 95_000, &lv(&[("100", "1"), ("100.5", "1")]), &[]), Applied::Dropped(MarkKind::Malformed));
        assert!(!b.is_valid());
        b.snapshot(96_000, 96_000, &lv(&[("102", "1")]), &lv(&[("101", "1")]));
        assert_eq!(b.marks.last().unwrap().kind, MarkKind::Crossed);
    }

    #[test]
    fn diff_rebuilds_the_next_book_and_hash_is_stable() {
        let mut a = L2Book::new(Sequencing::Strict);
        a.snapshot(1, 0, &lv(&[("100", "1"), ("99", "2")]), &lv(&[("101", "2"), ("102", "5")]));
        let mut b = L2Book::new(Sequencing::Strict);
        b.snapshot(1, 0, &lv(&[("100", "4"), ("98", "2")]), &lv(&[("101", "2"), ("103", "1")]));
        let mut c = a.clone();
        for (i, (side, p, q)) in diff(&a, &b).into_iter().enumerate() {
            assert_eq!(c.delta(2 + i as i64, 0, side, p, q), Applied::Applied);
        }
        assert_eq!(c.levels(BookSide::Bid), b.levels(BookSide::Bid));
        assert_eq!(c.levels(BookSide::Ask), b.levels(BookSide::Ask));
        let again = {
            let mut d = L2Book::new(Sequencing::Strict);
            d.snapshot(1, 0, &lv(&[("100", "1"), ("99", "2")]), &lv(&[("101", "2"), ("102", "5")]));
            d
        };
        assert_eq!(a.state_hash(), again.state_hash());
        assert_ne!(a.state_hash(), b.state_hash());
    }
}
