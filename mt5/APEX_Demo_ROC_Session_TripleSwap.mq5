//+------------------------------------------------------------------+
//| APEX_Demo_ROC_Session_TripleSwap.mq5                              |
//|                                                                  |
//| IC Markets MT5 DEMO desk (Wave 42-D): V1 ROC-reset, the S1-S3     |
//| session desk and the Wednesday triple-swap carry.                 |
//|                                                                  |
//| STRICTLY DEMO ONLY. Nothing can switch the gate off: no input or   |
//| setting allows a live account. OnInit and every order send need   |
//| ALL of:                                                           |
//|   * DemoOnlyGuard and LiveAccountHardBlock true;                  |
//|   * ACCOUNT_TRADE_MODE == ACCOUNT_TRADE_MODE_DEMO;                |
//|   * a server name that contains "demo" and none of live, real,    |
//|     contest, prod;                                                |
//|   * an IC Markets demo server name whenever orders may be sent    |
//|     (RequireICMarketsDemoServer, default true, holds the          |
//|     signal-only mode to it as well).                              |
//| A refusal calls ExpertRemove() and OnInit returns INIT_FAILED.    |
//|                                                                  |
//| Twin of apex/mt5_demo_desk.py. Every input below is a key of      |
//| mt5/sets/APEX_Demo_ROC_Session_TripleSwap.set with the same name  |
//| and default (tests/test_wave42d_mt5_ea_parity.py fails on drift). |
//| Registrations: docs/pending/roc_reset_v1.md and                   |
//| docs/pending/cfd_triple_swap_mt5_demo.md. Runbook:                |
//| docs/MT5_DEMO_GOLIVE_RUNBOOK.md.                                  |
//|                                                                  |
//| DryRunSignalJournalOnly is true by default: the EA computes every |
//| decision, runs every gate and sizing rule, writes one JSON line   |
//| per event to MQL5\Files\APEX_Demo_Signals.jsonl and sends NOTHING.|
//| The owner turns order execution on by setting it false.           |
//+------------------------------------------------------------------+
#property copyright "APEX Quant Desk"
#property version   "22.10"
#property description "APEX IC Markets MT5 DEMO desk: V1 ROC-reset, S1-S3 session desk, Wednesday triple-swap carry."
#property description "DEMO ONLY: refuses to start on any account that is not an IC Markets demo account. There is no way around the gate."
#property strict

#include <Trade\Trade.mqh>

//+------------------------------------------------------------------+
//| Inputs. The first 36 mirror the preset 1-to-1; the last block is   |
//| EA-only (the preset does not carry it, so these defaults apply).  |
//+------------------------------------------------------------------+
input group "Demo-only hard block (must stay true: the EA refuses to start otherwise)"
input bool   DemoOnlyGuard               = true;
input bool   LiveAccountHardBlock        = true;

input group "Risk (caps: a value looser than the registered cap is refused at start-up)"
input double MaxRiskPerTradePct          = 0.50;
input double MaxDailyLossPct             = 2.00;
input double MaxDrawdownPct              = 8.00;
input long   MagicNumber                 = 22041;
input double LotStep                     = 0.01;
input bool   ProtectiveStopRequired      = true;
input bool   RiskReductionsNeverBlocked  = true;

input group "V1 ROC-reset (daily bars, long only)"
input bool   EnableV1RocReset            = true;
input string V1Symbols                   = "US500,USTEC,DE40,XAUUSD,XAGUSD,EURUSD,USDJPY,GBPUSD";
input int    V1RocPeriod                 = 50;
input int    V1PeakWindow                = 60;
input int    V1MaPeriod                  = 200;
input int    V1MaSlopeBars               = 20;
input int    V1AtrPeriod                 = 20;
input double V1AtrStopMult               = 3.0;
input double V1RocStopPct                = 10.0;
input int    V1MaxHoldSessions           = 63;
input string V1PeakMinPctList            = "10,20";
input string V1ResetBandPctList          = "2,5";
input string V1TrailAtrList              = "3,off";

input group "S1-S3 session desk"
input bool   EnableSessionDesk           = true;
input string SessionSymbols              = "US500,USTEC,US30,XAUUSD,XAGUSD";
input int    SessionRankLookback         = 252;
input int    SessionWindowLookback       = 120;
input double SessionWindowTMin           = 2.0;

input group "Wednesday triple-swap carry"
input bool   EnableTripleSwap            = true;
input string TripleSwapRolloverClock     = "NY1700_WEDNESDAY";
input int    TripleSwapEntryWindowMin    = 15;
input int    TripleSwapQuoteMaxAgeSec    = 30;
input double TripleSwapAdverseFloorBp    = 5;
input double TripleSwapSlippageBp        = 1;
input double TripleSwapMaxLotPerLeg      = 0.25;
input double TripleSwapStopBp            = 50;
input double TripleSwapHedgeResidualPct  = 5;

input group "EA-only (not in the preset)"
input bool   RequireICMarketsDemoServer  = true;
input bool   DryRunSignalJournalOnly     = true;
input double CommissionUsdPerLotPerSide  = 3.50;
input double SessionSideCostBp           = 10.0;
input double SessionFinancingAnnualPct   = 5.5;

//+------------------------------------------------------------------+
//| Registered constants (apex/mt5_demo_desk.py)                      |
//+------------------------------------------------------------------+
#define EA_NAME            "APEX_Demo_ROC_Session_TripleSwap"
#define EA_VERSION         "22.10"
#define JOURNAL_SCHEMA     "apex.mt5_ea_journal.v1"
#define REGISTERED_MAGIC   22041
#define CAP_RISK_PCT       0.50
#define CAP_DAILY_LOSS_PCT 2.00
#define CAP_DRAWDOWN_PCT   8.00
#define NY_PLUS_SERVER_SEC 25200            // IC Markets server clock = New York + 7 h, so 00:00 server = 17:00 New York
#define SECONDS_PER_DAY    86400

const string kJournalFile     = "APEX_Demo_Signals.jsonl";
const string kHaltFile        = "APEX_Demo_HALT.flag";   // create it in MQL5\Files to block every new entry
const string kGvPrefix        = "APEXD22041_";
const string kClientPrefix    = "APEXD-";                // same prefix as apex.mt5_demo_desk (comment "APEXD-<12 hex>")
const int    SIGMA_YEAR       = 252;                     // V1 volatility window (ROC observations)
const int    SIGMA_MIN        = 126;                     // minimum ROC observations for the volatility
const int    VOL_N            = 90;                      // V1 annual-volatility window (daily returns)
const int    S3_MIN_OBS       = 60;
const int    S3_MIN_BARS      = 3;
const double CASH_SESSION_HOURS = 6.5;
const int    kV1History       = 700;                     // closed D1 bars fetched per V1 symbol
const int    kM30History      = 20000;                   // closed M30 bars fetched per session symbol
const int    kH1History       = 6000;                    // closed H1 bars fetched for the S3 gold windows
const int    kV1EntryWindowSec = 21600;                  // a V1 entry is only taken within 6 h of the D1 open that follows its decision
const int    kSessionGraceSec = 30;                      // S1/S2 quotes are taken within 30 s of 16:00 / 09:30 New York
const int    kCarryExitDelaySec = 300;                   // the carry is closed 5 min after the 17:00 New York rollover
const double kMaxMarginUsePct = 20.0;                    // used + proposed margin stays within 20% of equity
const double kRiskHeadroom    = 0.98;                    // lots are sized to 98% of the risk budget
const string kS3Symbol        = "XAUUSD";
const int    kTimerSec        = 2;

//+------------------------------------------------------------------+
//| State                                                             |
//+------------------------------------------------------------------+
enum SEND_RESULT { SEND_SENT = 0, SEND_DRYRUN = 1, SEND_RETRY_LATER = 2, SEND_REFUSED = 3 };

struct OrderReq
{
   string   strategy;      // V1_ROC_RESET | S1_S3_SESSION | CFD_TRIPLE_SWAP
   string   leg;           // client-id suffix, "" for the four-field apex.mt5_demo_desk id
   string   tag;           // three-character position tag stored in the comment
   string   sym;
   bool     buy;
   double   lots;
   double   stop;
   datetime decision_day;  // midnight of the decision day (server or New York date, as the strategy defines it)
   double   risk_pct;      // the share of equity this order may lose at its stop
   string   detail;        // extra JSON fields for the journal
};

struct V1Feat { bool ready; double close, roc, peak, ma, atr, k, vol; bool rising; };
struct V1Params { int roc, peak, ma, slope, atr; };

struct V1SymState
{
   datetime bar;            // D1 bar-0 open time the state belongs to
   bool     ready;
   datetime decision_bar;   // open time of the closed bar the decision reads
   int      firing[2];      // cells firing in group 0 (trail) and group 1 (no trail)
   bool     done[2];
   string   exit_why[2];    // a registered exit that is waiting for the market to take the close
   double   close, atr, k;
   datetime next_try;
};

struct SessRow { datetime day; double open, close; };

struct S12Row
{
   string sym;
   bool   eligible;
   double on_comp, id_comp, mean_on_bp, fin_bp, net_bp;
   bool   s1, s2l, s2s;
};

struct TsLeg
{
   string sym;
   bool   is_long;
   int    mult;
   double swap_usd, notional, price_cost, commission, adverse, net, loss_stop;
   double lot_min, lot_max, lot_step, bid, ask, mid;
};

struct TsCand
{
   int    kind;            // 0 single, 1 pair
   int    a, b;            // indexes into g_ts_legs (b = -1 for single)
   double lots_a, lots_b;
   double net_usd;
};

CTrade       g_trade;
string       g_v1_syms[], g_sess_syms[], g_carry_syms[];
double       g_cell_peak[], g_cell_band[], g_cell_trail[];
int          g_ncells = 0;
double       g_trail_mult = 0.0;
V1SymState   g_v1s[];
string       g_once[];
datetime     g_last_run = 0;
bool         g_removed = false;
string       g_block_reason = "";
int          g_day_key = 0;
double       g_day_start_equity = 0.0, g_peak_equity = 0.0;
bool         g_loss_latched = false, g_dd_latched = false;
S12Row       g_s12[];
int          g_s12_asof = 0;
TsLeg        g_ts_legs[];
datetime     g_last_status = 0;
string       g_ts_done = "";

//+------------------------------------------------------------------+
//| Strings, parsing, JSON                                            |
//+------------------------------------------------------------------+
string UpperS(const string s) { string t = s; StringToUpper(t); return t; }
string LowerS(const string s) { string t = s; StringToLower(t); return t; }
string TrimS(const string s) { string t = s; StringTrimLeft(t); StringTrimRight(t); return t; }

int ParseSymbolList(const string csv, string &out[])
{
   ArrayResize(out, 0);
   string parts[];
   int n = StringSplit(csv, ',', parts);
   for(int i = 0; i < n; i++)
   {
      string t = UpperS(TrimS(parts[i]));
      if(t == "") continue;
      int dup = -1;
      for(int j = 0; j < ArraySize(out); j++) if(out[j] == t) dup = j;
      if(dup >= 0) continue;
      int k = ArraySize(out);
      ArrayResize(out, k + 1);
      out[k] = t;
   }
   return ArraySize(out);
}

bool IsNumberToken(const string t)
{
   int n = StringLen(t), digits = 0, dots = 0;
   if(n == 0) return false;
   for(int i = 0; i < n; i++)
   {
      ushort c = StringGetCharacter(t, i);
      if(c >= '0' && c <= '9') digits++;
      else if(c == '.') dots++;
      else return false;
   }
   return digits > 0 && dots <= 1;
}

// "10,20" -> {10,20}; with allow_off, "off" -> 0.0. Returns false on any malformed token.
bool ParseNumberList(const string csv, double &out[], const bool allow_off)
{
   ArrayResize(out, 0);
   string parts[];
   int n = StringSplit(csv, ',', parts);
   for(int i = 0; i < n; i++)
   {
      string t = LowerS(TrimS(parts[i]));
      if(t == "") return false;
      double v = 0.0;
      if(allow_off && t == "off") v = 0.0;
      else if(IsNumberToken(t)) v = StringToDouble(t);
      else return false;
      if(!(allow_off && t == "off") && v <= 0.0) return false;
      int k = ArraySize(out);
      ArrayResize(out, k + 1);
      out[k] = v;
   }
   return ArraySize(out) > 0;
}

string JQ(const string s)
{
   string o = "\"";
   int n = StringLen(s);
   for(int i = 0; i < n; i++)
   {
      ushort c = StringGetCharacter(s, i);
      if(c == 34) o += "\\\"";
      else if(c == 92) o += "\\\\";
      else if(c < 32 || c > 126) o += " ";
      else o += ShortToString(c);
   }
   return o + "\"";
}

string JN(const double v, const int digits = 8)
{
   if(!MathIsValidNumber(v)) return "null";
   return DoubleToString(v, digits);
}

string JB(const bool b) { return b ? "true" : "false"; }

void JAdd(string &d, const string key, const string raw)
{
   if(d != "") d += ",";
   d += "\"" + key + "\":" + raw;
}

string IsoUtc(const datetime utc)
{
   MqlDateTime d;
   TimeToStruct(utc, d);
   return StringFormat("%04d-%02d-%02dT%02d:%02d:%02dZ", d.year, d.mon, d.day, d.hour, d.min, d.sec);
}

string IsoDay(const datetime t)
{
   MqlDateTime d;
   TimeToStruct(t, d);
   return StringFormat("%04d-%02d-%02d", d.year, d.mon, d.day);
}

int DateKey(const datetime t)
{
   MqlDateTime d;
   TimeToStruct(t, d);
   return d.year * 10000 + d.mon * 100 + d.day;
}

bool OnceFirst(const string key)
{
   int n = ArraySize(g_once);
   for(int i = n - 1; i >= 0; i--) if(g_once[i] == key) return false;
   if(n >= 4096) { ArrayRemove(g_once, 0, 2048); n = ArraySize(g_once); }
   ArrayResize(g_once, n + 1);
   g_once[n] = key;
   return true;
}

//+------------------------------------------------------------------+
//| Clock: server = New York + 7 h. NY wall clock is the server time  |
//| minus 7 h, so US daylight time needs no table: 17:00 New York is   |
//| 00:00 server, 21:00 UTC in EDT and 22:00 UTC in EST.               |
//+------------------------------------------------------------------+
datetime SrvToNy(const datetime srv) { return srv - NY_PLUS_SERVER_SEC; }
datetime NyToSrv(const datetime ny)  { return ny + NY_PLUS_SERVER_SEC; }

datetime NthSunday(const int year, const int month, const int nth, const int hour)
{
   MqlDateTime d;
   d.year = year; d.mon = month; d.day = 1; d.hour = hour; d.min = 0; d.sec = 0;
   datetime first = StructToTime(d);
   MqlDateTime f;
   TimeToStruct(first, f);
   int add = (7 - f.day_of_week) % 7;
   return first + (datetime)((add + 7 * (nth - 1)) * SECONDS_PER_DAY);
}

datetime LastSunday(const int year, const int month, const int hour)
{
   MqlDateTime d;
   d.year = (month == 12) ? year + 1 : year;
   d.mon = (month == 12) ? 1 : month + 1;
   d.day = 1; d.hour = 0; d.min = 0; d.sec = 0;
   datetime next_first = StructToTime(d);
   MqlDateTime f;
   TimeToStruct(next_first, f);
   int back = (f.day_of_week == 0) ? 7 : f.day_of_week;
   return next_first - (datetime)(back * SECONDS_PER_DAY) + (datetime)(hour * 3600);
}

// US daylight time on a New York WALL-CLOCK time: second Sunday of March 02:00 to first Sunday of November 02:00.
bool UsDstNyLocal(const datetime ny_local)
{
   MqlDateTime d;
   TimeToStruct(ny_local, d);
   datetime on  = NthSunday(d.year, 3, 2, 2);
   datetime off = NthSunday(d.year, 11, 1, 2);
   return ny_local >= on && ny_local < off;
}

datetime NyToUtc(const datetime ny_local) { return ny_local + (datetime)((UsDstNyLocal(ny_local) ? 4 : 5) * 3600); }
datetime SrvToUtc(const datetime srv)     { return NyToUtc(SrvToNy(srv)); }

bool UsDstUtc(const datetime utc)
{
   MqlDateTime d;
   TimeToStruct(utc, d);
   datetime on  = NthSunday(d.year, 3, 2, 2) + 5 * 3600;     // 02:00 EST
   datetime off = NthSunday(d.year, 11, 1, 2) + 4 * 3600;    // 02:00 EDT
   return utc >= on && utc < off;
}

bool UkDstUtc(const datetime utc)
{
   MqlDateTime d;
   TimeToStruct(utc, d);
   return utc >= LastSunday(d.year, 3, 1) && utc < LastSunday(d.year, 10, 1);   // 01:00 UTC both ends
}

datetime UtcToNy(const datetime utc)     { return utc - (datetime)((UsDstUtc(utc) ? 4 : 5) * 3600); }
datetime UtcToLondon(const datetime utc) { return utc + (datetime)(UkDstUtc(utc) ? 3600 : 0); }
datetime UtcToTokyo(const datetime utc)  { return utc + 9 * 3600; }

// Which window an HOURLY bar belongs to, by the bar midpoint on each venue's own clock. US wins an overlap, then London, then Tokyo
// (apex.mt5_demo_desk.session_label). Returns "US", "LONDON", "TOKYO" or "OFF".
string SessionLabelUtc(const datetime start_utc)
{
   datetime mid = start_utc + 1800;
   MqlDateTime d;
   TimeToStruct(UtcToNy(mid), d);
   int m = d.hour * 60 + d.min;
   if(d.day_of_week >= 1 && d.day_of_week <= 5 && m >= 570 && m < 960) return "US";
   TimeToStruct(UtcToLondon(mid), d);
   m = d.hour * 60 + d.min;
   if(d.day_of_week >= 1 && d.day_of_week <= 5 && m >= 480 && m < 990) return "LONDON";
   TimeToStruct(UtcToTokyo(mid), d);
   m = d.hour * 60 + d.min;
   if(d.day_of_week >= 1 && d.day_of_week <= 5 && m >= 540 && m < 930) return "TOKYO";
   return "OFF";
}

string LabelTag(const string label)
{
   if(label == "US") return "S3U";
   if(label == "LONDON") return "S3L";
   return "S3T";
}

string TagLabel(const string tag)
{
   if(tag == "S3U") return "US";
   if(tag == "S3L") return "LONDON";
   return "TOKYO";
}

//+------------------------------------------------------------------+
//| Journal: one JSON object per line in MQL5\Files (sandboxed)       |
//+------------------------------------------------------------------+
string ModeName() { return DryRunSignalJournalOnly ? "DRY_RUN_SIGNAL_ONLY" : "DEMO_EXECUTE"; }

void Journal(const string strategy, const string sym, const string decision, const string detail)
{
   datetime srv = TimeTradeServer();
   string line = "{\"schema\":" + JQ(JOURNAL_SCHEMA) + ",\"ea\":" + JQ(EA_NAME) + ",\"version\":" + JQ(EA_VERSION);
   line += ",\"mode\":" + JQ(ModeName());
   line += ",\"server_time\":" + JQ(TimeToString(srv, TIME_DATE | TIME_SECONDS));
   line += ",\"utc\":" + JQ(IsoUtc(SrvToUtc(srv)));
   line += ",\"strategy\":" + JQ(strategy) + ",\"symbol\":" + JQ(sym) + ",\"decision\":" + JQ(decision);
   line += ",\"detail\":{" + detail + "}}";
   int h = FileOpen(kJournalFile, FILE_READ | FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_SHARE_READ | FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE)
   {
      Print("APEX-DEMO-EA journal unavailable (", GetLastError(), "): ", line);
      return;
   }
   FileSeek(h, 0, SEEK_END);
   FileWriteString(h, line + "\n");
   FileClose(h);
}

//+------------------------------------------------------------------+
//| The demo-only gate                                                |
//+------------------------------------------------------------------+
bool IsPlainAsciiServer(const string s)
{
   int n = StringLen(s);
   if(n < 1 || n > 64) return false;
   for(int i = 0; i < n; i++)
   {
      ushort c = StringGetCharacter(s, i);
      bool alnum = (c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z');
      bool ok = alnum || c == ' ' || c == '.' || c == '_' || c == '-';
      if(!ok) return false;
      if((i == 0 || i == n - 1) && !alnum) return false;
   }
   return true;
}

// ^IC ?Markets(SC|EU|AU|Global)?[ -]Demo[0-9]*$ , case-insensitive: apex.mt5_demo_desk._IC_DEMO_RE.
bool IsICMarketsDemoServer(const string server)
{
   string s = LowerS(server);
   int n = StringLen(s), p = 0;
   if(StringSubstr(s, p, 2) != "ic") return false;
   p += 2;
   if(p < n && StringSubstr(s, p, 1) == " ") p++;
   if(StringSubstr(s, p, 7) != "markets") return false;
   p += 7;
   string suffix[4] = {"global", "sc", "eu", "au"};
   for(int i = 0; i < 4; i++)
   {
      int len = StringLen(suffix[i]);
      if(StringSubstr(s, p, len) == suffix[i]) { p += len; break; }
   }
   if(p >= n) return false;
   ushort sep = StringGetCharacter(s, p);
   if(sep != ' ' && sep != '-') return false;
   p++;
   if(StringSubstr(s, p, 4) != "demo") return false;
   p += 4;
   for(; p < n; p++)
   {
      ushort c = StringGetCharacter(s, p);
      if(c < '0' || c > '9') return false;
   }
   return true;
}

// The server-name half of the gate, a pure function so the start-up self-test can run it against the Python gate's answers.
// A name must be plain ASCII, contain "demo", carry none of live / real / contest / prod, and (need_ic) be an IC Markets demo server.
bool ServerNameVerdict(const string server, const bool need_ic, string &reason)
{
   reason = "";
   if(!IsPlainAsciiServer(server)) { reason = "SERVER_NAME_INVALID"; return false; }
   string low = LowerS(server);
   if(StringFind(low, "demo") < 0) { reason = "SERVER_NOT_DEMO"; return false; }
   if(StringFind(low, "live") >= 0)    { reason = "SERVER_NAME_HAS_LIVE"; return false; }
   if(StringFind(low, "real") >= 0)    { reason = "SERVER_NAME_HAS_REAL"; return false; }
   if(StringFind(low, "contest") >= 0) { reason = "SERVER_NAME_HAS_CONTEST"; return false; }
   if(StringFind(low, "prod") >= 0)    { reason = "SERVER_NAME_HAS_PROD"; return false; }
   if(need_ic && !IsICMarketsDemoServer(server)) { reason = "SERVER_NOT_IC_MARKETS_DEMO"; return false; }
   return true;
}

// The one gate. order_path = true on OnInit when orders may be sent and immediately before every order send.
bool VerifyDemoOnlyAccount(string &reason, const bool order_path)
{
   reason = "";
   if(DemoOnlyGuard != true) { reason = "DEMO_ONLY_GUARD_FALSE"; return false; }
   if(LiveAccountHardBlock != true) { reason = "LIVE_ACCOUNT_HARD_BLOCK_FALSE"; return false; }
   ENUM_ACCOUNT_TRADE_MODE mode = (ENUM_ACCOUNT_TRADE_MODE)AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(mode != ACCOUNT_TRADE_MODE_DEMO)
   {
      if(mode == ACCOUNT_TRADE_MODE_REAL) reason = "ACCOUNT_TRADE_MODE_REAL";
      else if(mode == ACCOUNT_TRADE_MODE_CONTEST) reason = "ACCOUNT_TRADE_MODE_CONTEST";
      else reason = "ACCOUNT_TRADE_MODE_UNKNOWN";
      return false;
   }
   // Any real order needs an IC Markets demo server (owner approval covers that server family only);
   // RequireICMarketsDemoServer additionally holds the signal-only mode to it.
   bool need_ic = RequireICMarketsDemoServer || (order_path && !DryRunSignalJournalOnly);
   return ServerNameVerdict(AccountInfoString(ACCOUNT_SERVER), need_ic, reason);
}

// Per-event guard: a failure anywhere removes the EA.
bool DemoGateOrRemove(const bool order_path, const string where)
{
   string reason = "";
   if(VerifyDemoOnlyAccount(reason, order_path)) return true;
   Print("APEX-DEMO-EA CRITICAL REFUSAL at ", where, ": ", reason, ". IC Markets demo accounts only; removing the EA.");
   string d = "";
   JAdd(d, "reason", JQ(reason));
   JAdd(d, "where", JQ(where));
   Journal("GATE", "", "REFUSED_NOT_DEMO", d);
   g_removed = true;
   ExpertRemove();
   return false;
}

// Live only: the server clock must be New York + 7 h (UTC+2 winter, UTC+3 summer); a mismatch means every window below is wrong.
bool ServerClockOk()
{
   if(MQLInfoInteger(MQL_TESTER)) return true;
   datetime srv = TimeTradeServer();
   long expect = UsDstNyLocal(SrvToNy(srv)) ? 3 * 3600 : 2 * 3600;
   long actual = (long)srv - (long)TimeGMT();
   return MathAbs(actual - expect) <= 300;
}

//+------------------------------------------------------------------+
//| Risk gate: daily loss, drawdown, HALT. New entries only.          |
//+------------------------------------------------------------------+
void GvStore(const string name, const double v) { GlobalVariableSet(kGvPrefix + name, v); }
double GvLoad(const string name, const double fallback)
{
   if(GlobalVariableCheck(kGvPrefix + name)) return GlobalVariableGet(kGvPrefix + name);
   return fallback;
}

void RiskStateInit()
{
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   if(MQLInfoInteger(MQL_TESTER)) GlobalVariablesDeleteAll(kGvPrefix);
   int today = DateKey(TimeTradeServer());
   g_peak_equity = MathMax(GvLoad("PEAK", eq), eq);
   g_dd_latched = GvLoad("DD_LATCH", 0.0) > 0.5;
   if((int)GvLoad("DAYKEY", 0.0) == today)
   {
      g_day_key = today;
      g_day_start_equity = GvLoad("DAYSTART", eq);
      g_loss_latched = GvLoad("LOSS_LATCH", 0.0) > 0.5;
   }
   else
   {
      g_day_key = today;
      g_day_start_equity = eq;
      g_loss_latched = false;
   }
   GvStore("DAYKEY", g_day_key); GvStore("DAYSTART", g_day_start_equity); GvStore("PEAK", g_peak_equity);
   GvStore("LOSS_LATCH", g_loss_latched ? 1.0 : 0.0); GvStore("DD_LATCH", g_dd_latched ? 1.0 : 0.0);
}

void RiskStateUpdate(const datetime now)
{
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   if(!MathIsValidNumber(eq) || eq <= 0.0) return;
   int key = DateKey(now);
   if(key != g_day_key)
   {
      g_day_key = key;
      g_day_start_equity = eq;
      g_loss_latched = false;
      GvStore("DAYKEY", g_day_key); GvStore("DAYSTART", g_day_start_equity); GvStore("LOSS_LATCH", 0.0);
   }
   if(eq > g_peak_equity) { g_peak_equity = eq; GvStore("PEAK", g_peak_equity); }
}

// Blocks NEW entries at the daily-loss or drawdown cap or on HALT. Closing a position is never routed through here.
bool RiskGateOpen(string &why)
{
   why = "";
   if(FileIsExist(kHaltFile)) { why = "HALT"; return false; }
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   if(!MathIsValidNumber(eq) || eq <= 0.0 || g_day_start_equity <= 0.0 || g_peak_equity <= 0.0) { why = "EQUITY_UNREADABLE"; return false; }
   double loss_pct = MathMax(0.0, (g_day_start_equity - eq) / g_day_start_equity * 100.0);
   double dd_pct   = MathMax(0.0, (g_peak_equity - eq) / g_peak_equity * 100.0);
   if(loss_pct >= MaxDailyLossPct && !g_loss_latched) { g_loss_latched = true; GvStore("LOSS_LATCH", 1.0); }
   if(dd_pct >= MaxDrawdownPct && !g_dd_latched) { g_dd_latched = true; GvStore("DD_LATCH", 1.0); }
   if(g_loss_latched) { why = "DAILY_LOSS_CAP"; return false; }
   if(g_dd_latched)   { why = "DRAWDOWN_CAP"; return false; }
   return true;
}

//+------------------------------------------------------------------+
//| Price, lot and symbol helpers (never round risk up)               |
//+------------------------------------------------------------------+
double TickSize(const string sym)
{
   double t = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE);
   if(t <= 0.0) t = SymbolInfoDouble(sym, SYMBOL_POINT);
   return t;
}

double FloorTickV(const double price, const double tick, const int digits)
{
   if(tick <= 0.0) return 0.0;
   return NormalizeDouble(MathFloor(price / tick + 1e-9) * tick, digits);
}

double CeilTickV(const double price, const double tick, const int digits)
{
   if(tick <= 0.0) return 0.0;
   return NormalizeDouble(MathCeil(price / tick - 1e-9) * tick, digits);
}

double FloorToTick(const string sym, const double price) { return FloorTickV(price, TickSize(sym), (int)SymbolInfoInteger(sym, SYMBOL_DIGITS)); }
double CeilToTick(const string sym, const double price)  { return CeilTickV(price, TickSize(sym), (int)SymbolInfoInteger(sym, SYMBOL_DIGITS)); }

double FloorToStep(const double v, const double step)
{
   if(step <= 0.0 || v <= 0.0) return 0.0;
   return NormalizeDouble(MathFloor(v / step + 1e-9) * step, 8);
}

// The effective lot step: the broker's SYMBOL_VOLUME_STEP, or the preset LotStep when that is coarser.
double LotStepFor(const string sym)
{
   double s = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   if(s <= 0.0) s = LotStep;
   if(LotStep > s) s = LotStep;
   return s;
}

double LotMaxFor(const string sym)
{
   double m = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   return FloorToStep(m, LotStepFor(sym));
}

// USD (account currency) per 1.0 of price per lot, and the loss in USD per lot for a price distance plus the round-trip commission.
double UsdPerPrice(const string sym)
{
   double tv = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tv <= 0.0) tv = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE);
   double t = TickSize(sym);
   if(tv <= 0.0 || t <= 0.0) return 0.0;
   return tv / t;
}

double LossPerLotUsd(const string sym, const double distance)
{
   return distance * UsdPerPrice(sym) + 2.0 * CommissionUsdPerLotPerSide;
}

// Lots so that the loss at the stop stays within risk_pct of equity (apex.mt5_demo_desk.size_mt5_lots): per-lot loss = distance x USD per
// price + the round-trip commission; floored to the lot step, never rounded up; 0 below the minimum lot.
double LotsMath(const double equity, const double risk_pct, const double headroom, const double distance, const double usd_per_price,
                const double commission_side, const double step, const double vmin, const double vmax)
{
   if(equity <= 0.0 || distance <= 0.0 || usd_per_price <= 0.0) return 0.0;
   double per_lot = distance * usd_per_price + 2.0 * commission_side;
   double lots = MathMin(FloorToStep(equity * risk_pct / 100.0 * headroom / per_lot, step), vmax);
   return (lots >= vmin && lots > 0.0) ? lots : 0.0;
}

// kRiskHeadroom: 98% of the budget absorbs a quote that moves between sizing and the send, so the per-trade cap check there never trips on drift.
double PlanLots(const string sym, const double risk_pct, const double entry, const double stop)
{
   return LotsMath(AccountInfoDouble(ACCOUNT_EQUITY), risk_pct, kRiskHeadroom, MathAbs(entry - stop), UsdPerPrice(sym),
                   CommissionUsdPerLotPerSide, LotStepFor(sym), SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN), LotMaxFor(sym));
}

// Mean true range over the last `period` closed D1 bars.
bool DailyAtr(const string sym, const int period, double &atr)
{
   MqlRates r[];
   ArraySetAsSeries(r, false);
   int n = CopyRates(sym, PERIOD_D1, 1, period + 1, r);
   if(n < period + 1) return false;
   double s = 0.0;
   for(int i = 1; i <= period; i++)
      s += MathMax(r[i].high - r[i].low, MathMax(MathAbs(r[i].high - r[i - 1].close), MathAbs(r[i].low - r[i - 1].close)));
   atr = s / period;
   return atr > 0.0;
}

// A catastrophe stop for the session desk: V1AtrStopMult x ATR(D1), rounded away from price so the risk is never understated.
bool CatastropheStop(const string sym, const bool buy, const MqlTick &tk, double &stop)
{
   double atr = 0.0;
   if(!DailyAtr(sym, V1AtrPeriod, atr)) return false;
   stop = buy ? FloorToTick(sym, tk.bid - V1AtrStopMult * atr) : CeilToTick(sym, tk.ask + V1AtrStopMult * atr);
   return stop > 0.0;
}

//+------------------------------------------------------------------+
//| Positions, closes, idempotent client ids                          |
//+------------------------------------------------------------------+
string PositionTag()
{
   string c = PositionGetString(POSITION_COMMENT);
   if(StringFind(c, kClientPrefix) != 0 || StringLen(c) < 22) return "";
   return StringSubstr(c, 19, 3);
}

bool IsOurSelectedPosition()
{
   return PositionGetInteger(POSITION_MAGIC) == MagicNumber && StringFind(PositionGetString(POSITION_COMMENT), kClientPrefix) == 0;
}

ulong FindOurPosition(const string sym, const string tag)
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong t = PositionGetTicket(i);
      if(t == 0 || !IsOurSelectedPosition()) continue;
      if(PositionGetString(POSITION_SYMBOL) != sym) continue;
      if(PositionTag() == tag) return t;
   }
   return 0;
}

// Inside one of the symbol's trade sessions on the server clock (quotes outside them are indicative: the server fills nothing).
bool MarketOpenNow(const string sym, const datetime srv)
{
   MqlDateTime d;
   TimeToStruct(srv, d);
   uint secs = (uint)((long)srv % SECONDS_PER_DAY);
   datetime from, to;
   for(uint i = 0; SymbolInfoSessionTrade(sym, (ENUM_DAY_OF_WEEK)d.day_of_week, i, from, to); i++)
      if(secs >= (uint)from && secs < (uint)to) return true;
   return false;
}

// Per-ticket close back-off, so a market that is shut at the moment of an exit is retried calmly instead of every timer tick.
ulong    g_cl_ticket[];
datetime g_cl_next[];
int      g_cl_fails[];

int CloseSlot(const ulong ticket)
{
   for(int i = 0; i < ArraySize(g_cl_ticket); i++) if(g_cl_ticket[i] == ticket) return i;
   return -1;
}

bool CloseDue(const ulong ticket, const datetime now)
{
   int i = CloseSlot(ticket);
   return i < 0 || now >= g_cl_next[i];
}

int CloseFailed(const ulong ticket, const datetime now)
{
   int i = CloseSlot(ticket);
   if(i < 0)
   {
      i = ArraySize(g_cl_ticket);
      ArrayResize(g_cl_ticket, i + 1); ArrayResize(g_cl_next, i + 1); ArrayResize(g_cl_fails, i + 1);
      g_cl_ticket[i] = ticket; g_cl_fails[i] = 0;
   }
   g_cl_fails[i]++;
   g_cl_next[i] = now + MathMin(300, 10 * (1 << MathMin(g_cl_fails[i], 5)));
   return g_cl_fails[i];
}

void CloseSucceeded(const ulong ticket)
{
   int i = CloseSlot(ticket);
   if(i < 0) return;
   int last = ArraySize(g_cl_ticket) - 1;
   g_cl_ticket[i] = g_cl_ticket[last]; g_cl_next[i] = g_cl_next[last]; g_cl_fails[i] = g_cl_fails[last];
   ArrayResize(g_cl_ticket, last); ArrayResize(g_cl_next, last); ArrayResize(g_cl_fails, last);
}

// Risk reduction: never blocked by the risk gate, the dry-run flag or HALT. A shut market or a back-off only delays the attempt.
bool CloseOurPosition(const ulong ticket, const string strategy, const string reason)
{
   if(!PositionSelectByTicket(ticket)) return false;
   datetime now = TimeTradeServer();
   if(!CloseDue(ticket, now)) return false;
   string sym = PositionGetString(POSITION_SYMBOL);
   string tag = PositionTag();
   if(!MarketOpenNow(sym, now))
   {
      if(OnceFirst("CLOSEWAIT|" + IntegerToString((long)ticket) + "|" + reason))
      {
         string dw = "";
         JAdd(dw, "reason", JQ(reason));
         JAdd(dw, "tag", JQ(tag));
         JAdd(dw, "ticket", IntegerToString((long)ticket));
         Journal(strategy, sym, "CLOSE_WAITING_MARKET_CLOSED", dw);
      }
      return false;
   }
   double vol = PositionGetDouble(POSITION_VOLUME), swap = PositionGetDouble(POSITION_SWAP), prof = PositionGetDouble(POSITION_PROFIT);
   long ptype = PositionGetInteger(POSITION_TYPE);
   g_trade.SetExpertMagicNumber((ulong)MagicNumber);
   g_trade.SetDeviationInPoints(50);
   bool ok = g_trade.PositionClose(ticket);
   string d = "";
   JAdd(d, "reason", JQ(reason));
   JAdd(d, "tag", JQ(tag));
   JAdd(d, "ticket", IntegerToString((long)ticket));
   JAdd(d, "side", JQ(ptype == POSITION_TYPE_BUY ? "BUY" : "SELL"));
   JAdd(d, "lots", JN(vol, 2));
   JAdd(d, "swap_usd_accrued", JN(swap, 2));
   JAdd(d, "profit_usd_open", JN(prof, 2));
   JAdd(d, "ok", JB(ok));
   JAdd(d, "retcode", IntegerToString((long)g_trade.ResultRetcode()));
   if(ok) { CloseSucceeded(ticket); Journal(strategy, sym, "CLOSE_POSITION", d); }
   else
   {
      int fails = CloseFailed(ticket, now);
      if(fails <= 3 || fails % 10 == 0) Journal(strategy, sym, "CLOSE_FAILED", d);
   }
   return ok;
}

// First 24 lower-case hex characters of sha256(text) (apex.mt5_demo_desk uses the same cut for its client id).
string Sha24(const string text)
{
   uchar src[], key[], dst[];
   int n = StringToCharArray(text, src, 0, StringLen(text), CP_ACP);
   ArrayResize(src, n);
   if(CryptEncode(CRYPT_HASH_SHA256, src, key, dst) <= 0) return "";
   string hex = "";
   for(int i = 0; i < ArraySize(dst); i++) hex += StringFormat("%02x", dst[i]);
   return StringSubstr(hex, 0, 24);
}

// sha256(strategy|day|symbol|side[|leg]): the four-field text is apex.mt5_demo_desk.build_demo_order_instruction's client id.
string ClientId(const OrderReq &q)
{
   string text = q.strategy + "|" + IsoDay(q.decision_day) + "|" + q.sym + "|" + (q.buy ? "BUY" : "SELL");
   if(q.leg != "") text += "|" + q.leg;
   return Sha24(text);
}

// "Look up first, never blindly resend": an open position or a recent entry deal that carries the id means the decision was already sent.
bool ClientIdSeen(const string hex12)
{
   string needle = kClientPrefix + hex12;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != MagicNumber) continue;
      if(StringFind(PositionGetString(POSITION_COMMENT), needle) >= 0) return true;
   }
   datetime now = TimeTradeServer();
   if(HistorySelect(now - 3 * SECONDS_PER_DAY, now + SECONDS_PER_DAY))
   {
      for(int j = HistoryDealsTotal() - 1; j >= 0; j--)
      {
         ulong d = HistoryDealGetTicket(j);
         if(d == 0 || HistoryDealGetInteger(d, DEAL_MAGIC) != MagicNumber) continue;
         if(StringFind(HistoryDealGetString(d, DEAL_COMMENT), needle) >= 0) return true;
      }
   }
   return false;
}

//+------------------------------------------------------------------+
//| THE ONLY ORDER SEND. Every entry in this file goes through here.  |
//+------------------------------------------------------------------+
SEND_RESULT RefuseOrder(const OrderReq &q, const string code, const bool transient)
{
   if(transient)
   {
      if(OnceFirst("RETRY|" + q.tag + "|" + q.sym + "|" + IsoDay(q.decision_day) + "|" + code))
      {
         string dr = "";
         JAdd(dr, "reason", JQ(code));
         JAdd(dr, "tag", JQ(q.tag));
         Journal(q.strategy, q.sym, "ENTRY_WAITING", dr);
      }
      return SEND_RETRY_LATER;
   }
   string d = "";
   JAdd(d, "reason", JQ(code));
   JAdd(d, "tag", JQ(q.tag));
   JAdd(d, "side", JQ(q.buy ? "BUY" : "SELL"));
   JAdd(d, "lots", JN(q.lots, 2));
   JAdd(d, "protective_stop", JN(q.stop, 6));
   if(q.detail != "") d += "," + q.detail;
   Journal(q.strategy, q.sym, "ENTRY_REFUSED", d);
   return SEND_REFUSED;
}

SEND_RESULT SendDemoOrder(const OrderReq &q)
{
   // 1. The hard demo gate, first: a failure removes the EA.
   string reason = "";
   if(!VerifyDemoOnlyAccount(reason, true))
   {
      Print("APEX-DEMO-EA CRITICAL REFUSAL before order send: ", reason);
      string dg = "";
      JAdd(dg, "reason", JQ(reason));
      Journal(q.strategy, q.sym, "REFUSED_NOT_DEMO", dg);
      g_removed = true;
      ExpertRemove();
      return SEND_REFUSED;
   }
   if(g_block_reason != "") return RefuseOrder(q, g_block_reason, false);
   if(!ServerClockOk()) return RefuseOrder(q, "SERVER_CLOCK_MISMATCH", false);

   // 2. Mandatory protective stop on the correct side of the market and on the tick.
   MqlTick tk;
   if(!SymbolInfoTick(q.sym, tk) || tk.bid <= 0.0 || tk.ask < tk.bid) return RefuseOrder(q, "NO_QUOTE", true);
   if((ENUM_SYMBOL_TRADE_MODE)SymbolInfoInteger(q.sym, SYMBOL_TRADE_MODE) != SYMBOL_TRADE_MODE_FULL) return RefuseOrder(q, "SYMBOL_NOT_TRADABLE", true);
   if(!MarketOpenNow(q.sym, TimeTradeServer())) return RefuseOrder(q, "MARKET_CLOSED", true);
   if(ProtectiveStopRequired != true || q.stop <= 0.0 || !MathIsValidNumber(q.stop)) return RefuseOrder(q, "NO_PROTECTIVE_STOP", false);
   if(q.buy && q.stop >= tk.bid) return RefuseOrder(q, "STOP_NOT_BELOW_BID", false);
   if(!q.buy && q.stop <= tk.ask) return RefuseOrder(q, "STOP_NOT_ABOVE_ASK", false);
   double tick = TickSize(q.sym);
   if(tick <= 0.0 || MathAbs(q.stop / tick - MathRound(q.stop / tick)) > 1e-6) return RefuseOrder(q, "STOP_OFF_TICK", false);
   double stops_level = (double)SymbolInfoInteger(q.sym, SYMBOL_TRADE_STOPS_LEVEL) * SymbolInfoDouble(q.sym, SYMBOL_POINT);
   double stop_gap = q.buy ? tk.bid - q.stop : q.stop - tk.ask;
   if(stop_gap < stops_level) return RefuseOrder(q, "STOP_INSIDE_STOPS_LEVEL", false);

   // 3. Lots on the step, inside the contract bounds, and the loss at the stop inside the per-trade cap.
   double step = LotStepFor(q.sym), vmin = SymbolInfoDouble(q.sym, SYMBOL_VOLUME_MIN), vmax = LotMaxFor(q.sym);
   if(q.lots <= 0.0 || q.lots < vmin || q.lots > vmax) return RefuseOrder(q, "LOTS_OUT_OF_BOUNDS", false);
   if(MathAbs(q.lots / step - MathRound(q.lots / step)) > 1e-6) return RefuseOrder(q, "LOTS_OFF_STEP", false);
   double entry = q.buy ? tk.ask : tk.bid;
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   double loss_usd = q.lots * LossPerLotUsd(q.sym, MathAbs(entry - q.stop));
   if(eq <= 0.0 || loss_usd > eq * MathMin(MaxRiskPerTradePct, CAP_RISK_PCT) / 100.0 * (1.0 + 1e-9)) return RefuseOrder(q, "RISK_ABOVE_PER_TRADE_CAP", false);

   // 4. Risk gate (new entries only) and margin.
   string why = "";
   if(!RiskGateOpen(why)) return RefuseOrder(q, why, false);
   double margin = 0.0;
   if(!OrderCalcMargin(q.buy ? ORDER_TYPE_BUY : ORDER_TYPE_SELL, q.sym, q.lots, entry, margin)) return RefuseOrder(q, "MARGIN_NOT_COMPUTABLE", false);
   if(AccountInfoDouble(ACCOUNT_MARGIN) + margin > eq * kMaxMarginUsePct / 100.0) return RefuseOrder(q, "MARGIN_ABOVE_20_PCT_OF_EQUITY", false);

   // 5. Idempotent client id, looked up before anything is sent.
   string cid = ClientId(q);
   if(cid == "") return RefuseOrder(q, "CLIENT_ID_FAILED", false);
   string comment = kClientPrefix + StringSubstr(cid, 0, 12) + "-" + q.tag;
   if(ClientIdSeen(StringSubstr(cid, 0, 12))) return RefuseOrder(q, "DUPLICATE_CLIENT_ID", false);

   string d = "";
   JAdd(d, "tag", JQ(q.tag));
   JAdd(d, "side", JQ(q.buy ? "BUY" : "SELL"));
   JAdd(d, "lots", JN(q.lots, 2));
   JAdd(d, "entry_reference", JN(entry, 6));
   JAdd(d, "protective_stop", JN(q.stop, 6));
   JAdd(d, "magic", IntegerToString((long)MagicNumber));
   JAdd(d, "client_id", JQ(cid));
   JAdd(d, "comment", JQ(comment));
   JAdd(d, "risk_pct", JN(q.risk_pct, 4));
   JAdd(d, "risk_usd_at_stop", JN(loss_usd, 2));
   JAdd(d, "margin_usd", JN(margin, 2));
   JAdd(d, "demo_account_verified", "true");
   if(q.detail != "") d += "," + q.detail;

   // 6. Signal-only mode stops here: every gate above ran, nothing is sent.
   if(DryRunSignalJournalOnly)
   {
      JAdd(d, "transport", JQ("NONE"));
      Journal(q.strategy, q.sym, "WOULD_ENTER", d);
      return SEND_DRYRUN;
   }
   if(!TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) || !MQLInfoInteger(MQL_TRADE_ALLOWED) || !AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) || !AccountInfoInteger(ACCOUNT_TRADE_EXPERT))
      return RefuseOrder(q, "TRADING_DISABLED_IN_TERMINAL", true);

   // 7. The demo gate again, immediately before the send.
   if(!VerifyDemoOnlyAccount(reason, true))
   {
      Print("APEX-DEMO-EA CRITICAL REFUSAL at the send: ", reason);
      g_removed = true;
      ExpertRemove();
      return SEND_REFUSED;
   }
   g_trade.SetExpertMagicNumber((ulong)MagicNumber);
   g_trade.SetTypeFillingBySymbol(q.sym);
   g_trade.SetDeviationInPoints((ulong)MathMax(10.0, 2.0 * (tk.ask - tk.bid) / SymbolInfoDouble(q.sym, SYMBOL_POINT)));
   bool ok = q.buy ? g_trade.Buy(q.lots, q.sym, 0.0, q.stop, 0.0, comment) : g_trade.Sell(q.lots, q.sym, 0.0, q.stop, 0.0, comment);
   JAdd(d, "transport", JQ("MT5_DEMO_MARKET"));
   JAdd(d, "ok", JB(ok));
   JAdd(d, "retcode", IntegerToString((long)g_trade.ResultRetcode()));
   JAdd(d, "fill_price", JN(g_trade.ResultPrice(), 6));
   Journal(q.strategy, q.sym, ok ? "ENTERED" : "ENTRY_FAILED", d);
   return ok ? SEND_SENT : SEND_REFUSED;
}

OrderReq MakeReq(const string strategy, const string leg, const string tag, const string sym, const bool buy,
                 const double lots, const double stop, const datetime day, const double risk_pct, const string detail)
{
   OrderReq q;
   q.strategy = strategy; q.leg = leg; q.tag = tag; q.sym = sym; q.buy = buy;
   q.lots = lots; q.stop = stop; q.decision_day = day; q.risk_pct = risk_pct; q.detail = detail;
   return q;
}

//+------------------------------------------------------------------+
//| V1 ROC-reset: long only, daily bars, eight cells in two groups    |
//| (a 3-ATR trail group and a no-trail group), one position each.    |
//+------------------------------------------------------------------+
bool V1Compute(const MqlRates &r[], const int n, const V1Params &p, V1Feat &f[])
{
   ArrayResize(f, n);
   int ready_bar = MathMax(MathMax(p.ma + p.slope - 1, p.roc + p.peak - 1), MathMax(p.roc + SIGMA_MIN - 1, VOL_N));
   for(int z = 0; z < n; z++)
   {
      f[z].ready = false; f[z].close = r[z].close; f[z].roc = 0; f[z].peak = 0; f[z].ma = 0; f[z].atr = 0; f[z].k = 0; f[z].vol = 0; f[z].rising = false;
   }
   if(n <= ready_bar) return false;
   double ref = 0.16 * MathSqrt((double)p.roc / 252.0);       // 0.16 * sqrt(50/252): an equity index's 50-session return sd at 16% annual volatility
   double roc[], tr[], ret[];
   ArrayResize(roc, n); ArrayResize(tr, n); ArrayResize(ret, n);
   ArrayInitialize(roc, 0.0); ArrayInitialize(tr, 0.0); ArrayInitialize(ret, 0.0);
   for(int i = 1; i < n; i++)
   {
      tr[i] = MathMax(r[i].high - r[i].low, MathMax(MathAbs(r[i].high - r[i - 1].close), MathAbs(r[i].low - r[i - 1].close)));
      ret[i] = r[i].close / r[i - 1].close - 1.0;
   }
   for(int i = p.roc; i < n; i++) roc[i] = r[i].close / r[i - p.roc].close - 1.0;
   for(int i = ready_bar; i < n; i++)
   {
      int lo = MathMax(p.roc, i - SIGMA_YEAR + 1);
      int m = i - lo + 1;
      double s1 = 0.0, s2 = 0.0;
      for(int j = lo; j <= i; j++) { s1 += roc[j]; s2 += roc[j] * roc[j]; }
      double var = (s2 - s1 * s1 / m) / (m - 1);
      double sigma = MathSqrt(MathMax(var, 0.0));
      double pk = -DBL_MAX;
      for(int j = i - p.peak + 1; j <= i; j++) pk = MathMax(pk, roc[j]);
      double sa = 0.0, sb = 0.0;
      for(int j = i - p.ma + 1; j <= i; j++) sa += r[j].close;
      for(int j = i - p.slope - p.ma + 1; j <= i - p.slope; j++) sb += r[j].close;
      double st = 0.0;
      for(int j = i - p.atr + 1; j <= i; j++) st += tr[j];
      double q1 = 0.0, q2 = 0.0;
      for(int j = i - VOL_N + 1; j <= i; j++) { q1 += ret[j]; q2 += ret[j] * ret[j]; }
      double vv = (q2 - q1 * q1 / VOL_N) / (VOL_N - 1);
      f[i].ready = true;
      f[i].close = r[i].close;
      f[i].roc = roc[i];
      f[i].peak = pk;
      f[i].ma = sa / p.ma;
      f[i].rising = f[i].ma > sb / p.ma;
      f[i].atr = st / p.atr;
      f[i].k = sigma / ref;
      f[i].vol = MathSqrt(MathMax(vv, 0.0)) * MathSqrt(252.0);
   }
   return true;
}

// Cells of one group (trail: trail > 0; no trail: off) that fire on this bar.
int CellsFiringOn(const V1Feat &f, const bool trail_group, const double &pk[], const double &bd[], const double &tr[], const int ncells)
{
   if(!f.ready) return 0;
   int c = 0;
   for(int q = 0; q < ncells; q++)
   {
      if((tr[q] > 0.0) != trail_group) continue;
      if(f.k > 0.0 && f.vol > 0.0 && f.rising && f.close > f.ma && f.peak >= pk[q] * f.k && MathAbs(f.roc) <= bd[q] * f.k) c++;
   }
   return c;
}

int V1CellsFiring(const V1Feat &f, const bool trail_group)
{
   return CellsFiringOn(f, trail_group, g_cell_peak, g_cell_band, g_cell_trail, g_ncells);
}

// First matching exit in the registered order: below the MA200, ROC stop scaled at entry, max hold, then the ATR trail (trail group only).
string V1ExitReason(const MqlRates &r[], const V1Feat &f[], const int n, const datetime open_time, const datetime bar0, const bool trail_group)
{
   int i = n - 1;
   int e = -1;
   for(int j = n - 1; j >= 0; j--) if(r[j].time <= open_time) { e = j; break; }
   int t = (open_time >= bar0) ? n - 1 : e - 1;      // the decision bar: the closed bar before the one the position opened in
   double k_entry = f[i].k;
   if(t >= 0 && f[t].ready) k_entry = f[t].k;
   if(f[i].close < f[i].ma) return "below_ma200";
   if(f[i].roc <= -(V1RocStopPct / 100.0) * k_entry) return "roc_stop";
   bool held_long_enough = (t >= 0) ? ((i - t) >= V1MaxHoldSessions)
                                    : ((double)(TimeTradeServer() - open_time) / SECONDS_PER_DAY >= V1MaxHoldSessions * 7.0 / 5.0);
   if(held_long_enough) return "max_hold";
   if(trail_group && g_trail_mult > 0.0)
   {
      double peak_close = 0.0;
      for(int j = MathMax(t + 1, 0); j <= i; j++) peak_close = MathMax(peak_close, r[j].close);
      if(f[i].close < peak_close - g_trail_mult * f[i].atr) return "trail_atr";
   }
   return "";
}

V1Params V1ParamsFromInputs()
{
   V1Params p;
   p.roc = V1RocPeriod; p.peak = V1PeakWindow; p.ma = V1MaPeriod; p.slope = V1MaSlopeBars; p.atr = V1AtrPeriod;
   return p;
}

string V1Tag(const int group) { return group == 0 ? "V1T" : "V1N"; }

void V1Analyse(const int si)
{
   string sym = g_v1_syms[si];
   datetime bar0 = iTime(sym, PERIOD_D1, 0);
   MqlRates r[];
   ArraySetAsSeries(r, false);
   int n = CopyRates(sym, PERIOD_D1, 1, kV1History, r);
   if(bar0 == 0 || n <= 0) return;                                  // history not loaded yet: retry on the next second
   V1Feat f[];
   bool ready = V1Compute(r, n, V1ParamsFromInputs(), f);
   g_v1s[si].bar = bar0;
   g_v1s[si].ready = false;
   g_v1s[si].done[0] = false; g_v1s[si].done[1] = false;
   g_v1s[si].exit_why[0] = ""; g_v1s[si].exit_why[1] = "";
   g_v1s[si].next_try = 0;
   int i = n - 1;
   string d = "";
   JAdd(d, "bars", IntegerToString(n));
   JAdd(d, "decision_bar", JQ(IsoDay(r[i].time)));
   if(!ready || !f[i].ready)
   {
      JAdd(d, "ready", "false");
      Journal("V1_ROC_RESET", sym, "WARMUP", d);
      return;
   }
   // Exits first: a risk reduction, evaluated on the first look at each new D1 bar.
   for(int g = 0; g < 2; g++)
   {
      ulong ticket = FindOurPosition(sym, V1Tag(g));
      if(ticket == 0 || !PositionSelectByTicket(ticket)) continue;
      g_v1s[si].exit_why[g] = V1ExitReason(r, f, n, (datetime)PositionGetInteger(POSITION_TIME), bar0, g == 0);
   }
   g_v1s[si].ready = true;
   g_v1s[si].decision_bar = r[i].time;
   g_v1s[si].firing[0] = V1CellsFiring(f[i], true);
   g_v1s[si].firing[1] = V1CellsFiring(f[i], false);
   g_v1s[si].close = f[i].close;
   g_v1s[si].atr = f[i].atr;
   g_v1s[si].k = f[i].k;
   int total = g_v1s[si].firing[0] + g_v1s[si].firing[1];
   JAdd(d, "ready", "true");
   JAdd(d, "close", JN(f[i].close, 6));
   JAdd(d, "roc", JN(f[i].roc, 8));
   JAdd(d, "peak", JN(f[i].peak, 8));
   JAdd(d, "ma", JN(f[i].ma, 6));
   JAdd(d, "rising", JB(f[i].rising));
   JAdd(d, "atr", JN(f[i].atr, 6));
   JAdd(d, "k", JN(f[i].k, 8));
   JAdd(d, "annual_vol", JN(f[i].vol, 8));
   JAdd(d, "cells_total", IntegerToString(g_ncells));
   JAdd(d, "cells_firing_trail", IntegerToString(g_v1s[si].firing[0]));
   JAdd(d, "cells_firing_no_trail", IntegerToString(g_v1s[si].firing[1]));
   Journal("V1_ROC_RESET", sym, total > 0 ? "ENTER_LONG" : "NO_ENTRY", d);
}

// Registered V1 exits found at the last D1 bar are retried until the close goes through (a shut market only delays them).
void V1ServiceExits(const int si)
{
   for(int g = 0; g < 2; g++)
   {
      if(g_v1s[si].exit_why[g] == "") continue;
      ulong ticket = FindOurPosition(g_v1_syms[si], V1Tag(g));
      if(ticket == 0 || CloseOurPosition(ticket, "V1_ROC_RESET", g_v1s[si].exit_why[g])) g_v1s[si].exit_why[g] = "";
   }
}

void V1TryEntries(const int si, const datetime now)
{
   if(!g_v1s[si].ready || now - g_v1s[si].bar > kV1EntryWindowSec || now < g_v1s[si].next_try) return;
   string sym = g_v1_syms[si];
   for(int g = 0; g < 2; g++)
   {
      if(g_v1s[si].done[g]) continue;
      if(g_v1s[si].firing[g] <= 0 || FindOurPosition(sym, V1Tag(g)) != 0) { g_v1s[si].done[g] = true; continue; }
      MqlTick tk;
      if(!SymbolInfoTick(sym, tk) || tk.bid <= 0.0) { g_v1s[si].next_try = now + 30; continue; }
      double stop = FloorToTick(sym, g_v1s[si].close - V1AtrStopMult * g_v1s[si].atr);   // entry reference - 3 ATR20, rounded DOWN to the tick
      double weight = (double)g_v1s[si].firing[g] / (double)g_ncells;
      double risk = MaxRiskPerTradePct * weight;
      string d = "";
      JAdd(d, "group", JQ(g == 0 ? "ATR_TRAIL" : "NO_TRAIL"));
      JAdd(d, "cells_firing", IntegerToString(g_v1s[si].firing[g]));
      JAdd(d, "weight", JN(weight, 6));
      double lots = (stop > 0.0 && tk.ask > stop) ? PlanLots(sym, risk, tk.ask, stop) : 0.0;
      OrderReq q = MakeReq("V1_ROC_RESET", g == 0 ? "T" : "N", V1Tag(g), sym, true, lots, stop, g_v1s[si].decision_bar, risk, d);
      if(stop <= 0.0 || tk.ask <= stop) { RefuseOrder(q, "STOP_NOT_BELOW_MARKET", false); g_v1s[si].done[g] = true; continue; }
      if(lots <= 0.0) { RefuseOrder(q, "BELOW_MIN_LOT", false); g_v1s[si].done[g] = true; continue; }
      SEND_RESULT res = SendDemoOrder(q);
      if(res == SEND_RETRY_LATER) g_v1s[si].next_try = now + 30;
      else g_v1s[si].done[g] = true;
      if(g_removed) return;
   }
}

void RunV1(const datetime now)
{
   for(int si = 0; si < ArraySize(g_v1_syms); si++)
   {
      string sym = g_v1_syms[si];
      datetime bar0 = iTime(sym, PERIOD_D1, 0);
      if(bar0 == 0) continue;
      if(g_v1s[si].bar != bar0) V1Analyse(si);
      V1ServiceExits(si);
      V1TryEntries(si, now);
      if(g_removed) return;
   }
}

//+------------------------------------------------------------------+
//| S1 / S2: overnight edge and the tug of war on the cash sessions   |
//+------------------------------------------------------------------+
// One row per New York cash day: the open of the 09:30 bar and the close of the 15:30-16:00 bar (server = NY + 7 h).
int BuildSessionRows(const string sym, SessRow &rows[])
{
   ArrayResize(rows, 0);
   MqlRates m[];
   ArraySetAsSeries(m, false);
   int n = CopyRates(sym, PERIOD_M30, 1, kM30History, m);
   if(n <= 0) return 0;
   datetime pend = 0;
   double po = 0.0;
   for(int i = 0; i < n; i++)
   {
      datetime ny = SrvToNy(m[i].time);
      MqlDateTime d;
      TimeToStruct(ny, d);
      if(d.day_of_week < 1 || d.day_of_week > 5) continue;
      int mod = d.hour * 60 + d.min;
      datetime day = ny - (datetime)((long)ny % SECONDS_PER_DAY);
      if(mod == 570) { pend = day; po = m[i].open; }
      else if(mod == 930 && pend == day && po > 0.0)
      {
         int k = ArraySize(rows);
         ArrayResize(rows, k + 1);
         rows[k].day = day; rows[k].open = po; rows[k].close = m[i].close;
         pend = 0;
      }
   }
   return ArraySize(rows);
}

// The S1/S2 decision for cash day asof_day, from paired returns that END on the prior session (apex.mt5_demo_desk.session_decisions).
bool S12Compute(const datetime asof_day, const string pass_name)
{
   int ns = ArraySize(g_sess_syms);
   ArrayResize(g_s12, ns);
   double cost = SessionSideCostBp, fin_annual = SessionFinancingAnnualPct / 100.0;
   int n_rank = 0;
   for(int s = 0; s < ns; s++)
   {
      g_s12[s].sym = g_sess_syms[s];
      g_s12[s].eligible = false; g_s12[s].s1 = false; g_s12[s].s2l = false; g_s12[s].s2s = false;
      g_s12[s].on_comp = 0; g_s12[s].id_comp = 0; g_s12[s].mean_on_bp = 0; g_s12[s].fin_bp = 0; g_s12[s].net_bp = 0;
      SessRow rows[];
      int nr = BuildSessionRows(g_sess_syms[s], rows);
      int m = -1;
      for(int j = nr - 1; j >= 0; j--) if(rows[j].day == asof_day) { m = j; break; }
      if(m < 1) continue;
      int last_clear = -1;
      for(int j = 0; j <= m; j++)
         if(j == 0 || (int)((rows[j].day - rows[j - 1].day) / SECONDS_PER_DAY) > 5) last_clear = j;       // a gap discards the window before it ranks
      if(last_clear == m || m - 1 - last_clear < SessionRankLookback) continue;
      double on_prod = 1.0, id_prod = 1.0, on_sum = 0.0, fin_sum = 0.0;
      for(int j = m - SessionRankLookback; j <= m - 1; j++)
      {
         double on = rows[j].open / rows[j - 1].close - 1.0;
         double idr = rows[j].close / rows[j].open - 1.0;
         int days = (int)((rows[j].day - rows[j - 1].day) / SECONDS_PER_DAY);
         double fin = fin_annual * (days * 24.0 - CASH_SESSION_HOURS) / (24.0 * 360.0);
         on_prod *= 1.0 + on; id_prod *= 1.0 + idr; on_sum += on; fin_sum += fin;
      }
      g_s12[s].eligible = true;
      g_s12[s].on_comp = on_prod - 1.0;
      g_s12[s].id_comp = id_prod - 1.0;
      g_s12[s].mean_on_bp = on_sum / SessionRankLookback / 0.0001;
      g_s12[s].fin_bp = fin_sum / SessionRankLookback / 0.0001;
      g_s12[s].net_bp = g_s12[s].mean_on_bp - g_s12[s].fin_bp - 2.0 * cost;
      g_s12[s].s1 = g_s12[s].net_bp > 0.0;
      n_rank++;
   }
   // S2: rank by trailing compounded overnight return, ties by symbol; the top quartile (rounded up) is long overnight,
   // and short intraday only where its trailing intraday compounded return is negative.
   int leaders = (n_rank >= 2) ? (n_rank + 3) / 4 : 0;
   bool taken[];
   ArrayResize(taken, ns);
   ArrayInitialize(taken, false);
   for(int pick = 0; pick < leaders; pick++)
   {
      int best = -1;
      for(int s = 0; s < ns; s++)
      {
         if(!g_s12[s].eligible || taken[s]) continue;
         if(best < 0 || g_s12[s].on_comp > g_s12[best].on_comp || (g_s12[s].on_comp == g_s12[best].on_comp && g_s12[s].sym < g_s12[best].sym)) best = s;
      }
      if(best < 0) break;
      taken[best] = true;
      g_s12[best].s2l = true;
      g_s12[best].s2s = g_s12[best].id_comp < 0.0;
   }
   g_s12_asof = DateKey(asof_day);
   for(int s = 0; s < ns; s++)
   {
      string d = "";
      JAdd(d, "pass", JQ(pass_name));
      JAdd(d, "as_of_day", JQ(IsoDay(asof_day)));
      JAdd(d, "eligible", JB(g_s12[s].eligible));
      JAdd(d, "overnight_gross_bp", JN(g_s12[s].mean_on_bp, 6));
      JAdd(d, "financing_bp", JN(g_s12[s].fin_bp, 6));
      JAdd(d, "round_trip_cost_bp", JN(2.0 * cost, 4));
      JAdd(d, "overnight_net_bp", JN(g_s12[s].net_bp, 6));
      JAdd(d, "s2_long_overnight", JB(g_s12[s].s2l));
      JAdd(d, "s2_short_intraday", JB(g_s12[s].s2s));
      JAdd(d, "broker_swap_long_raw", JN(SymbolInfoDouble(g_s12[s].sym, SYMBOL_SWAP_LONG), 6));
      JAdd(d, "broker_swap_short_raw", JN(SymbolInfoDouble(g_s12[s].sym, SYMBOL_SWAP_SHORT), 6));
      Journal("S1_S3_SESSION", g_s12[s].sym, g_s12[s].s1 ? "S1_LONG_OVERNIGHT" : "S1_FLAT", d);
   }
   return true;
}

// Spread gate: a spread wider than the registered per-side cost means the cost stand-in is understated, so no entry.
bool SpreadWithinRegisteredCost(const MqlTick &tk)
{
   double mid = 0.5 * (tk.ask + tk.bid);
   if(mid <= 0.0) return false;
   return (tk.ask - tk.bid) / mid * 10000.0 <= SessionSideCostBp;
}

SEND_RESULT SessionEntry(const string sym, const bool buy, const string leg, const string tag, const datetime day, const double risk_pct, const string note)
{
   MqlTick tk;
   OrderReq q0 = MakeReq("S1_S3_SESSION", leg, tag, sym, buy, 0.0, 0.0, day, risk_pct, "");
   if(!SymbolInfoTick(sym, tk) || tk.bid <= 0.0) return RefuseOrder(q0, "NO_QUOTE", true);
   if(!SpreadWithinRegisteredCost(tk)) return RefuseOrder(q0, "SPREAD_ABOVE_REGISTERED_SIDE_COST", false);
   double stop = 0.0;
   if(!CatastropheStop(sym, buy, tk, stop)) return RefuseOrder(q0, "NO_ATR_FOR_STOP", false);
   double lots = PlanLots(sym, risk_pct, buy ? tk.ask : tk.bid, stop);
   string d = "";
   JAdd(d, "book", JQ(note));
   OrderReq q = MakeReq("S1_S3_SESSION", leg, tag, sym, buy, lots, stop, day, risk_pct, d);
   if(lots <= 0.0) return RefuseOrder(q, "BELOW_MIN_LOT", false);
   return SendDemoOrder(q);
}

datetime PrevWeekdayMidnight(const datetime midnight)
{
   datetime t = midnight - SECONDS_PER_DAY;
   MqlDateTime d;
   TimeToStruct(t, d);
   while(d.day_of_week == 0 || d.day_of_week == 6)
   {
      t -= SECONDS_PER_DAY;
      TimeToStruct(t, d);
   }
   return t;
}

void RunS12(const datetime now)
{
   datetime ny = SrvToNy(now);
   MqlDateTime d;
   TimeToStruct(ny, d);
   if(d.day_of_week < 1 || d.day_of_week > 5) return;
   int tod = d.hour * 3600 + d.min * 60 + d.sec;
   datetime today = ny - (datetime)((long)ny % SECONDS_PER_DAY);
   // 16:00 New York: S1 and the S2 overnight longs for today's decision.
   if(tod >= 57600 && tod < 57600 + kSessionGraceSec && OnceFirst("S12L|" + IntegerToString(DateKey(today))))
   {
      if(!S12Compute(today, "OVERNIGHT_ENTRY_1600_NY")) return;
      int n_s1 = 0, n_lead = 0;
      for(int s = 0; s < ArraySize(g_s12); s++) { if(g_s12[s].s1) n_s1++; if(g_s12[s].s2l) n_lead++; }
      for(int s = 0; s < ArraySize(g_s12); s++)
      {
         if(g_s12[s].s1 && n_s1 > 0)
            SessionEntry(g_s12[s].sym, true, "S1", "SS1", today, MaxRiskPerTradePct / n_s1, "S1_OVERNIGHT");
         if(g_removed) return;
         if(g_s12[s].s2l && n_lead > 0)
            SessionEntry(g_s12[s].sym, true, "S2L", "S2L", today, MaxRiskPerTradePct / n_lead, "S2_LONG_OVERNIGHT");
         if(g_removed) return;
      }
   }
   // 09:30 New York: the S2 intraday shorts, for the prior session's rank (same window, so the decision is reproducible).
   if(tod >= 34200 && tod < 34200 + kSessionGraceSec && OnceFirst("S12S|" + IntegerToString(DateKey(today))))
   {
      datetime asof = PrevWeekdayMidnight(today);
      if(!S12Compute(asof, "INTRADAY_SHORT_0930_NY")) return;
      int n_lead = 0;
      for(int s = 0; s < ArraySize(g_s12); s++) if(g_s12[s].s2l) n_lead++;
      for(int s = 0; s < ArraySize(g_s12); s++)
      {
         if(g_s12[s].s2s && n_lead > 0)
            SessionEntry(g_s12[s].sym, false, "S2S", "S2S", asof, MaxRiskPerTradePct / n_lead, "S2_SHORT_INTRADAY");
         if(g_removed) return;
      }
   }
}

//+------------------------------------------------------------------+
//| S3: Tokyo / London / US windows on gold, DST-aware                |
//+------------------------------------------------------------------+
// The window-day return series of one label from closed H1 bars, strictly before target_utc_day (midnight UTC).
int S3Series(const string label, const datetime target_utc_day, double &ret[])
{
   ArrayResize(ret, 0);
   MqlRates h[];
   ArraySetAsSeries(h, false);
   int n = CopyRates(kS3Symbol, PERIOD_H1, 1, kH1History, h);
   if(n <= 0) return 0;
   datetime cur_day = 0;
   int cnt = 0;
   bool consecutive = true;
   double first_open = 0.0, last_close = 0.0;
   datetime prev_start = 0;
   for(int i = 0; i <= n; i++)
   {
      datetime start = 0, day = 0;
      bool hit = false;
      if(i < n)
      {
         start = SrvToUtc(h[i].time);
         day = start - (datetime)((long)start % SECONDS_PER_DAY);
         hit = (SessionLabelUtc(start) == label);
      }
      bool flush = (i == n) || (cnt > 0 && day != cur_day);          // one group per UTC date and label, as the Python twin groups them
      if(flush && cnt > 0)
      {
         if(cnt >= S3_MIN_BARS && consecutive && cur_day < target_utc_day && first_open > 0.0)
         {
            int k = ArraySize(ret);
            ArrayResize(ret, k + 1);
            ret[k] = last_close / first_open - 1.0;
         }
         cnt = 0; consecutive = true;
      }
      if(i == n || !hit) continue;
      if(cnt == 0) { cur_day = day; first_open = h[i].open; consecutive = true; }
      else if(start - prev_start != 3600) consecutive = false;
      last_close = h[i].close;
      prev_start = start;
      cnt++;
   }
   return ArraySize(ret);
}

// selected when the prior window-days' mean clears the round-trip cost with t >= SessionWindowTMin.
bool S3Selected(const string label, const datetime target_utc_day, double &mean_bp, double &tstat, int &nobs)
{
   mean_bp = 0.0; tstat = 0.0; nobs = 0;
   double series[];
   int total = S3Series(label, target_utc_day, series);
   int from = MathMax(0, total - SessionWindowLookback);
   int n = total - from;
   nobs = n;
   if(n < S3_MIN_OBS) return false;
   double sum = 0.0;
   for(int i = from; i < total; i++) sum += series[i];
   double mean = sum / n, ss = 0.0;
   for(int i = from; i < total; i++) ss += (series[i] - mean) * (series[i] - mean);
   double sd = MathSqrt(ss / (n - 1));
   mean_bp = mean / 0.0001;
   if(sd <= 0.0) return false;
   tstat = mean / (sd / MathSqrt((double)n));
   return tstat >= SessionWindowTMin && mean > 2.0 * SessionSideCostBp * 0.0001;
}

// First hour of the label's consecutive run on the UTC day, and the hour after its last; false when the run is shorter than S3_MIN_BARS.
bool S3Window(const string label, const datetime utc_day, datetime &w_start, datetime &w_end)
{
   int first = -1, last = -1;
   for(int hr = 0; hr < 24; hr++)
   {
      if(SessionLabelUtc(utc_day + hr * 3600) != label) continue;
      if(first < 0) first = hr;
      else if(hr != last + 1) return false;
      last = hr;
   }
   if(first < 0 || last - first + 1 < S3_MIN_BARS) return false;
   w_start = utc_day + first * 3600;
   w_end = utc_day + (last + 1) * 3600;
   return true;
}

void RunS3(const datetime now)
{
   datetime utc = SrvToUtc(now);
   datetime utc_day = utc - (datetime)((long)utc % SECONDS_PER_DAY);
   string labels[3] = {"TOKYO", "LONDON", "US"};
   for(int li = 0; li < 3; li++)
   {
      datetime ws = 0, we = 0;
      if(!S3Window(labels[li], utc_day, ws, we)) continue;
      if(utc < ws || utc >= ws + kSessionGraceSec) continue;
      if(!OnceFirst("S3|" + IntegerToString(DateKey(utc_day)) + "|" + labels[li])) continue;
      double mean_bp = 0.0, t = 0.0;
      int nobs = 0;
      bool sel = S3Selected(labels[li], utc_day, mean_bp, t, nobs);
      string d = "";
      JAdd(d, "window", JQ(labels[li]));
      JAdd(d, "window_start_utc", JQ(IsoUtc(ws)));
      JAdd(d, "window_end_utc", JQ(IsoUtc(we)));
      JAdd(d, "prior_n", IntegerToString(nobs));
      JAdd(d, "prior_mean_bp", JN(mean_bp, 6));
      JAdd(d, "t", JN(t, 6));
      JAdd(d, "round_trip_cost_bp", JN(2.0 * SessionSideCostBp, 4));
      JAdd(d, "selected", JB(sel));
      Journal("S1_S3_SESSION", kS3Symbol, sel ? "S3_WINDOW_SELECTED" : "S3_WINDOW_SKIPPED", d);
      if(sel) SessionEntry(kS3Symbol, true, "S3" + labels[li], LabelTag(labels[li]), utc_day, MaxRiskPerTradePct, "S3_" + labels[li]);
      if(g_removed) return;
   }
}

//+------------------------------------------------------------------+
//| Wednesday triple-swap carry                                       |
//+------------------------------------------------------------------+
// Signed swap in USD per lot per multiplier day, or false for a swap mode this EA does not model (it never guesses).
bool SwapUsdPerLot(const string sym, const bool long_side, const double mid, double &usd)
{
   double raw = SymbolInfoDouble(sym, long_side ? SYMBOL_SWAP_LONG : SYMBOL_SWAP_SHORT);
   ENUM_SYMBOL_SWAP_MODE mode = (ENUM_SYMBOL_SWAP_MODE)SymbolInfoInteger(sym, SYMBOL_SWAP_MODE);
   double upp = UsdPerPrice(sym), point = SymbolInfoDouble(sym, SYMBOL_POINT);
   if(upp <= 0.0 || !MathIsValidNumber(raw)) return false;
   switch(mode)
   {
      case SYMBOL_SWAP_MODE_POINTS:
         usd = raw * point * upp; return true;
      case SYMBOL_SWAP_MODE_CURRENCY_DEPOSIT:
         usd = raw; return true;
      case SYMBOL_SWAP_MODE_CURRENCY_MARGIN:
         if(SymbolInfoString(sym, SYMBOL_CURRENCY_MARGIN) != "USD") return false;
         usd = raw; return true;
      case SYMBOL_SWAP_MODE_CURRENCY_SYMBOL:
         if(SymbolInfoString(sym, SYMBOL_CURRENCY_BASE) != "USD") return false;
         usd = raw; return true;
      case SYMBOL_SWAP_MODE_INTEREST_CURRENT:
      case SYMBOL_SWAP_MODE_INTEREST_OPEN:
         usd = raw / 100.0 * (mid * upp) / 360.0; return true;
      default:
         return false;
   }
}

// One side of one symbol per lot (apex.mt5_demo_desk._leg), a pure function of its inputs: swap x multiplier against spread + slippage,
// commission and the adverse-move reserve. net > 0 is exactly: multiplier x swap > spread + slippage + commission + adverse reserve.
void TsEconomics(const double bid, const double ask, const double tick, const int digits, const double usd_per_price, const double slip_bp,
                 const double commission_side, const double adverse_bp, const double stop_bp, const int mult, const double swap_one, TsLeg &L)
{
   double mid = 0.5 * (bid + ask);
   double slip = mid * slip_bp * 0.0001;
   double ask_fill = CeilTickV(ask + slip, tick, digits), bid_fill = FloorTickV(bid - slip, tick, digits);
   L.mult = mult;
   L.bid = bid; L.ask = ask; L.mid = mid;
   L.swap_usd = mult * swap_one;
   L.notional = mid * usd_per_price;
   L.price_cost = (ask_fill - bid_fill) * usd_per_price;
   L.commission = 2.0 * commission_side;
   L.adverse = L.notional * adverse_bp * 0.0001;
   L.net = L.swap_usd - L.price_cost - L.commission - L.adverse;
   L.loss_stop = L.notional * stop_bp * 0.0001 + L.price_cost + L.commission;
}

bool BuildTsLeg(const string sym, const bool is_long, const MqlTick &tk, const int mult, const double adverse_bp, TsLeg &L)
{
   double tick = TickSize(sym), upp = UsdPerPrice(sym);
   if(tick <= 0.0 || upp <= 0.0) return false;
   double swap_one = 0.0;
   if(!SwapUsdPerLot(sym, is_long, 0.5 * (tk.bid + tk.ask), swap_one)) return false;
   L.sym = sym; L.is_long = is_long;
   TsEconomics(tk.bid, tk.ask, tick, (int)SymbolInfoInteger(sym, SYMBOL_DIGITS), upp, TripleSwapSlippageBp, CommissionUsdPerLotPerSide,
               adverse_bp, TripleSwapStopBp, mult, swap_one, L);
   L.lot_min = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   L.lot_max = LotMaxFor(sym);
   L.lot_step = LotStepFor(sym);
   return true;
}

// Both symbols are FX legs sharing a currency, or the gold/silver pair (apex.mt5_demo_desk._fx_relation_ok).
bool IsFxSymbol(const string s)
{
   if(StringLen(s) != 6) return false;
   string ccy[8] = {"AUD", "CAD", "CHF", "EUR", "GBP", "JPY", "NZD", "USD"};
   int hits = 0;
   for(int part = 0; part < 2; part++)
   {
      string c = StringSubstr(s, part * 3, 3);
      for(int i = 0; i < 8; i++) if(ccy[i] == c) { hits++; break; }
   }
   return hits == 2 && StringSubstr(s, 0, 3) != StringSubstr(s, 3, 3);
}

bool HedgeRelationOk(const string a, const string b)
{
   if(a == b) return false;
   if((a == "XAUUSD" && b == "XAGUSD") || (a == "XAGUSD" && b == "XAUUSD")) return true;
   if(!IsFxSymbol(a) || !IsFxSymbol(b)) return false;
   return StringSubstr(a, 0, 3) == StringSubstr(b, 0, 3) || StringSubstr(a, 3, 3) == StringSubstr(b, 3, 3);
}

void TsSkipNote(string &skipped, const string sym, const string reason)
{
   if(skipped != "") skipped += ",";
   skipped += "{\"symbol\":" + JQ(sym) + ",\"reason\":" + JQ(reason) + "}";
}

int TsFindLeg(const string sym, const bool is_long)
{
   for(int i = 0; i < ArraySize(g_ts_legs); i++) if(g_ts_legs[i].sym == sym && g_ts_legs[i].is_long == is_long) return i;
   return -1;
}

void RunTripleSwap(const datetime now)
{
   datetime ny = SrvToNy(now);
   MqlDateTime d;
   TimeToStruct(ny, d);
   if(d.day_of_week != 3) return;                                   // Wednesday New York
   int left = 17 * 3600 - (d.hour * 3600 + d.min * 60 + d.sec);    // seconds to the 17:00 New York rollover
   if(left <= 0 || left > TripleSwapEntryWindowMin * 60) return;     // only within the entry window before the rollover
   datetime today = ny - (datetime)((long)ny % SECONDS_PER_DAY);
   string key = "TS|" + IntegerToString(DateKey(today));
   if(g_ts_done == key) return;                                       // the day's single decision is already taken

   ArrayResize(g_ts_legs, 0);
   string skipped = "";
   double equity = AccountInfoDouble(ACCOUNT_EQUITY);
   bool usd_ok = (AccountInfoString(ACCOUNT_CURRENCY) == "USD");
   int nsym = ArraySize(g_carry_syms);
   for(int s = 0; s < nsym; s++)
   {
      string sym = g_carry_syms[s];
      MqlTick tk;
      if(!usd_ok) { TsSkipNote(skipped, sym, "ACCOUNT_CCY_NOT_USD"); continue; }
      if(!SymbolInfoTick(sym, tk) || tk.bid <= 0.0 || tk.ask < tk.bid) { TsSkipNote(skipped, sym, "NO_QUOTE"); continue; }
      long age = (long)(now - tk.time);
      if(age < 0 || age > TripleSwapQuoteMaxAgeSec) { TsSkipNote(skipped, sym, "STALE_OR_FUTURE_QUOTE"); continue; }
      if(SymbolInfoInteger(sym, SYMBOL_TRADE_MODE) != SYMBOL_TRADE_MODE_FULL) { TsSkipNote(skipped, sym, "SYMBOL_NOT_TRADABLE"); continue; }
      ENUM_DAY_OF_WEEK triple_day = (ENUM_DAY_OF_WEEK)SymbolInfoInteger(sym, SYMBOL_SWAP_ROLLOVER3DAYS);
      int mult = (triple_day == WEDNESDAY) ? 3 : 1;                  // the terminal's own triple day; never assumed
      if(mult < 2) { TsSkipNote(skipped, sym, "MULTIPLIER_NOT_ELEVATED"); continue; }
      for(int side = 0; side < 2; side++)
      {
         TsLeg L;
         if(!BuildTsLeg(sym, side == 0, tk, mult, TripleSwapAdverseFloorBp, L)) { TsSkipNote(skipped, sym, "SWAP_MODE_UNSUPPORTED"); continue; }
         int k = ArraySize(g_ts_legs);
         ArrayResize(g_ts_legs, k + 1);
         g_ts_legs[k] = L;
      }
   }
   double budget = equity * MaxRiskPerTradePct / 100.0;
   int nl = ArraySize(g_ts_legs);
   TsCand cands[];
   for(int a = 0; a < nl; a++)
   {
      if(g_ts_legs[a].net <= 0.0) continue;
      TsLeg A = g_ts_legs[a];
      double lots = MathMin(FloorToStep(budget / A.loss_stop, A.lot_step), FloorToStep(MathMin(TripleSwapMaxLotPerLeg, A.lot_max), A.lot_step));
      if(lots < A.lot_min) { TsSkipNote(skipped, A.sym, "BELOW_MIN_LOT"); continue; }
      int k = ArraySize(cands);
      ArrayResize(cands, k + 1);
      cands[k].kind = 0; cands[k].a = a; cands[k].b = -1; cands[k].lots_a = lots; cands[k].lots_b = 0.0; cands[k].net_usd = lots * A.net;
   }
   // Delta-neutral pairs: a long leg and a short leg of related symbols, both legs charged in full, residual notional within the preset.
   for(int ia = 0; ia < ArraySize(g_carry_syms); ia++)
      for(int ib = 0; ib < ArraySize(g_carry_syms); ib++)
      {
         if(!HedgeRelationOk(g_carry_syms[ia], g_carry_syms[ib])) continue;
         int a = TsFindLeg(g_carry_syms[ia], true), b = TsFindLeg(g_carry_syms[ib], false);
         if(a < 0 || b < 0) continue;
         TsLeg A = g_ts_legs[a], B = g_ts_legs[b];
         double usd = MathMin(MathMin(MathMin(TripleSwapMaxLotPerLeg, A.lot_max) * A.notional, MathMin(TripleSwapMaxLotPerLeg, B.lot_max) * B.notional),
                              budget / (A.loss_stop / A.notional + B.loss_stop / B.notional));
         usd = FloorToStep(usd, MathMax(A.lot_step * A.notional, B.lot_step * B.notional));
         double la = FloorToStep(usd / A.notional, A.lot_step), lb = FloorToStep(usd / B.notional, B.lot_step);
         if(la < A.lot_min || lb < B.lot_min) { TsSkipNote(skipped, A.sym + "/" + B.sym, "BELOW_MIN_LOT"); continue; }
         double na = la * A.notional, nb = lb * B.notional;
         double big = MathMax(na, nb), small = MathMin(na, nb);
         double net = la * A.net + lb * B.net;
         if(big - small > big * (TripleSwapHedgeResidualPct / 100.0) || net <= 0.0) continue;
         int k = ArraySize(cands);
         ArrayResize(cands, k + 1);
         cands[k].kind = 1; cands[k].a = a; cands[k].b = b; cands[k].lots_a = la; cands[k].lots_b = lb; cands[k].net_usd = net;
      }
   int best = -1;
   for(int c = 0; c < ArraySize(cands); c++)
      if(best < 0 || cands[c].net_usd > cands[best].net_usd) best = c;

   // Every evaluated leg, qualifying or not, so each Wednesday can be audited against the scorer.
   string legs_json = "";
   for(int g = 0; g < nl; g++)
   {
      if(legs_json != "") legs_json += ",";
      legs_json += "{\"symbol\":" + JQ(g_ts_legs[g].sym) + ",\"side\":" + JQ(g_ts_legs[g].is_long ? "long" : "short") +
                   ",\"multiplier\":" + IntegerToString(g_ts_legs[g].mult) + ",\"swap_usd_per_lot\":" + JN(g_ts_legs[g].swap_usd, 4) +
                   ",\"price_cost_usd_per_lot\":" + JN(g_ts_legs[g].price_cost, 4) + ",\"commission_usd_per_lot\":" + JN(g_ts_legs[g].commission, 4) +
                   ",\"adverse_reserve_usd_per_lot\":" + JN(g_ts_legs[g].adverse, 4) + ",\"net_usd_per_lot\":" + JN(g_ts_legs[g].net, 4) + "}";
   }
   string dj = "";
   JAdd(dj, "rollover_utc", JQ(IsoUtc(NyToUtc(today + 17 * 3600))));
   JAdd(dj, "seconds_to_rollover", IntegerToString(left));
   JAdd(dj, "adverse_bp", JN(TripleSwapAdverseFloorBp, 4));
   JAdd(dj, "candidates", IntegerToString(ArraySize(cands)));
   JAdd(dj, "skipped", "[" + skipped + "]");
   JAdd(dj, "legs", "[" + legs_json + "]");
   if(best < 0)
   {
      // Quotes and swap terms are re-read every cycle; the day's "no candidate" is only recorded when the window is about to close.
      if(left <= 2 * kTimerSec + 2) { Journal("CFD_TRIPLE_SWAP", "", "NO_CANDIDATE", dj); g_ts_done = key; }
      return;
   }
   g_ts_done = key;
   TsLeg A = g_ts_legs[cands[best].a];
   JAdd(dj, "best_kind", JQ(cands[best].kind == 0 ? "SINGLE" : "PAIR_HEDGED"));
   JAdd(dj, "best_net_usd", JN(cands[best].net_usd, 2));
   Journal("CFD_TRIPLE_SWAP", A.sym, "CANDIDATE_SELECTED", dj);

   // Entry: each leg with its own protective stop (TripleSwapStopBp of mid, rounded away from price).
   int legs_n = (cands[best].kind == 1) ? 2 : 1;
   ulong first_ticket = 0;
   for(int lg = 0; lg < legs_n; lg++)
   {
      TsLeg L = g_ts_legs[lg == 0 ? cands[best].a : cands[best].b];
      double lots = (lg == 0) ? cands[best].lots_a : cands[best].lots_b;
      double dist = L.mid * TripleSwapStopBp * 0.0001;
      double stop = L.is_long ? FloorToTick(L.sym, L.bid - dist) : CeilToTick(L.sym, L.ask + dist);
      string dl = "";
      JAdd(dl, "multiplier", IntegerToString(L.mult));
      JAdd(dl, "swap_usd_per_lot_total", JN(L.swap_usd, 4));
      JAdd(dl, "price_cost_usd_per_lot", JN(L.price_cost, 4));
      JAdd(dl, "commission_usd_per_lot", JN(L.commission, 4));
      JAdd(dl, "adverse_reserve_usd_per_lot", JN(L.adverse, 4));
      JAdd(dl, "net_usd_per_lot", JN(L.net, 4));
      JAdd(dl, "kind", JQ(cands[best].kind == 0 ? "SINGLE" : "PAIR_HEDGED"));
      OrderReq q = MakeReq("CFD_TRIPLE_SWAP", "", "TSW", L.sym, L.is_long, lots, stop, today, MaxRiskPerTradePct, dl);
      SEND_RESULT res = SendDemoOrder(q);
      if(g_removed) return;
      if(lg == 0 && res == SEND_SENT) first_ticket = FindOurPosition(L.sym, "TSW");
      if(lg == 1 && res != SEND_SENT && res != SEND_DRYRUN && first_ticket != 0)
      {
         // A pair is only a hedge as a pair: unwind the first leg (a risk reduction) when the second one fails.
         CloseOurPosition(first_ticket, "CFD_TRIPLE_SWAP", "PAIR_SECOND_LEG_FAILED");
      }
   }
}

//+------------------------------------------------------------------+
//| Timed exits for every non-V1 position (risk reductions)           |
//+------------------------------------------------------------------+
datetime NextCashOpenNy(const datetime open_ny)
{
   datetime t = open_ny - (datetime)((long)open_ny % SECONDS_PER_DAY) + SECONDS_PER_DAY;
   MqlDateTime d;
   TimeToStruct(t, d);
   while(d.day_of_week == 0 || d.day_of_week == 6)
   {
      t += SECONDS_PER_DAY;
      TimeToStruct(t, d);
   }
   return t + 34200;                                               // 09:30 New York
}

void ManagePositions(const datetime now)
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong ticket = PositionGetTicket(i);
      if(ticket == 0 || !IsOurSelectedPosition()) continue;
      string tag = PositionTag();
      datetime opened = (datetime)PositionGetInteger(POSITION_TIME);
      datetime open_ny = SrvToNy(opened), now_ny = SrvToNy(now);
      long age = (long)(now - opened);
      string why = "";
      if(tag == "TSW")
      {
         datetime roll = open_ny - (datetime)((long)open_ny % SECONDS_PER_DAY) + 17 * 3600;
         if(now_ny >= roll + kCarryExitDelaySec || age > 20 * 3600) why = "after_rollover";
      }
      else if(tag == "SS1" || tag == "S2L")
      {
         if(now_ny >= NextCashOpenNy(open_ny) || age > 40 * 3600) why = "next_cash_open";
      }
      else if(tag == "S2S")
      {
         datetime close_ny = open_ny - (datetime)((long)open_ny % SECONDS_PER_DAY) + 57600;
         if(now_ny >= close_ny || age > 12 * 3600) why = "cash_close";
      }
      else if(tag == "S3U" || tag == "S3L" || tag == "S3T")
      {
         datetime utc_now = SrvToUtc(now);
         datetime hour_start = utc_now - (datetime)((long)utc_now % 3600);
         if(SessionLabelUtc(hour_start) != TagLabel(tag) || age > 12 * 3600) why = "window_end";
      }
      if(why != "") CloseOurPosition(ticket, tag == "TSW" ? "CFD_TRIPLE_SWAP" : "S1_S3_SESSION", why);
   }
}

//+------------------------------------------------------------------+
//| Start-up self-test. Every table below is a known answer generated  |
//| from apex/mt5_demo_desk.py; tests/test_wave42d_mt5_ea_parity.py    |
//| re-derives each one from the Python module and fails on any drift, |
//| and OnInit refuses to start unless this EA's own code reproduces   |
//| them. Hour rows: UTC date | one code per UTC hour (U US, L London, |
//| T Tokyo, - off). Server rows: name | verdict with the IC Markets   |
//| requirement | verdict without it.                                   |
//+------------------------------------------------------------------+
const string kKatHours[] = {
   "2026-01-14|TTTTTT--LLLLLLUUUUUUU---",
   "2026-03-09|TTTTTT--LLLLLUUUUUUU----",
   "2026-03-30|TTTTTT-LLLLLLUUUUUUU----",
   "2026-07-15|TTTTTT-LLLLLLUUUUUUU----",
   "2026-10-26|TTTTTT--LLLLLUUUUUUU----",
   "2026-11-02|TTTTTT--LLLLLLUUUUUUU---",
   "2026-12-02|TTTTTT--LLLLLLUUUUUUU---",
   "2026-12-04|TTTTTT--LLLLLLUUUUUUU---",
   "2026-12-05|------------------------",
   "2026-12-06|------------------------",
   "2026-12-07|TTTTTT--LLLLLLUUUUUUU---"
};

const string kKatRollover[] = {
   "2026-02-04|22",
   "2026-03-07|22",
   "2026-03-08|21",
   "2026-03-09|21",
   "2026-07-01|21",
   "2026-10-31|21",
   "2026-11-01|22",
   "2026-11-02|22",
   "2026-12-02|22",
   "2027-03-13|22",
   "2027-03-14|21",
   "2027-11-06|21",
   "2027-11-07|22"
};

const string kKatServers[] = {
   "ICMarketsSC-Demo|1|1",
   "ICMarketsSC-Demo02|1|1",
   "ICMarketsSC-Demo9|1|1",
   "ICMarketsEU-Demo|1|1",
   "ICMarketsAU-Demo|1|1",
   "ICMarketsGlobal-Demo|1|1",
   "ICMarkets-Demo|1|1",
   "IC Markets-Demo|1|1",
   "IC Markets Demo|1|1",
   "icmarketssc-demo|1|1",
   "ICMARKETSSC-DEMO|1|1",
   "ICMarketsSC-Live|0|0",
   "ICMarketsSC-Live02|0|0",
   "ICMarketsSC-Real|0|0",
   "ICMarketsSC-Demo-Live|0|0",
   "ICMarketsSC-Demo-Contest|0|0",
   "ICMarketsSC-Demo-Prod|0|0",
   "ICMarketsSC-Demo-Real|0|0",
   "ICMarketsSC-Demo-Production|0|0",
   "MetaQuotes-Demo|0|1",
   "Other-Demo|0|1",
   "Demo|0|1",
   "ICMarketsSC|0|0",
   "ICMarketsSC-Dem0|0|0",
   "ICMarketsSC-Demo |0|0",
   " ICMarketsSC-Demo|0|0",
   "ICMarketsSC-Demo.|0|0",
   "ICMarketsXX-Demo|0|1",
   "ICMarketsSC-Demox|0|1",
   "ICMarketsSC--Demo|0|1",
   "RealICMarketsSC-Demo|0|0",
   "ICMarketsSC-Demo_live|0|0",
   "ICMarkets-Demo-Contest|0|0"
};

const string kKatV1[] = {
   "219|122.215336|0.08802098993835959|0.13178663982361866|111.164883125|1.481369|0.9427754853332843|0.08105523465654076|1|0|0",
   "226|119.635215|0.043266654352883745|0.13178663982361866|111.63497061|1.47617945|0.9265297497174194|0.07900619015732326|1|1|1",
   "231|119.571383|0.016229188758049795|0.13178663982361866|111.935566655|1.42635745|0.9145825179342236|0.07958648741050726|1|2|2",
   "250|116.697809|-0.04497521995607491|0.13178663982361866|113.12571244|1.44219215|0.9167011204090749|0.07837298630003756|1|1|1",
   "270|124.684666|0.0283336896792448|0.12264844211595925|115.0712464|1.51914735|0.9035749580778083|0.07617599208928343|1|1|1",
   "300|130.110964|0.11493921878173394|0.12408621955783254|118.51412988|1.47450795|0.9064315471395085|0.07471808640387519|1|0|0",
   "339|125.362213|-0.042303984950442554|0.12408621955783254|121.14335018|1.51896|0.8709722958326191|0.07396384042087649|1|1|1"
};

const string kKatLots[] = {
   "100000|0.5|62.35|100|3.5|0.01|0.01|100|0.08",
   "100000|0.25|62.35|100|3.5|0.01|0.01|100|0.04",
   "25000|0.5|50.50|100|3.5|0.01|0.01|100|0.02",
   "100000|0.0625|62.35|100|3.5|0.01|0.01|100|0.01",
   "1000|0.5|62.35|100|3.5|0.01|0.01|100|0"
};

const string kKatTs[] = {
   "long|1.16450|1.16452|0.00001|100000|1|3.5|5|50|3|-6.2|-18.6|116451.0|26.0|7.0|58.2255|-109.8255|615.255",
   "short|1.16450|1.16452|0.00001|100000|1|3.5|5|50|3|2.1|6.3|116451.0|26.0|7.0|58.2255|-84.9255|615.255"
};

const string kKatClientId[] = {
   "V1_ROC_RESET|2026-12-02|US500|BUY||02de874239ed7112ad8b7e7d",
   "CFD_TRIPLE_SWAP|2026-12-02|EURUSD|SELL||085c39bdf052f7a9dea22eef",
   "S1_S3_SESSION|2026-12-02|XAUUSD|BUY|S1|1ad625c02e5116b3d7c9ae59",
   "S1_S3_SESSION|2026-12-03|US30|SELL|S2S|65f07699acc262232d0ba07a"
};

const string kKatHedge[] = {
   "EURUSD|GBPUSD",
   "EURUSD|AUDUSD",
   "EURUSD|EURGBP",
   "EURUSD|EURJPY",
   "GBPUSD|EURUSD",
   "GBPUSD|AUDUSD",
   "USDJPY|USDCHF",
   "USDJPY|EURJPY",
   "USDCHF|USDJPY",
   "AUDUSD|EURUSD",
   "AUDUSD|GBPUSD",
   "XAUUSD|XAGUSD",
   "XAGUSD|XAUUSD",
   "EURGBP|EURUSD",
   "EURGBP|EURJPY",
   "EURJPY|EURUSD",
   "EURJPY|USDJPY",
   "EURJPY|EURGBP"
};

bool KatNear(const double a, const double b) { return MathAbs(a - b) <= 1e-7 * MathMax(1.0, MathAbs(b)); }

datetime KatDate(const string iso)
{
   return StringToTime(StringSubstr(iso, 0, 4) + "." + StringSubstr(iso, 5, 2) + "." + StringSubstr(iso, 8, 2) + " 00:00");
}

bool SelfTestClock(string &why)
{
   for(int i = 0; i < ArraySize(kKatHours); i++)
   {
      string parts[];
      if(StringSplit(kKatHours[i], '|', parts) != 2 || StringLen(parts[1]) != 24) { why = "KAT_HOURS_FORMAT"; return false; }
      datetime d0 = KatDate(parts[0]);
      for(int h = 0; h < 24; h++)
      {
         string lab = SessionLabelUtc(d0 + h * 3600);
         string code = (lab == "US") ? "U" : (lab == "LONDON") ? "L" : (lab == "TOKYO") ? "T" : "-";
         if(StringSubstr(parts[1], h, 1) != code) { why = "KAT_SESSION_LABEL " + parts[0] + " hour " + IntegerToString(h); return false; }
      }
   }
   for(int i = 0; i < ArraySize(kKatRollover); i++)
   {
      string parts[];
      if(StringSplit(kKatRollover[i], '|', parts) != 2) { why = "KAT_ROLLOVER_FORMAT"; return false; }
      datetime ny17 = KatDate(parts[0]) + 17 * 3600;
      MqlDateTime u;
      TimeToStruct(NyToUtc(ny17), u);
      if(u.hour != (int)StringToInteger(parts[1]) || u.min != 0) { why = "KAT_ROLLOVER_UTC " + parts[0]; return false; }
      if(SrvToNy(NyToSrv(ny17)) != ny17 || ((long)NyToSrv(ny17)) % SECONDS_PER_DAY != 0) { why = "KAT_ROLLOVER_SERVER_MIDNIGHT " + parts[0]; return false; }
   }
   return true;
}

bool SelfTestServers(string &why)
{
   for(int i = 0; i < ArraySize(kKatServers); i++)
   {
      string parts[], r;
      if(StringSplit(kKatServers[i], '|', parts) != 3) { why = "KAT_SERVER_FORMAT"; return false; }
      if(ServerNameVerdict(parts[0], true, r) != (parts[1] == "1")) { why = "KAT_SERVER_VERDICT_IC [" + parts[0] + "]"; return false; }
      if(ServerNameVerdict(parts[0], false, r) != (parts[2] == "1")) { why = "KAT_SERVER_VERDICT [" + parts[0] + "]"; return false; }
   }
   return true;
}

bool SelfTestIds(string &why)
{
   for(int i = 0; i < ArraySize(kKatClientId); i++)
   {
      string parts[];
      if(StringSplit(kKatClientId[i], '|', parts) != 6) { why = "KAT_CID_FORMAT"; return false; }
      string text = parts[0] + "|" + parts[1] + "|" + parts[2] + "|" + parts[3];
      if(parts[4] != "") text += "|" + parts[4];
      if(Sha24(text) != parts[5]) { why = "KAT_CLIENT_ID " + text; return false; }
   }
   for(int i = 0; i < ArraySize(kKatHedge); i++)
   {
      string parts[];
      if(StringSplit(kKatHedge[i], '|', parts) != 2 || !HedgeRelationOk(parts[0], parts[1])) { why = "KAT_HEDGE_RELATION"; return false; }
   }
   if(HedgeRelationOk("EURUSD", "USDJPY") || HedgeRelationOk("US500", "USTEC") || HedgeRelationOk("EURUSD", "EURUSD")) { why = "KAT_HEDGE_REFUSAL"; return false; }
   return true;
}

bool SelfTestMoney(string &why)
{
   for(int i = 0; i < ArraySize(kKatLots); i++)
   {
      string p[];
      if(StringSplit(kKatLots[i], '|', p) != 9) { why = "KAT_LOTS_FORMAT"; return false; }
      double lots = LotsMath(StringToDouble(p[0]), StringToDouble(p[1]), 1.0, StringToDouble(p[2]), StringToDouble(p[3]), StringToDouble(p[4]),
                             StringToDouble(p[5]), StringToDouble(p[6]), StringToDouble(p[7]));
      if(MathAbs(lots - StringToDouble(p[8])) > 1e-9) { why = "KAT_LOTS row " + IntegerToString(i); return false; }
   }
   for(int i = 0; i < ArraySize(kKatTs); i++)
   {
      string p[];
      if(StringSplit(kKatTs[i], '|', p) != 18) { why = "KAT_TS_FORMAT"; return false; }
      TsLeg L;
      TsEconomics(StringToDouble(p[1]), StringToDouble(p[2]), StringToDouble(p[3]), 10, StringToDouble(p[4]), StringToDouble(p[5]), StringToDouble(p[6]),
                  StringToDouble(p[7]), StringToDouble(p[8]), (int)StringToInteger(p[9]), StringToDouble(p[10]), L);
      if(!KatNear(L.swap_usd, StringToDouble(p[11])) || !KatNear(L.notional, StringToDouble(p[12])) || !KatNear(L.price_cost, StringToDouble(p[13])) ||
         !KatNear(L.commission, StringToDouble(p[14])) || !KatNear(L.adverse, StringToDouble(p[15])) || !KatNear(L.net, StringToDouble(p[16])) ||
         !KatNear(L.loss_stop, StringToDouble(p[17])))
      { why = "KAT_TRIPLE_SWAP_LEG " + p[0]; return false; }
   }
   return true;
}

double KatClose(const int i)
{
   return NormalizeDouble(100.0 * (1.0 + 0.0009 * i + 0.05 * MathSin(0.07 * i) + 0.015 * MathSin(0.5 * i)), 6);
}

bool SelfTestV1(string &why)
{
   const int n = 340;
   MqlRates rr[];
   ArrayResize(rr, n);
   for(int i = 0; i < n; i++)
   {
      double c = KatClose(i), o = (i > 0) ? KatClose(i - 1) : c;
      rr[i].time = (datetime)(i * SECONDS_PER_DAY);
      rr[i].open = o; rr[i].close = c;
      rr[i].high = NormalizeDouble(MathMax(o, c) * 1.004, 6);
      rr[i].low  = NormalizeDouble(MathMin(o, c) * 0.996, 6);
   }
   V1Params reg;
   reg.roc = 50; reg.peak = 60; reg.ma = 200; reg.slope = 20; reg.atr = 20;
   V1Feat f[];
   if(!V1Compute(rr, n, reg, f)) { why = "KAT_V1_NOT_READY"; return false; }
   double pk[8] = {0.10, 0.10, 0.10, 0.10, 0.20, 0.20, 0.20, 0.20};      // the registered grid: peak x reset band x trail
   double bd[8] = {0.02, 0.02, 0.05, 0.05, 0.02, 0.02, 0.05, 0.05};
   double tr[8] = {3.0, 0.0, 3.0, 0.0, 3.0, 0.0, 3.0, 0.0};
   for(int i = 0; i < ArraySize(kKatV1); i++)
   {
      string p[];
      if(StringSplit(kKatV1[i], '|', p) != 11) { why = "KAT_V1_FORMAT"; return false; }
      int at = (int)StringToInteger(p[0]);
      if(at < 0 || at >= n || !f[at].ready) { why = "KAT_V1_INDEX"; return false; }
      bool ok = KatNear(f[at].close, StringToDouble(p[1])) && KatNear(f[at].roc, StringToDouble(p[2])) && KatNear(f[at].peak, StringToDouble(p[3])) &&
                KatNear(f[at].ma, StringToDouble(p[4])) && KatNear(f[at].atr, StringToDouble(p[5])) && KatNear(f[at].k, StringToDouble(p[6])) &&
                KatNear(f[at].vol, StringToDouble(p[7])) && ((int)f[at].rising == (int)StringToInteger(p[8])) &&
                CellsFiringOn(f[at], true, pk, bd, tr, 8) == (int)StringToInteger(p[9]) && CellsFiringOn(f[at], false, pk, bd, tr, 8) == (int)StringToInteger(p[10]);
      if(!ok) { why = "KAT_V1 bar " + p[0]; return false; }
   }
   return true;
}

bool SelfTests(string &why)
{
   why = "";
   return SelfTestClock(why) && SelfTestServers(why) && SelfTestIds(why) && SelfTestMoney(why) && SelfTestV1(why);
}

//+------------------------------------------------------------------+
//| Orchestration                                                     |
//+------------------------------------------------------------------+
void RunDesk()
{
   if(g_removed) return;
   datetime now = TimeTradeServer();
   if(now == g_last_run) return;
   g_last_run = now;
   RiskStateUpdate(now);
   ManagePositions(now);
   if(EnableV1RocReset) RunV1(now);
   if(g_removed) return;
   if(EnableSessionDesk) { RunS12(now); if(!g_removed) RunS3(now); }
   if(g_removed) return;
   if(EnableTripleSwap) RunTripleSwap(now);
   if(now - g_last_status >= 30)
   {
      g_last_status = now;
      string why = "";
      bool open = RiskGateOpen(why);
      Comment(EA_NAME, " ", EA_VERSION, "  [", ModeName(), "]\nDEMO account verified. Risk gate: ", open ? "OPEN" : "CLOSED " + why,
              "\nJournal: MQL5\\Files\\", kJournalFile);
   }
}

bool ValidateInputs(string &why)
{
   why = "";
   if(DemoOnlyGuard != true || LiveAccountHardBlock != true) { why = "DemoOnlyGuard and LiveAccountHardBlock must stay true"; return false; }
   if(ProtectiveStopRequired != true) { why = "ProtectiveStopRequired must stay true"; return false; }
   if(RiskReductionsNeverBlocked != true) { why = "RiskReductionsNeverBlocked must stay true"; return false; }
   if(MagicNumber != REGISTERED_MAGIC) { why = "MagicNumber must be the registered 22041"; return false; }
   if(!(MaxRiskPerTradePct > 0.0 && MaxRiskPerTradePct <= CAP_RISK_PCT)) { why = "MaxRiskPerTradePct must be in (0, 0.50]"; return false; }
   if(!(MaxDailyLossPct > 0.0 && MaxDailyLossPct <= CAP_DAILY_LOSS_PCT)) { why = "MaxDailyLossPct must be in (0, 2.00]"; return false; }
   if(!(MaxDrawdownPct > 0.0 && MaxDrawdownPct <= CAP_DRAWDOWN_PCT)) { why = "MaxDrawdownPct must be in (0, 8.00]"; return false; }
   if(!(LotStep > 0.0)) { why = "LotStep must be positive"; return false; }
   if(V1RocPeriod < 2 || V1PeakWindow < 2 || V1MaPeriod < 2 || V1MaSlopeBars < 1 || V1AtrPeriod < 2 || V1MaxHoldSessions < 1) { why = "V1 periods out of range"; return false; }
   if(V1MaPeriod + V1MaSlopeBars + V1MaxHoldSessions + SIGMA_YEAR + V1RocPeriod >= kV1History - 10) { why = "V1 periods need more history than the EA fetches"; return false; }
   if(!(V1AtrStopMult > 0.0) || !(V1RocStopPct > 0.0)) { why = "V1 stop multiples must be positive"; return false; }
   if(SessionRankLookback < 20 || SessionWindowLookback < S3_MIN_OBS || !(SessionWindowTMin > 0.0)) { why = "session lookbacks out of range"; return false; }
   if(TripleSwapRolloverClock != "NY1700_WEDNESDAY") { why = "TripleSwapRolloverClock supports NY1700_WEDNESDAY only"; return false; }
   if(TripleSwapEntryWindowMin < 1 || TripleSwapEntryWindowMin > 60) { why = "TripleSwapEntryWindowMin out of range"; return false; }
   if(TripleSwapQuoteMaxAgeSec < 1 || TripleSwapQuoteMaxAgeSec > 300) { why = "TripleSwapQuoteMaxAgeSec out of range"; return false; }
   if(TripleSwapAdverseFloorBp < 0.0 || TripleSwapSlippageBp < 0.0 || !(TripleSwapMaxLotPerLeg > 0.0) || !(TripleSwapStopBp > 0.0)) { why = "TripleSwap costs out of range"; return false; }
   if(TripleSwapHedgeResidualPct < 0.0 || TripleSwapHedgeResidualPct > 100.0) { why = "TripleSwapHedgeResidualPct out of range"; return false; }
   if(CommissionUsdPerLotPerSide < 0.0 || SessionSideCostBp < 0.0 || SessionFinancingAnnualPct < 0.0) { why = "cost inputs must not be negative"; return false; }
   return true;
}

int OnInit()
{
   g_removed = false;
   // 1. The hard demo-only gate: nothing else runs before it, and a refusal removes the EA.
   if(DemoOnlyGuard != true || LiveAccountHardBlock != true)
   {
      Print("APEX-DEMO-EA CRITICAL REFUSAL: DemoOnlyGuard and LiveAccountHardBlock must stay true.");
      ExpertRemove();
      return INIT_FAILED;
   }
   string reason = "";
   if(!VerifyDemoOnlyAccount(reason, !DryRunSignalJournalOnly))
   {
      Print("APEX-DEMO-EA CRITICAL REFUSAL: ", reason, ". This EA trades IC Markets DEMO accounts only; it will not run here.");
      string dg = "";
      JAdd(dg, "reason", JQ(reason));
      Journal("GATE", "", "REFUSED_NOT_DEMO", dg);
      ExpertRemove();
      return INIT_FAILED;
   }
   if(!ValidateInputs(reason))
   {
      Print("APEX-DEMO-EA refuses its inputs: ", reason);
      ExpertRemove();
      return INIT_FAILED;
   }
   // 1b. The EA's own code must reproduce the Python twin's known answers (clock, gate, client id, sizing, carry economics, V1 features).
   if(!SelfTests(reason))
   {
      Print("APEX-DEMO-EA self-test FAILED: ", reason, ". The EA refuses to start.");
      string ds = "";
      JAdd(ds, "reason", JQ(reason));
      Journal("EA", "", "SELFTEST_FAILED", ds);
      ExpertRemove();
      return INIT_FAILED;
   }
   // 2. Lists and the V1 cell grid (peak x reset band x trail, in the registered order).
   double peaks[], bands[], trails[];
   if(!ParseNumberList(V1PeakMinPctList, peaks, false) || !ParseNumberList(V1ResetBandPctList, bands, false) || !ParseNumberList(V1TrailAtrList, trails, true))
   {
      Print("APEX-DEMO-EA refuses its V1 cell lists.");
      ExpertRemove();
      return INIT_FAILED;
   }
   g_ncells = 0;
   g_trail_mult = 0.0;
   ArrayResize(g_cell_peak, 0); ArrayResize(g_cell_band, 0); ArrayResize(g_cell_trail, 0);
   for(int a = 0; a < ArraySize(peaks); a++)
      for(int b = 0; b < ArraySize(bands); b++)
         for(int c = 0; c < ArraySize(trails); c++)
         {
            ArrayResize(g_cell_peak, g_ncells + 1); ArrayResize(g_cell_band, g_ncells + 1); ArrayResize(g_cell_trail, g_ncells + 1);
            g_cell_peak[g_ncells] = peaks[a] / 100.0;
            g_cell_band[g_ncells] = bands[b] / 100.0;
            g_cell_trail[g_ncells] = trails[c];
            if(trails[c] > 0.0 && g_trail_mult <= 0.0) g_trail_mult = trails[c];
            g_ncells++;
         }
   if(ParseSymbolList(V1Symbols, g_v1_syms) < 1 || ParseSymbolList(SessionSymbols, g_sess_syms) < 1)
   {
      Print("APEX-DEMO-EA refuses empty symbol lists.");
      ExpertRemove();
      return INIT_FAILED;
   }
   ArrayResize(g_carry_syms, 0);
   for(int i = 0; i < ArraySize(g_v1_syms) + ArraySize(g_sess_syms); i++)
   {
      string s = (i < ArraySize(g_v1_syms)) ? g_v1_syms[i] : g_sess_syms[i - ArraySize(g_v1_syms)];
      bool have = false;
      for(int j = 0; j < ArraySize(g_carry_syms); j++) if(g_carry_syms[j] == s) have = true;
      if(have) continue;
      ArrayResize(g_carry_syms, ArraySize(g_carry_syms) + 1);
      g_carry_syms[ArraySize(g_carry_syms) - 1] = s;
   }
   ArrayResize(g_v1s, ArraySize(g_v1_syms));
   for(int i = 0; i < ArraySize(g_v1_syms); i++)
   {
      g_v1s[i].bar = 0; g_v1s[i].ready = false; g_v1s[i].decision_bar = 0; g_v1s[i].firing[0] = 0; g_v1s[i].firing[1] = 0;
      g_v1s[i].done[0] = true; g_v1s[i].done[1] = true; g_v1s[i].exit_why[0] = ""; g_v1s[i].exit_why[1] = ""; g_v1s[i].close = 0; g_v1s[i].atr = 0; g_v1s[i].k = 0; g_v1s[i].next_try = 0;
   }
   string missing = "";
   for(int i = 0; i < ArraySize(g_carry_syms); i++)
      if(!SymbolSelect(g_carry_syms[i], true)) { if(missing != "") missing += ","; missing += g_carry_syms[i]; }
   if(kS3Symbol != "" && !SymbolSelect(kS3Symbol, true)) { if(missing != "") missing += ","; missing += kS3Symbol; }
   // 3. Order preconditions that are not an account-mode question: USD account, hedging margin mode.
   g_block_reason = "";
   if(AccountInfoString(ACCOUNT_CURRENCY) != "USD") g_block_reason = "ACCOUNT_CCY_NOT_USD";
   else if((ENUM_ACCOUNT_MARGIN_MODE)AccountInfoInteger(ACCOUNT_MARGIN_MODE) != ACCOUNT_MARGIN_MODE_RETAIL_HEDGING) g_block_reason = "ACCOUNT_NOT_HEDGING";
   RiskStateInit();
   ArrayResize(g_once, 0);
   g_trade.SetExpertMagicNumber((ulong)MagicNumber);
   g_trade.SetAsyncMode(false);
   EventSetTimer(kTimerSec);
   string d = "";
   JAdd(d, "account_trade_mode", JQ("DEMO"));
   JAdd(d, "server", JQ(AccountInfoString(ACCOUNT_SERVER)));
   JAdd(d, "account_currency", JQ(AccountInfoString(ACCOUNT_CURRENCY)));
   JAdd(d, "orders_blocked_reason", JQ(g_block_reason));
   JAdd(d, "dry_run_signal_journal_only", JB(DryRunSignalJournalOnly));
   JAdd(d, "require_ic_markets_demo_server", JB(RequireICMarketsDemoServer));
   JAdd(d, "magic", IntegerToString((long)MagicNumber));
   JAdd(d, "max_risk_per_trade_pct", JN(MaxRiskPerTradePct, 4));
   JAdd(d, "max_daily_loss_pct", JN(MaxDailyLossPct, 4));
   JAdd(d, "max_drawdown_pct", JN(MaxDrawdownPct, 4));
   JAdd(d, "v1_cells", IntegerToString(g_ncells));
   JAdd(d, "symbols_unavailable", JQ(missing));
   JAdd(d, "tester", JB((bool)MQLInfoInteger(MQL_TESTER)));
   Journal("EA", "", "INIT_OK", d);
   Print("APEX-DEMO-EA ", EA_VERSION, " started in ", ModeName(), " on a verified demo account.");
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   EventKillTimer();
   Comment("");
   string d = "";
   JAdd(d, "reason_code", IntegerToString(reason));
   Journal("EA", "", "DEINIT", d);
}

void OnTick()
{
   if(!DemoGateOrRemove(!DryRunSignalJournalOnly, "OnTick")) return;
   RunDesk();
}

void OnTimer()
{
   if(!DemoGateOrRemove(!DryRunSignalJournalOnly, "OnTimer")) return;
   RunDesk();
}
//+------------------------------------------------------------------+
