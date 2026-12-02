//+------------------------------------------------------------------+
//| ApexLiveBridgeEA.mq5                                              |
//|                                                                  |
//| APEX IC Markets MT5 file bridge (Wave 53-2). The EA side of       |
//| Mt5BridgeTransport in apex/live/deribit_mt5_pred_transports.py.   |
//|                                                                  |
//| SHIPS DISARMED: InpLiveArmed = false refuses every opening. Only  |
//| the owner flips it, in the EA properties dialog, on the chart.    |
//| Reductions (reduce_only) are never blocked by arming, GLOBAL_HALT,|
//| the spread, the daily loss limit or the lot cap: closing risk     |
//| must always be able to go.                                        |
//|                                                                  |
//| Wire contract (all paths inside the MT5 common folder,           |
//| FILE_COMMON, under InpBridgeSubdir):                             |
//|   inbox/<comment>.json   one command per order, written by the   |
//|                          transport (own *.tmp, atomic replace).  |
//|                          <comment>.claim beside it is the        |
//|                          transport's marker: the EA never        |
//|                          touches it.                             |
//|   outbox/<comment>.json  the EA's ack: comment, retcode, status, |
//|                          volume_filled (exact text), order,      |
//|                          deal, position_ticket (+ reason, ...).  |
//|   heartbeat.json         rewritten every timer cycle; its age is |
//|                          its mtime on the PC clock.              |
//|   journal/<comment>.json this EA's marker, written BEFORE         |
//|                          OrderSend: a comment in the journal is  |
//|                          never sent again.                       |
//|   GLOBAL_HALT            present: no opening, pending orders of   |
//|                          InpMagicNumber cancelled, reductions go. |
//| Every file the EA writes is a <name>.ea.tmp first, then           |
//| FileMove(..., FILE_REWRITE | FILE_COMMON) over the target.        |
//|                                                                  |
//| Command bytes are the transport's dumps_exact(cmd): compact JSON, |
//| keys in a fixed order, numbers as exact text, ending              |
//| ,"digest":"<64 hex>"} where digest = SHA-256 of the same bytes    |
//| with that suffix replaced by "}". The EA hashes the bytes it      |
//| read (CryptEncode CRYPT_HASH_SHA256) and parses only those bytes. |
//|                                                                  |
//| No WebRequest, no sockets, no DLL imports, no credentials: the    |
//| only way in or out is the bridge folder.                          |
//+------------------------------------------------------------------+
#property copyright "APEX Quant Desk"
#property version   "1.00"
#property description "APEX IC Markets MT5 file bridge. Ships DISARMED (InpLiveArmed=false): openings refused until the owner arms it."
#property description "Reductions are never blocked. A reduce_only command can never open or flip a position (hedging or netting)."
#property strict

#include <Trade\Trade.mqh>

//+------------------------------------------------------------------+
//| Inputs: safe, disarmed, micro-canary defaults                     |
//+------------------------------------------------------------------+
input string InpBridgeSubdir       = "apex_mt5_bridge";               // bridge folder inside the MT5 common Files folder
input bool   InpLiveArmed          = false;                           // owner only: true lets OPENINGS through
input bool   InpRequireRealAccount = false;                           // true: openings need ACCOUNT_TRADE_MODE_REAL
input double InpMaxLotPerOrder     = 0.01;                            // opening lot cap per order (micro canary)
input double InpMaxSpreadPoints    = 50.0;                            // opening refused above this spread
input double InpMaxDailyLossUsd    = 100.0;                           // openings stop at this realized + floating day loss
input string InpAllowedSymbols     = "XAUUSD,EURUSD,GBPUSD,USDJPY";   // openings only on these symbols
input int    InpTimerMs            = 250;                             // timer period (heartbeat + inbox scan)
input int    InpDeviationPoints    = 20;                              // max slippage for openings (points)
input ulong  InpMagicNumber        = 530001;                          // magic stamped on every order the EA sends

//+------------------------------------------------------------------+
//| Contract constants                                                |
//+------------------------------------------------------------------+
#define APEX_EA_NAME               "ApexLiveBridgeEA"
#define APEX_EA_VERSION            "1.00"
#define APEX_CMD_SCHEMA            "apex.mt5.bridge.cmd.v1"
#define APEX_ACK_SCHEMA            "apex.mt5.bridge.ack.v1"
#define APEX_HB_SCHEMA             "apex.mt5.bridge.heartbeat.v1"
#define APEX_JOURNAL_SCHEMA        "apex.mt5.bridge.journal.v1"
#define APEX_INBOX                 "inbox"
#define APEX_OUTBOX                "outbox"
#define APEX_JOURNAL               "journal"
#define APEX_QUARANTINE            "quarantine"
#define APEX_HEARTBEAT_FILE        "heartbeat.json"
#define APEX_HALT_FILE             "GLOBAL_HALT"
#define APEX_LOCK_FILE             "ea.lock"
#define APEX_TMP_SUFFIX            ".ea.tmp"
#define APEX_DIGEST_PREFIX         ",\"digest\":\""
#define APEX_DIGEST_SUFFIX_LEN     77            // ,"digest":" (11) + 64 hex + "} (2)
#define APEX_COMMENT_MAX           24            // MT5 holds 31; the server may rewrite the tail
#define APEX_CLOID_MAX             64
#define APEX_SYMBOL_MAX            32
#define APEX_DECIMAL_MAX           32
#define APEX_CMD_MAX_BYTES         4096
#define APEX_MAX_TTL_MS            300000        // an opening that lives longer than 5 minutes is refused
#define APEX_CLOCK_SLACK_MS        5000          // created_ms this far ahead of the PC clock is refused
#define APEX_MAX_DEVIATION         1000
#define APEX_MAX_CMDS_PER_TICK     16
#define APEX_RECONCILE_EVERY_MS    5000
#define APEX_RECONCILE_MAX_AGE_MS  604800000     // 7 days
#define APEX_HISTORY_LOOKBACK_SEC  2592000       // 30 days of history searched by comment
#define APEX_TIMER_MIN_MS          50
#define APEX_TIMER_MAX_MS          5000
#define APEX_JOURNAL_PENDING       "pending"     // journal\pending\: only the markers still being reconciled
#define APEX_MAX_REDUCTIONS_PER_TICK 256         // reductions per tick; openings wait while any is left
#define APEX_MAX_INBOX_SCAN        65536         // names listed per tick (no reduction is lost behind a cap of openings)
#define APEX_RECONCILE_PER_TICK    8             // reconcile markers per pass, round robin
#define APEX_FILEMOVE_RETRIES      5             // FileMove tries, Sleep(5) apart (a reader may hold the target)

//+------------------------------------------------------------------+
//| Reason codes (tests/test_wave53_mt5_ea_contract.py pins this set  |
//| to apex/live/mt5_ea_verifier.py EA_REASON_CODES)                  |
//+------------------------------------------------------------------+
#define R_OK                              "OK"
#define R_ALREADY_EXECUTED                "ALREADY_EXECUTED"
#define R_SEND_INTERRUPTED                "SEND_INTERRUPTED"
#define R_BAD_COMMAND_SIZE                "BAD_COMMAND_SIZE"
#define R_BAD_COMMAND_JSON                "BAD_COMMAND_JSON"
#define R_SHA256_MISMATCH                 "SHA256_MISMATCH"
#define R_BAD_COMMAND_SCHEMA              "BAD_COMMAND_SCHEMA"
#define R_BAD_COMMAND_FIELD               "BAD_COMMAND_FIELD"
#define R_ACTION_UNSUPPORTED              "ACTION_UNSUPPORTED"
#define R_COMMENT_FILENAME_MISMATCH       "COMMENT_FILENAME_MISMATCH"
#define R_COMMENT_CLOID_MISMATCH          "COMMENT_CLOID_MISMATCH"
#define R_REDUCE_TAKES_NO_SL_TP           "REDUCE_TAKES_NO_SL_TP"
#define R_OPENING_TAKES_NO_TICKET         "OPENING_TAKES_NO_TICKET"
#define R_HISTORY_UNAVAILABLE             "HISTORY_UNAVAILABLE"
#define R_COMMAND_EXPIRED                 "COMMAND_EXPIRED"
#define R_COMMAND_EXPIRY_MISSING          "COMMAND_EXPIRY_MISSING"
#define R_COMMAND_TTL_INVALID             "COMMAND_TTL_INVALID"
#define R_COMMAND_CLOCK_SKEW              "COMMAND_CLOCK_SKEW"
#define R_INPUTS_INVALID                  "INPUTS_INVALID"
#define R_EA_DISARMED                     "EA_DISARMED"
#define R_GLOBAL_HALT                     "GLOBAL_HALT"
#define R_ACCOUNT_CONTEST_REFUSED         "ACCOUNT_CONTEST_REFUSED"
#define R_ACCOUNT_NOT_REAL                "ACCOUNT_NOT_REAL"
#define R_ACCOUNT_TRADE_MODE_UNKNOWN      "ACCOUNT_TRADE_MODE_UNKNOWN"
#define R_MARGIN_MODE_UNSUPPORTED         "MARGIN_MODE_UNSUPPORTED"
#define R_TRADING_NOT_ALLOWED             "TRADING_NOT_ALLOWED"
#define R_SYMBOL_NOT_ALLOWED              "SYMBOL_NOT_ALLOWED"
#define R_SYMBOL_UNAVAILABLE              "SYMBOL_UNAVAILABLE"
#define R_SYMBOL_TRADE_DISABLED           "SYMBOL_TRADE_DISABLED"
#define R_QUOTE_INVALID                   "QUOTE_INVALID"
#define R_SPREAD_TOO_WIDE                 "SPREAD_TOO_WIDE"
#define R_ACCOUNT_CURRENCY_NOT_USD        "ACCOUNT_CURRENCY_NOT_USD"
#define R_DAILY_PNL_UNAVAILABLE           "DAILY_PNL_UNAVAILABLE"
#define R_DAILY_LOSS_LIMIT                "DAILY_LOSS_LIMIT"
#define R_VOLUME_OFF_STEP                 "VOLUME_OFF_STEP"
#define R_BELOW_MIN_LOT                   "BELOW_MIN_LOT"
#define R_ABOVE_MAX_LOT_PER_ORDER         "ABOVE_MAX_LOT_PER_ORDER"
#define R_ABOVE_BROKER_MAX_LOT            "ABOVE_BROKER_MAX_LOT"
#define R_STOP_LOSS_MISSING               "STOP_LOSS_MISSING"
#define R_STOP_LOSS_OFF_POINT             "STOP_LOSS_OFF_POINT"
#define R_STOP_LOSS_WRONG_SIDE            "STOP_LOSS_WRONG_SIDE"
#define R_STOP_LOSS_INSIDE_STOPS_LEVEL    "STOP_LOSS_INSIDE_STOPS_LEVEL"
#define R_TAKE_PROFIT_OFF_POINT           "TAKE_PROFIT_OFF_POINT"
#define R_TAKE_PROFIT_WRONG_SIDE          "TAKE_PROFIT_WRONG_SIDE"
#define R_TAKE_PROFIT_INSIDE_STOPS_LEVEL  "TAKE_PROFIT_INSIDE_STOPS_LEVEL"
#define R_ORDER_CHECK_FAILED              "ORDER_CHECK_FAILED"
#define R_JOURNAL_WRITE_FAILED            "JOURNAL_WRITE_FAILED"
#define R_REDUCE_ONLY_POSITION_NOT_FOUND  "REDUCE_ONLY_POSITION_NOT_FOUND"
#define R_REDUCE_ONLY_WRONG_SIDE          "REDUCE_ONLY_WRONG_SIDE"
#define R_REDUCE_ONLY_WOULD_OPEN_OR_FLIP  "REDUCE_ONLY_WOULD_OPEN_OR_FLIP"
#define R_REDUCE_ONLY_NOTHING_TO_REDUCE   "REDUCE_ONLY_NOTHING_TO_REDUCE"
#define R_ORDER_SEND_REJECTED             "ORDER_SEND_REJECTED"
#define R_ORDER_SEND_UNKNOWN              "ORDER_SEND_UNKNOWN"

//+------------------------------------------------------------------+
//| Types                                                             |
//+------------------------------------------------------------------+
struct ApexCommand
  {
   string            schema;
   string            cloid;
   string            comment;
   long              magic;
   string            action;
   string            symbol;
   string            side;
   string            volume_text;
   bool              has_sl;
   string            sl_text;
   bool              has_tp;
   string            tp_text;
   bool              has_ticket;
   long              position_ticket;
   bool              reduce_only;
   long              deviation_points;
   long              created_ms;
   bool              has_expiry;
   long              expires_ms;
  };

struct ApexAck
  {
   string            comment;
   string            cloid;
   long              retcode;
   string            status;
   string            reason;
   double            volume_filled;
   ulong             order;
   ulong             deal;
   ulong             position_ticket;
   double            price;
   int               price_digits;
   string            symbol;
   string            side;
   int               reduce_only;      // -1 unknown, 0 false, 1 true
   bool              idempotent;
   bool              sent;             // handed to OrderSend by this EA (the journal holds the marker)
   bool              needs_reconcile;  // the venue's answer is not complete yet (no deal ticket / price)
  };

//+------------------------------------------------------------------+
//| Globals                                                           |
//+------------------------------------------------------------------+
CTrade   g_trade;
string   g_dir        = "";
string   g_inbox      = "";
string   g_outbox     = "";
string   g_journal    = "";
string   g_quarantine = "";
string   g_pending    = "";
string   g_allowed[];
int      g_lock_handle = INVALID_HANDLE;
bool     g_inputs_ok   = false;
bool     g_halt        = false;
long     g_last_reconcile_ms = 0;
long     g_last_warn_ms      = 0;
ulong    g_quarantine_seq    = 0;
ulong    g_reconcile_index   = 0;
int      g_inbox_pending     = 0;
int      g_inbox_unreadable  = 0;

//+------------------------------------------------------------------+
//| Clock: the PC clock only (the transport stamps created_ms /       |
//| expires_ms with it). TimeGMT has one-second resolution, so an     |
//| expiry is checked against the END of the current second: a       |
//| command is never read as fresher than it is.                      |
//+------------------------------------------------------------------+
long NowMsFloor()
  {
   return (long)TimeGMT() * 1000;
  }

long NowMsCeil()
  {
   return (long)TimeGMT() * 1000 + 999;
  }

//+------------------------------------------------------------------+
//| Text validation                                                   |
//+------------------------------------------------------------------+
bool IsAlnum(const ushort c)
  {
   return (c >= '0' && c <= '9') || (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z');
  }

bool IsCommentChar(const ushort c)
  {
   return IsAlnum(c) || c == '_' || c == '-';
  }

// 1..24 ASCII [A-Za-z0-9_-]: no "..", "/", "\", ":", ".", spaces or control characters (it is also a file name)
bool ValidComment(const string s)
  {
   int n = StringLen(s);
   if(n < 1 || n > APEX_COMMENT_MAX)
      return false;
   for(int i = 0; i < n; i++)
      if(!IsCommentChar(StringGetCharacter(s, i)))
         return false;
   return true;
  }

// the transport's cloid grammar: [A-Za-z0-9_.:-]{1,64}
bool ValidCloid(const string s)
  {
   int n = StringLen(s);
   if(n < 1 || n > APEX_CLOID_MAX)
      return false;
   for(int i = 0; i < n; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(!(IsCommentChar(c) || c == '.' || c == ':'))
         return false;
     }
   return true;
  }

// the transport's symbol grammar: [A-Za-z0-9_.#+-]{1,32}
bool ValidSymbolName(const string s)
  {
   int n = StringLen(s);
   if(n < 1 || n > APEX_SYMBOL_MAX)
      return false;
   for(int i = 0; i < n; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(!(IsCommentChar(c) || c == '.' || c == '#' || c == '+'))
         return false;
     }
   return true;
  }

// exact decimal text as the transport writes it: digits, optionally "." and more digits, no sign, no exponent
bool ValidDecimalText(const string s)
  {
   int n = StringLen(s);
   if(n < 1 || n > APEX_DECIMAL_MAX)
      return false;
   int dots = 0;
   for(int i = 0; i < n; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(c == '.')
        {
         dots++;
         if(dots > 1 || i == 0 || i == n - 1)
            return false;
        }
      else
         if(c < '0' || c > '9')
            return false;
     }
   return true;
  }

bool PositiveDecimal(const string s)
  {
   return ValidDecimalText(s) && StringToDouble(s) > 0.0;
  }

int DecimalPlaces(const string s)
  {
   int dot = StringFind(s, ".");
   return dot < 0 ? 0 : StringLen(s) - dot - 1;
  }

bool IsLowerHex(const string s, const int len)
  {
   if(StringLen(s) != len)
      return false;
   for(int i = 0; i < len; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f')))
         return false;
     }
   return true;
  }

bool ValidSubdir(const string s)
  {
   int n = StringLen(s);
   if(n < 1 || n > 64)
      return false;
   for(int i = 0; i < n; i++)
      if(!IsCommentChar(StringGetCharacter(s, i)))
         return false;
   return true;
  }

//+------------------------------------------------------------------+
//| SHA-256 (native CryptEncode)                                      |
//+------------------------------------------------------------------+
string Sha256Hex(const uchar &data[])
  {
   uchar key[];
   uchar digest[];
   if(CryptEncode(CRYPT_HASH_SHA256, data, key, digest) != 32)
      return "";
   string hex = "";
   for(int i = 0; i < 32; i++)
      hex += StringFormat("%02x", digest[i]);
   return hex;
  }

// mt5_comment(cloid): a 24-character comment-safe cloid is its own comment, else "apx" + 21 hex of sha256(cloid)
string CommentForCloid(const string cloid)
  {
   if(StringLen(cloid) == APEX_COMMENT_MAX && ValidComment(cloid))
      return cloid;
   uchar bytes[];
   int len = StringLen(cloid);
   int n = StringToCharArray(cloid, bytes, 0, len, CP_UTF8);
   if(n != len || len < 1)
      return "";
   ArrayResize(bytes, n);
   string h = Sha256Hex(bytes);
   if(h == "")
      return "";
   return "apx" + StringSubstr(h, 0, APEX_COMMENT_MAX - 3);
  }

//+------------------------------------------------------------------+
//| JSON output helpers                                               |
//+------------------------------------------------------------------+
string JEsc(const string s)
  {
   string out = "";
   int n = StringLen(s);
   for(int i = 0; i < n; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(c == '"')
         out += "\\\"";
      else
         if(c == '\\')
            out += "\\\\";
         else
            if(c < 0x20 || c > 0x7E)
               out += StringFormat("\\u%04x", (int)c);
            else
               out += ShortToString(c);
     }
   return out;
  }

string Q(const string s)
  {
   return "\"" + JEsc(s) + "\"";
  }

string KV(const string key, const string raw_json)
  {
   return "\"" + key + "\":" + raw_json;
  }

string JBool(const bool b)
  {
   return b ? "true" : "false";
  }

string JNum(const double v, const int digits)
  {
   if(!MathIsValidNumber(v))
      return "null";
   return DoubleToString(v, digits);
  }

// shortest exact-looking text with at most 8 decimals: 0.01 -> "0.01", 1.0 -> "1", 0 -> "0"
string DecText(const double v)
  {
   if(!MathIsValidNumber(v))
      return "0";
   string s = DoubleToString(v, 8);
   if(StringFind(s, ".") >= 0)
     {
      int n = StringLen(s);
      while(n > 0 && StringGetCharacter(s, n - 1) == '0')
         n--;
      if(n > 0 && StringGetCharacter(s, n - 1) == '.')
         n--;
      s = StringSubstr(s, 0, n);
     }
   if(s == "" || s == "-0")
      s = "0";
   return s;
  }

string JDec(const double v)
  {
   if(!MathIsValidNumber(v))
      return "null";
   return DecText(v);
  }

string JTicket(const ulong v)
  {
   return v == 0 ? "null" : StringFormat("%I64u", v);
  }

//+------------------------------------------------------------------+
//| Files (all FILE_COMMON)                                           |
//+------------------------------------------------------------------+
// <path>.ea.tmp, flushed, then FileMove over the target: a reader sees the old file or the new one, never half
bool WriteAtomic(const string path, const string text)
  {
   string tmp = path + APEX_TMP_SUFFIX;
   uchar bytes[];
   int len = StringLen(text);
   int n = StringToCharArray(text, bytes, 0, len, CP_UTF8);
   if(n < 1)
      return false;
   int h = FileOpen(tmp, FILE_WRITE | FILE_BIN | FILE_COMMON);
   if(h == INVALID_HANDLE)
      return false;
   uint written = FileWriteArray(h, bytes, 0, n);
   FileFlush(h);
   FileClose(h);
   if(written != (uint)n)
     {
      FileDelete(tmp, FILE_COMMON);
      return false;
     }
   bool moved = false;
   for(int attempt = 0; attempt < APEX_FILEMOVE_RETRIES && !moved; attempt++)
     {
      if(attempt > 0)
         Sleep(5);                                   // a reader (the transport) may hold the target open for a moment
      moved = FileMove(tmp, FILE_COMMON, path, FILE_REWRITE | FILE_COMMON);
     }
   if(!moved)
     {
      FileDelete(tmp, FILE_COMMON);
      return false;
     }
   return true;
  }

// >0 bytes read; -1 not readable now (try next tick); -2 empty or larger than max_bytes
int ReadAllBytes(const string path, uchar &out[], const int max_bytes)
  {
   int h = FileOpen(path, FILE_READ | FILE_BIN | FILE_COMMON | FILE_SHARE_READ);
   if(h == INVALID_HANDLE)
      return -1;
   ulong size = FileSize(h);
   if(size == 0 || size > (ulong)max_bytes)
     {
      FileClose(h);
      return -2;
     }
   int n = (int)size;
   ArrayResize(out, n);
   uint got = FileReadArray(h, out, 0, n);
   FileClose(h);
   if(got != (uint)n)
      return -1;
   return n;
  }

string ReadText(const string path, const int max_bytes)
  {
   uchar raw[];
   int n = ReadAllBytes(path, raw, max_bytes);
   if(n <= 0)
      return "";
   return CharArrayToString(raw, 0, n, CP_UTF8);
  }

bool HaltPresent()
  {
   string p = g_dir + "\\" + APEX_HALT_FILE;
   ResetLastError();
   if(FileIsExist(p, FILE_COMMON))
      return true;
   if(GetLastError() == ERR_FILE_IS_DIRECTORY)        // a folder named GLOBAL_HALT still halts
      return true;
   if(FileIsExist(p + ".txt", FILE_COMMON))           // Explorer's hidden ".txt" still halts
      return true;
   return false;
  }

void WarnThrottled(const string msg)
  {
   long now = NowMsFloor();
   if(now - g_last_warn_ms < 60000)
      return;
   g_last_warn_ms = now;
   Print("APEX bridge: ", msg);
  }

// a file whose name is not exactly <comment>.json with a valid comment ("X.JSON" included) is moved aside, never read;
// the tick counter keeps names unique across restarts and FILE_REWRITE never lets a collision wedge the inbox
void Quarantine(const string name)
  {
   g_quarantine_seq++;
   string dst = g_quarantine + "\\" + StringFormat("q%I64d_%I64u_%I64u.bad", NowMsFloor(), GetTickCount64(), g_quarantine_seq);
   if(!FileMove(g_inbox + "\\" + name, FILE_COMMON, dst, FILE_COMMON | FILE_REWRITE))
      WarnThrottled("inbox file with an invalid name could not be quarantined");
  }

// exactly <comment>.json: a lower-case ".json" and a valid comment (Windows lists "*.json" case-insensitively)
bool InboxNameValid(const string name)
  {
   int n = StringLen(name);
   return n > 5 && StringSubstr(name, n - 5) == ".json" && ValidComment(StringSubstr(name, 0, n - 5));
  }

//+------------------------------------------------------------------+
//| Account / symbol facts                                            |
//+------------------------------------------------------------------+
string TradeModeText()
  {
   ENUM_ACCOUNT_TRADE_MODE m = (ENUM_ACCOUNT_TRADE_MODE)AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(m == ACCOUNT_TRADE_MODE_REAL)
      return "REAL";
   if(m == ACCOUNT_TRADE_MODE_DEMO)
      return "DEMO";
   if(m == ACCOUNT_TRADE_MODE_CONTEST)
      return "CONTEST";
   return "UNKNOWN";
  }

string MarginModeText()
  {
   ENUM_ACCOUNT_MARGIN_MODE m = (ENUM_ACCOUNT_MARGIN_MODE)AccountInfoInteger(ACCOUNT_MARGIN_MODE);
   if(m == ACCOUNT_MARGIN_MODE_RETAIL_HEDGING)
      return "HEDGING";
   if(m == ACCOUNT_MARGIN_MODE_RETAIL_NETTING)
      return "NETTING";
   if(m == ACCOUNT_MARGIN_MODE_EXCHANGE)
      return "EXCHANGE";
   return "UNKNOWN";
  }

string MaskedLogin()
  {
   string s = IntegerToString(AccountInfoInteger(ACCOUNT_LOGIN));
   int n = StringLen(s);
   if(n <= 3)
      return "***";
   string m = "";
   for(int i = 0; i < n - 3; i++)
      m += "*";
   return m + StringSubstr(s, n - 3);
  }

bool TerminalConnected()
  {
   return TerminalInfoInteger(TERMINAL_CONNECTED) != 0;
  }

bool TradingAllowed()
  {
   return TerminalConnected() && TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0 && MQLInfoInteger(MQL_TRADE_ALLOWED) != 0
          && AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) != 0 && AccountInfoInteger(ACCOUNT_TRADE_EXPERT) != 0;
  }

bool SymbolAllowed(const string sym)
  {
   for(int i = 0; i < ArraySize(g_allowed); i++)
      if(g_allowed[i] == sym)
         return true;
   return false;
  }

string SymbolTradeModeText(const string sym)
  {
   ENUM_SYMBOL_TRADE_MODE m = (ENUM_SYMBOL_TRADE_MODE)SymbolInfoInteger(sym, SYMBOL_TRADE_MODE);
   if(m == SYMBOL_TRADE_MODE_FULL)
      return "FULL";
   if(m == SYMBOL_TRADE_MODE_LONGONLY)
      return "LONGONLY";
   if(m == SYMBOL_TRADE_MODE_SHORTONLY)
      return "SHORTONLY";
   if(m == SYMBOL_TRADE_MODE_CLOSEONLY)
      return "CLOSEONLY";
   return "DISABLED";
  }

bool OnStep(const double x, const double step)
  {
   if(step <= 0.0)
      return false;
   double q = x / step;
   return MathAbs(q - MathRound(q)) < 1e-6;
  }

int StepDigits(const double step)
  {
   int d = 0;
   double s = step;
   while(d < 8 && MathAbs(s - MathRound(s)) > 1e-9)
     {
      s *= 10.0;
      d++;
     }
   return d;
  }

// rounds DOWN onto the lot step and never above v: a reduction never closes more than asked
double FloorToStep(const double v, const double step)
  {
   if(step <= 0.0 || !MathIsValidNumber(step) || !MathIsValidNumber(v) || v <= 0.0)
      return 0.0;
   int d = StepDigits(step);
   double q = MathFloor(v / step + 1e-12);
   double res = NormalizeDouble(q * step, d);
   if(res > v)
      res = NormalizeDouble(res - step, d);
   return res < 0.0 ? 0.0 : res;
  }

// a reduction takes what liquidity there is (IOC before FOK) and never rests (no RETURN); an opening is all or nothing (FOK
// before IOC) and rests only where the venue allows it (never under Market Execution)
ENUM_ORDER_TYPE_FILLING FillingFor(const string sym, const bool reduce_only)
  {
   long modes = SymbolInfoInteger(sym, SYMBOL_FILLING_MODE);
   bool fok = (modes & SYMBOL_FILLING_FOK) == SYMBOL_FILLING_FOK;
   bool ioc = (modes & SYMBOL_FILLING_IOC) == SYMBOL_FILLING_IOC;
   if(reduce_only)
     {
      if(ioc)
         return ORDER_FILLING_IOC;
      return ORDER_FILLING_FOK;                      // request / instant execution always accept FOK for market orders
     }
   if(fok)
      return ORDER_FILLING_FOK;
   if(ioc)
      return ORDER_FILLING_IOC;
   ENUM_SYMBOL_TRADE_EXECUTION ex = (ENUM_SYMBOL_TRADE_EXECUTION)SymbolInfoInteger(sym, SYMBOL_TRADE_EXEMODE);
   if(ex == SYMBOL_TRADE_EXECUTION_MARKET)
      return ORDER_FILLING_FOK;
   return ORDER_FILLING_RETURN;
  }

bool IsChargeDeal(const ENUM_DEAL_TYPE t)
  {
   return t == DEAL_TYPE_COMMISSION || t == DEAL_TYPE_COMMISSION_DAILY || t == DEAL_TYPE_COMMISSION_MONTHLY
          || t == DEAL_TYPE_COMMISSION_AGENT_DAILY || t == DEAL_TYPE_COMMISSION_AGENT_MONTHLY || t == DEAL_TYPE_CHARGE;
  }

// realized P&L since UTC midnight (trade deals plus commission / charge deals) + floating P&L of every open position, in
// account currency. History is selected in server time: UTC midnight is moved by the server's offset (to the quarter hour).
bool DailyPnl(double &pnl)
  {
   pnl = 0.0;
   datetime now = TimeTradeServer();
   if(now <= 0)
      now = TimeCurrent();
   if(now <= 0)
      return false;                                  // no server clock: fail closed
   datetime gmt = TimeGMT();
   if(gmt <= 0)
      return false;
   long offset = (long)MathRound((double)((long)now - (long)gmt) / 900.0) * 900;
   long day0_utc = ((long)gmt / 86400) * 86400;
   if(!HistorySelect((datetime)(day0_utc + offset), now + 86400))
      return false;
   int n = HistoryDealsTotal();
   for(int i = 0; i < n; i++)
     {
      ulong d = HistoryDealGetTicket(i);
      if(d == 0)
         continue;
      ENUM_DEAL_TYPE t = (ENUM_DEAL_TYPE)HistoryDealGetInteger(d, DEAL_TYPE);
      if(t != DEAL_TYPE_BUY && t != DEAL_TYPE_SELL && !IsChargeDeal(t))
         continue;
      pnl += HistoryDealGetDouble(d, DEAL_PROFIT) + HistoryDealGetDouble(d, DEAL_SWAP)
             + HistoryDealGetDouble(d, DEAL_COMMISSION) + HistoryDealGetDouble(d, DEAL_FEE);
     }
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      if(PositionGetTicket(i) == 0)
         continue;
      pnl += PositionGetDouble(POSITION_PROFIT) + PositionGetDouble(POSITION_SWAP);
     }
   return MathIsValidNumber(pnl);
  }

//+------------------------------------------------------------------+
//| Idempotency: has this comment ever reached the venue?             |
//| 1 found (ack filled in), 0 not found, -1 history unreadable.      |
//| The comment is matched whole, or its full 24-char head when the   |
//| server rewrote the tail. Magic is not filtered on purpose: any    |
//| trace of the comment means "already sent".                       |
//+------------------------------------------------------------------+
bool CommentMatches(const string stored, const string cmt)
  {
   if(stored == cmt)
      return true;
   int n = StringLen(cmt);
   return n == APEX_COMMENT_MAX && StringLen(stored) > n && StringSubstr(stored, 0, n) == cmt;
  }

// digits of a symbol the ack names; 0 when it cannot be selected (the ack then prints the price unrounded)
int SymbolDigits(const string sym)
  {
   if(sym == "" || !SymbolSelect(sym, true))
      return 0;
   return (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
  }

// the history order that carried the comment (the lowest ticket when several did); 0 when none is in the selected history
ulong HistoryOrderByComment(const string cmt)
  {
   ulong best = 0;
   int m = HistoryOrdersTotal();
   for(int i = 0; i < m; i++)
     {
      ulong o = HistoryOrderGetTicket(i);
      if(o == 0 || !CommentMatches(HistoryOrderGetString(o, ORDER_COMMENT), cmt))
         continue;
      if(best == 0 || o < best)
         best = o;
     }
   return best;
  }

// no history order: the DEAL_ORDER of the earliest trade deal carrying the comment (one order only, never several)
ulong EarliestDealOrderByComment(const string cmt)
  {
   ulong best = 0;
   int n = HistoryDealsTotal();
   for(int i = 0; i < n; i++)
     {
      ulong d = HistoryDealGetTicket(i);
      if(d == 0 || !CommentMatches(HistoryDealGetString(d, DEAL_COMMENT), cmt))
         continue;
      ENUM_DEAL_TYPE t = (ENUM_DEAL_TYPE)HistoryDealGetInteger(d, DEAL_TYPE);
      if(t != DEAL_TYPE_BUY && t != DEAL_TYPE_SELL)
         continue;
      ulong o = (ulong)HistoryDealGetInteger(d, DEAL_ORDER);
      if(o > 0 && (best == 0 || o < best))
         best = o;
     }
   return best;
  }

// volume and VWAP of the trade deals of ONE order (DEAL_ORDER == order): a later stop-loss close carrying a rewritten copy of the
// comment belongs to another order and is never added, so neither the volume nor the side can be inverted
double DealsOfOrder(const ulong order, ApexAck &ack)
  {
   double vol = 0.0;
   double notional = 0.0;
   bool all_priced = true;
   int n = HistoryDealsTotal();
   for(int i = 0; i < n; i++)
     {
      ulong d = HistoryDealGetTicket(i);
      if(d == 0 || (ulong)HistoryDealGetInteger(d, DEAL_ORDER) != order)
         continue;
      ENUM_DEAL_TYPE t = (ENUM_DEAL_TYPE)HistoryDealGetInteger(d, DEAL_TYPE);
      if(t != DEAL_TYPE_BUY && t != DEAL_TYPE_SELL)
         continue;
      double deal_vol = HistoryDealGetDouble(d, DEAL_VOLUME);
      double deal_px = HistoryDealGetDouble(d, DEAL_PRICE);
      if(MathIsValidNumber(deal_vol) && deal_vol > 0.0)
        {
         vol += deal_vol;
         if(MathIsValidNumber(deal_px) && deal_px > 0.0)
            notional += deal_vol * deal_px;
         else
            all_priced = false;
        }
      ack.deal = d;
      ack.position_ticket = (ulong)HistoryDealGetInteger(d, DEAL_POSITION_ID);
      ack.symbol = HistoryDealGetString(d, DEAL_SYMBOL);
      ack.side = t == DEAL_TYPE_BUY ? "BUY" : "SELL";
     }
   if(vol > 0.0 && notional > 0.0 && all_priced)
      ack.price = notional / vol;
   else
      ack.price = 0.0;
   return vol;
  }

int FindByComment(const string cmt, ApexAck &ack)
  {
   datetime now = TimeTradeServer();
   if(now <= 0)
      now = TimeCurrent();
   if(now <= 0)
      return -1;                                     // no server clock: nothing can be proven, fail closed
   bool history_ok = HistorySelect(now - APEX_HISTORY_LOOKBACK_SEC, now + 86400);
   if(history_ok)
     {
      ulong o = HistoryOrderByComment(cmt);
      ulong order = o > 0 ? o : EarliestDealOrderByComment(cmt);
      if(order > 0)
        {
         ack.order = order;
         ack.deal = 0;
         double filled = DealsOfOrder(order, ack);
         double initial = 0.0;
         ENUM_ORDER_STATE st = ORDER_STATE_FILLED;
         if(o > 0)
           {
            st = (ENUM_ORDER_STATE)HistoryOrderGetInteger(o, ORDER_STATE);
            initial = HistoryOrderGetDouble(o, ORDER_VOLUME_INITIAL);
            double by_order = initial - HistoryOrderGetDouble(o, ORDER_VOLUME_CURRENT);
            if(filled <= 0.0 && MathIsValidNumber(by_order) && by_order > 0.0)
               filled = by_order;                    // the deals have not synced yet: the order says what traded
            if(ack.symbol == "")
               ack.symbol = HistoryOrderGetString(o, ORDER_SYMBOL);
            ENUM_ORDER_TYPE ot = (ENUM_ORDER_TYPE)HistoryOrderGetInteger(o, ORDER_TYPE);
            if(ot == ORDER_TYPE_BUY || ot == ORDER_TYPE_SELL)
               ack.side = ot == ORDER_TYPE_BUY ? "BUY" : "SELL";
           }
         ack.price_digits = SymbolDigits(ack.symbol);
         ack.reason = R_ALREADY_EXECUTED;
         if(filled > 0.0)
           {
            // an IOC remainder cancelled after a partial fill is still a fill: never "cancelled" with nothing filled
            bool full = o == 0 || initial <= 0.0 || filled >= initial - 1e-9;
            ack.volume_filled = filled;
            ack.status = full ? "filled" : "partially_filled";
            ack.retcode = full ? TRADE_RETCODE_DONE : TRADE_RETCODE_DONE_PARTIAL;
            return 1;
           }
         ack.retcode = 0;
         if(st == ORDER_STATE_FILLED || st == ORDER_STATE_PARTIAL)
            ack.status = "unknown";                  // it traded but nothing says how much yet: never read as dead
         else
            if(st == ORDER_STATE_CANCELED)
               ack.status = "cancelled";
            else
               if(st == ORDER_STATE_REJECTED)
                  ack.status = "rejected";
               else
                  if(st == ORDER_STATE_EXPIRED)
                     ack.status = "expired";
                  else
                     ack.status = "placed";
         return 1;
        }
     }
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || !CommentMatches(PositionGetString(POSITION_COMMENT), cmt))
         continue;
      ack.position_ticket = t;
      ack.volume_filled = PositionGetDouble(POSITION_VOLUME);
      ack.price = PositionGetDouble(POSITION_PRICE_OPEN);
      ack.symbol = PositionGetString(POSITION_SYMBOL);
      ack.price_digits = SymbolDigits(ack.symbol);
      ack.side = (ENUM_POSITION_TYPE)PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? "BUY" : "SELL";
      ack.retcode = TRADE_RETCODE_DONE;
      ack.status = "filled";
      ack.reason = R_ALREADY_EXECUTED;
      return 1;
     }
   for(int i = OrdersTotal() - 1; i >= 0; i--)
     {
      ulong t = OrderGetTicket(i);
      if(t == 0 || !CommentMatches(OrderGetString(ORDER_COMMENT), cmt))
         continue;
      ack.order = t;
      ack.symbol = OrderGetString(ORDER_SYMBOL);
      ack.retcode = TRADE_RETCODE_PLACED;
      ack.status = "placed";
      ack.reason = R_ALREADY_EXECUTED;
      return 1;
     }
   if(!history_ok)
      return -1;
   return 0;
  }

//+------------------------------------------------------------------+
//| Command envelope: digest first, then a strict positional parse    |
//+------------------------------------------------------------------+
void CommandInit(ApexCommand &c)
  {
   c.schema = "";
   c.cloid = "";
   c.comment = "";
   c.magic = 0;
   c.action = "";
   c.symbol = "";
   c.side = "";
   c.volume_text = "";
   c.has_sl = false;
   c.sl_text = "";
   c.has_tp = false;
   c.tp_text = "";
   c.has_ticket = false;
   c.position_ticket = 0;
   c.reduce_only = false;
   c.deviation_points = 0;
   c.created_ms = 0;
   c.has_expiry = false;
   c.expires_ms = 0;
  }

bool ExpectLit(const string s, int &pos, const string lit)
  {
   int n = StringLen(lit);
   if(StringSubstr(s, pos, n) != lit)
      return false;
   pos += n;
   return true;
  }

bool ExpectKey(const string s, int &pos, const string key, const bool first)
  {
   if(!first && !ExpectLit(s, pos, ","))
      return false;
   return ExpectLit(s, pos, "\"" + key + "\":");
  }

// a JSON string with no escapes at all: printable ASCII only, 1..max_len characters
bool ReadStr(const string s, int &pos, string &out, const int max_len)
  {
   int len = StringLen(s);
   if(pos >= len || StringGetCharacter(s, pos) != '"')
      return false;
   int start = pos + 1;
   int i = start;
   while(i < len)
     {
      ushort c = StringGetCharacter(s, i);
      if(c == '"')
         break;
      if(c == '\\' || c < 0x20 || c > 0x7E)
         return false;
      i++;
     }
   if(i >= len)
      return false;
   int n = i - start;
   if(n < 1 || n > max_len)
      return false;
   out = StringSubstr(s, start, n);
   pos = i + 1;
   return true;
  }

bool ReadNull(const string s, int &pos)
  {
   return ExpectLit(s, pos, "null");
  }

bool ReadBool(const string s, int &pos, bool &out)
  {
   if(ExpectLit(s, pos, "true"))
     {
      out = true;
      return true;
     }
   if(ExpectLit(s, pos, "false"))
     {
      out = false;
      return true;
     }
   return false;
  }

// a JSON integer that fits a signed 64-bit long: optional "-", no leading zero, at most 19 digits
bool ReadLong(const string s, int &pos, long &out)
  {
   int len = StringLen(s);
   int start = pos;
   int i = pos;
   if(i < len && StringGetCharacter(s, i) == '-')
      i++;
   int ds = i;
   while(i < len)
     {
      ushort c = StringGetCharacter(s, i);
      if(c < '0' || c > '9')
         break;
      i++;
     }
   int nd = i - ds;
   if(nd < 1 || nd > 19)
      return false;
   if(nd > 1 && StringGetCharacter(s, ds) == '0')
      return false;
   string digits = StringSubstr(s, ds, nd);
   if(nd == 19 && StringCompare(digits, "9223372036854775807") > 0)
      return false;
   out = StringToInteger(StringSubstr(s, start, i - start));
   pos = i;
   return true;
  }

// the transport's key order (build_mt5_command): any other order, key, type or trailing byte is refused
string ParseCommand(const string s, const string stem, ApexCommand &c)
  {
   int pos = 0;
   if(!ExpectLit(s, pos, "{"))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "schema", true) || !ReadStr(s, pos, c.schema, 64))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "cloid", false) || !ReadStr(s, pos, c.cloid, APEX_CLOID_MAX))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "comment", false) || !ReadStr(s, pos, c.comment, APEX_COMMENT_MAX))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "magic", false) || !ReadLong(s, pos, c.magic))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "action", false) || !ReadStr(s, pos, c.action, 16))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "symbol", false) || !ReadStr(s, pos, c.symbol, APEX_SYMBOL_MAX))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "side", false) || !ReadStr(s, pos, c.side, 4))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "volume", false) || !ReadStr(s, pos, c.volume_text, APEX_DECIMAL_MAX))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "sl", false))
      return R_BAD_COMMAND_JSON;
   c.has_sl = !ReadNull(s, pos);
   if(c.has_sl && !ReadStr(s, pos, c.sl_text, APEX_DECIMAL_MAX))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "tp", false))
      return R_BAD_COMMAND_JSON;
   c.has_tp = !ReadNull(s, pos);
   if(c.has_tp && !ReadStr(s, pos, c.tp_text, APEX_DECIMAL_MAX))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "position_ticket", false))
      return R_BAD_COMMAND_JSON;
   c.has_ticket = !ReadNull(s, pos);
   if(c.has_ticket && !ReadLong(s, pos, c.position_ticket))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "reduce_only", false) || !ReadBool(s, pos, c.reduce_only))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "deviation_points", false) || !ReadLong(s, pos, c.deviation_points))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "created_ms", false) || !ReadLong(s, pos, c.created_ms))
      return R_BAD_COMMAND_JSON;
   if(!ExpectKey(s, pos, "expires_ms", false))
      return R_BAD_COMMAND_JSON;
   c.has_expiry = !ReadNull(s, pos);
   if(c.has_expiry && !ReadLong(s, pos, c.expires_ms))
      return R_BAD_COMMAND_JSON;
   if(!ExpectLit(s, pos, "}") || pos != StringLen(s))
      return R_BAD_COMMAND_JSON;
//--- field rules (the same ones build_mt5_command enforces before it writes)
   if(c.schema != APEX_CMD_SCHEMA)
      return R_BAD_COMMAND_SCHEMA;
   if(c.action != "DEAL")
      return R_ACTION_UNSUPPORTED;
   if(!ValidCloid(c.cloid) || !ValidComment(c.comment) || !ValidSymbolName(c.symbol))
      return R_BAD_COMMAND_FIELD;
   if(c.side != "BUY" && c.side != "SELL")
      return R_BAD_COMMAND_FIELD;
   if(c.magic < 0 || !PositiveDecimal(c.volume_text))
      return R_BAD_COMMAND_FIELD;
   if((c.has_sl && !PositiveDecimal(c.sl_text)) || (c.has_tp && !PositiveDecimal(c.tp_text)))
      return R_BAD_COMMAND_FIELD;
   if(c.has_ticket && c.position_ticket <= 0)
      return R_BAD_COMMAND_FIELD;
   if(c.deviation_points < 0 || c.deviation_points > APEX_MAX_DEVIATION)
      return R_BAD_COMMAND_FIELD;
   if(c.created_ms <= 0 || (c.has_expiry && c.expires_ms <= 0))
      return R_BAD_COMMAND_FIELD;
   if(c.comment != stem)
      return R_COMMENT_FILENAME_MISMATCH;
   if(c.comment != CommentForCloid(c.cloid))
      return R_COMMENT_CLOID_MISMATCH;
   if(c.reduce_only && (c.has_sl || c.has_tp))
      return R_REDUCE_TAKES_NO_SL_TP;
   if(!c.reduce_only && c.has_ticket)
      return R_OPENING_TAKES_NO_TICKET;
   return "";
  }

// SHA-256 over the bytes read (the ,"digest":"..." suffix replaced by "}"), then the parse of those same bytes
string VerifyAndParse(uchar &raw[], const int n, const string stem, ApexCommand &c)
  {
   for(int i = 0; i < n; i++)
      if(raw[i] < 0x20 || raw[i] > 0x7E)
         return R_BAD_COMMAND_JSON;
   if(n <= APEX_DIGEST_SUFFIX_LEN + 2)
      return R_BAD_COMMAND_JSON;
   int cut = n - APEX_DIGEST_SUFFIX_LEN;
   string tail = CharArrayToString(raw, cut, APEX_DIGEST_SUFFIX_LEN, CP_UTF8);
   if(StringSubstr(tail, 0, 11) != APEX_DIGEST_PREFIX || StringSubstr(tail, 75, 2) != "\"}")
      return R_BAD_COMMAND_JSON;
   string claimed = StringSubstr(tail, 11, 64);
   if(!IsLowerHex(claimed, 64))
      return R_BAD_COMMAND_JSON;
   uchar body[];
   ArrayResize(body, cut + 1);
   ArrayCopy(body, raw, 0, 0, cut);
   body[cut] = (uchar)'}';
   string actual = Sha256Hex(body);
   if(actual == "" || actual != claimed)
      return R_SHA256_MISMATCH;
   return ParseCommand(CharArrayToString(body, 0, cut + 1, CP_UTF8), stem, c);
  }

// openings must carry an unexpired expiry; a reduction carries none (never expires) unless it set one itself
string TimeRefusal(const ApexCommand &c)
  {
   long now_floor = NowMsFloor();
   long now_ceil = NowMsCeil();
   if(c.reduce_only)
     {
      if(c.has_expiry && now_ceil > c.expires_ms)
         return R_COMMAND_EXPIRED;
      return "";
     }
   if(!c.has_expiry)
      return R_COMMAND_EXPIRY_MISSING;
   if(c.expires_ms <= c.created_ms || c.expires_ms - c.created_ms > APEX_MAX_TTL_MS)
      return R_COMMAND_TTL_INVALID;
   if(c.created_ms > now_floor + APEX_CLOCK_SLACK_MS)
      return R_COMMAND_CLOCK_SKEW;
   if(now_ceil > c.expires_ms)
      return R_COMMAND_EXPIRED;
   return "";
  }

//+------------------------------------------------------------------+
//| Ack + journal                                                     |
//+------------------------------------------------------------------+
void AckInit(ApexAck &a, const string comment)
  {
   a.comment = comment;
   a.cloid = "";
   a.retcode = 0;
   a.status = "rejected";
   a.reason = "";
   a.volume_filled = 0.0;
   a.order = 0;
   a.deal = 0;
   a.position_ticket = 0;
   a.price = 0.0;
   a.price_digits = 8;
   a.symbol = "";
   a.side = "";
   a.reduce_only = -1;
   a.idempotent = false;
   a.sent = false;
   a.needs_reconcile = false;
  }

string PriceText(const double price, const int digits)
  {
   return digits > 0 ? DoubleToString(price, digits) : DecText(price);
  }

string AckJson(const ApexAck &a)
  {
   string j = "{";
   j += KV("schema", Q(APEX_ACK_SCHEMA));
   j += "," + KV("comment", Q(a.comment));
   j += "," + KV("cloid", a.cloid == "" ? "null" : Q(a.cloid));
   j += "," + KV("retcode", IntegerToString(a.retcode));
   j += "," + KV("status", Q(a.status));
   j += "," + KV("reason", Q(a.reason));
   j += "," + KV("volume_filled", Q(DecText(a.volume_filled)));
   j += "," + KV("order", JTicket(a.order));
   j += "," + KV("deal", JTicket(a.deal));
   j += "," + KV("position_ticket", JTicket(a.position_ticket));
   j += "," + KV("price", (MathIsValidNumber(a.price) && a.price > 0.0) ? Q(PriceText(a.price, a.price_digits)) : "null");
   j += "," + KV("symbol", a.symbol == "" ? "null" : Q(a.symbol));
   j += "," + KV("side", a.side == "" ? "null" : Q(a.side));
   j += "," + KV("reduce_only", a.reduce_only < 0 ? "null" : JBool(a.reduce_only == 1));
   j += "," + KV("idempotent", JBool(a.idempotent));
   j += "," + KV("ts_ms", IntegerToString(NowMsFloor()));
   j += "}";
   return j;
  }

// journal\<comment>.json is the permanent "handed to OrderSend" marker; journal\pending\<comment>.json exists only while the
// comment is still being reconciled (SENDING / RECONCILE) and is removed on FINAL / ABANDONED, so ReconcilePass scans only
// live markers. cloid and reduce_only ride along so a reconciled ack keeps them.
bool WriteJournal(const string comment, const string phase, const long ts_ms, const string cloid, const int reduce_only)
  {
   string j = "{" + KV("schema", Q(APEX_JOURNAL_SCHEMA)) + "," + KV("comment", Q(comment)) + "," + KV("phase", Q(phase))
              + "," + KV("ts_ms", IntegerToString(ts_ms)) + "," + KV("cloid", cloid == "" ? "null" : Q(cloid))
              + "," + KV("reduce_only", reduce_only < 0 ? "null" : JBool(reduce_only == 1)) + "}";
   if(!WriteAtomic(g_journal + "\\" + comment + ".json", j))
      return false;
   string pending = g_pending + "\\" + comment + ".json";
   if(phase == "SENDING" || phase == "RECONCILE")
     {
      if(!WriteAtomic(pending, j))
         WarnThrottled("reconcile marker could not be written");
     }
   else
      FileDelete(pending, FILE_COMMON);
   return true;
  }

string JournalCloid(const string text)
  {
   string key = "\"cloid\":";
   int p = StringFind(text, key);
   if(p < 0)
      return "";
   int pos = p + StringLen(key);
   string v = "";
   if(!ReadStr(text, pos, v, APEX_CLOID_MAX) || !ValidCloid(v))
      return "";
   return v;
  }

int JournalReduceOnly(const string text)
  {
   if(StringFind(text, "\"reduce_only\":true") >= 0)
      return 1;
   if(StringFind(text, "\"reduce_only\":false") >= 0)
      return 0;
   return -1;
  }

long JournalTs(const string text)
  {
   string key = "\"ts_ms\":";
   int p = StringFind(text, key);
   if(p < 0)
      return 0;
   int pos = p + StringLen(key);
   long v = 0;
   if(!ReadLong(text, pos, v))
      return 0;
   return v;
  }

// the ack is durable in outbox/ BEFORE the inbox command is removed; the journal then records the phase
bool FinishCommand(const string comment, ApexAck &ack, const string journal_phase)
  {
   if(!WriteAtomic(g_outbox + "\\" + comment + ".json", AckJson(ack)))
     {
      WarnThrottled("outbox ack could not be written; the command stays in the inbox");
      return false;
     }
   if(journal_phase != "")
      WriteJournal(comment, journal_phase, NowMsFloor(), ack.cloid, ack.reduce_only);
   FileDelete(g_inbox + "\\" + comment + ".json", FILE_COMMON);
   return true;
  }

void Refuse(const string comment, ApexAck &ack, const string why)
  {
   ack.status = "rejected";
   ack.reason = why;
   ack.retcode = 0;
   FinishCommand(comment, ack, "");
   PrintFormat("APEX bridge: %s refused %s", comment, why);
  }

// still open to the venue: no definite answer, a resting order, or a fill without its deal ticket / price yet
bool NeedsReconcile(const ApexAck &ack)
  {
   return ack.needs_reconcile || ack.status == "unknown" || ack.status == "placed"
          || ((ack.status == "filled" || ack.status == "partially_filled") && ack.deal == 0);
  }

string JournalPhaseFor(const ApexAck &ack)
  {
   if(!ack.sent)
      return "";
   return NeedsReconcile(ack) ? "RECONCILE" : "FINAL";
  }

//+------------------------------------------------------------------+
//| OrderSend: journal marker first, then one send, then the result   |
//+------------------------------------------------------------------+
bool RetcodeAmbiguous(const uint rc)
  {
   return rc == 0 || rc == TRADE_RETCODE_TIMEOUT || rc == TRADE_RETCODE_CONNECTION || rc == TRADE_RETCODE_ERROR
          || rc == TRADE_RETCODE_LOCKED;
  }

// a DONE answer without its deal ticket or price (some ECN servers): read the order's deals; on netting the position
// ticket comes from the symbol's position. false = still incomplete, the ack stays under reconcile
bool FillFromOrderDeals(const ulong order, const ApexCommand &c, ApexAck &ack)
  {
   datetime now = TimeTradeServer();
   if(now <= 0)
      now = TimeCurrent();
   bool found = false;
   if(order > 0 && now > 0 && HistorySelect(now - 86400, now + 86400))
     {
      ulong before = ack.deal;
      ack.deal = 0;
      double vol = DealsOfOrder(order, ack);
      found = vol > 0.0 && ack.deal > 0;
      if(found && ack.volume_filled <= 0.0)
         ack.volume_filled = vol;
      if(!found)
         ack.deal = before;
     }
   if(ack.position_ticket == 0 && (ENUM_ACCOUNT_MARGIN_MODE)AccountInfoInteger(ACCOUNT_MARGIN_MODE) != ACCOUNT_MARGIN_MODE_RETAIL_HEDGING
      && PositionSelect(c.symbol))
      ack.position_ticket = (ulong)PositionGetInteger(POSITION_TICKET);
   return found && MathIsValidNumber(ack.price) && ack.price > 0.0;
  }

ulong PositionOfDeal(const ulong deal, const ulong fallback)
  {
   if(deal > 0 && HistoryDealSelect(deal))
     {
      long p = HistoryDealGetInteger(deal, DEAL_POSITION_ID);
      if(p > 0)
         return (ulong)p;
     }
   return fallback;
  }

void SendDeal(const ApexCommand &c, MqlTradeRequest &req, ApexAck &ack, const ulong fallback_position)
  {
   if(!WriteJournal(c.comment, "SENDING", NowMsFloor(), c.cloid, c.reduce_only ? 1 : 0))
     {
      if(!c.reduce_only)
        {
         ack.status = "rejected";
         ack.reason = R_JOURNAL_WRITE_FAILED;
         ack.retcode = 0;
         return;                                     // an opening never goes without its marker
        }
      WarnThrottled("journal marker could not be written; the reduction goes anyway");
     }
   ack.sent = true;
   MqlTradeResult res;
   ZeroMemory(res);
   if(!OrderSend(req, res))
      PrintFormat("APEX bridge: %s OrderSend retcode %u", c.comment, res.retcode);
   ack.retcode = (long)res.retcode;
   ack.order = res.order;
   ack.deal = res.deal;
   ack.price_digits = (int)SymbolInfoInteger(c.symbol, SYMBOL_DIGITS);
   if(res.retcode == TRADE_RETCODE_DONE || res.retcode == TRADE_RETCODE_DONE_PARTIAL)
     {
      ack.status = res.retcode == TRADE_RETCODE_DONE ? "filled" : "partially_filled";
      ack.reason = R_OK;
      ack.volume_filled = res.volume;
      ack.price = res.price;
      ack.position_ticket = PositionOfDeal(res.deal, fallback_position > 0 ? fallback_position : res.order);
      if(res.deal == 0 || !MathIsValidNumber(res.price) || res.price <= 0.0)
         ack.needs_reconcile = !FillFromOrderDeals(res.order, c, ack);   // complete it from the order's deals, or keep looking
      return;
     }
   if(res.retcode == TRADE_RETCODE_PLACED)
     {
      ack.status = "placed";
      ack.reason = R_OK;
      return;
     }
   if(RetcodeAmbiguous(res.retcode))
     {
      // no definite answer: look before deciding, and never call "rejected" what may have filled
      if(FindByComment(c.comment, ack) == 1)
         return;
      ack.status = "unknown";
      ack.reason = R_ORDER_SEND_UNKNOWN;
      return;
     }
   ack.status = "rejected";
   ack.reason = R_ORDER_SEND_REJECTED;
  }

//+------------------------------------------------------------------+
//| Openings: every gate fails closed                                 |
//+------------------------------------------------------------------+
string OpeningRefusal(const ApexCommand &c, double &vol, double &sl, double &tp, double &bid, double &ask)
  {
   if(!g_inputs_ok)
      return R_INPUTS_INVALID;
   if(!InpLiveArmed)
      return R_EA_DISARMED;
   if(g_halt || HaltPresent())
      return R_GLOBAL_HALT;
   ENUM_ACCOUNT_TRADE_MODE tm = (ENUM_ACCOUNT_TRADE_MODE)AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(tm == ACCOUNT_TRADE_MODE_CONTEST)
      return R_ACCOUNT_CONTEST_REFUSED;                // always, whatever the inputs say
   if(tm != ACCOUNT_TRADE_MODE_REAL && tm != ACCOUNT_TRADE_MODE_DEMO)
      return R_ACCOUNT_TRADE_MODE_UNKNOWN;             // a mode this EA does not know is never assumed to be safe
   if(InpRequireRealAccount && tm != ACCOUNT_TRADE_MODE_REAL)
      return R_ACCOUNT_NOT_REAL;
   ENUM_ACCOUNT_MARGIN_MODE mm = (ENUM_ACCOUNT_MARGIN_MODE)AccountInfoInteger(ACCOUNT_MARGIN_MODE);
   if(mm != ACCOUNT_MARGIN_MODE_RETAIL_HEDGING && mm != ACCOUNT_MARGIN_MODE_RETAIL_NETTING)
      return R_MARGIN_MODE_UNSUPPORTED;
   if(!TradingAllowed())
      return R_TRADING_NOT_ALLOWED;
   if(!SymbolAllowed(c.symbol))
      return R_SYMBOL_NOT_ALLOWED;
   if(!SymbolSelect(c.symbol, true))
      return R_SYMBOL_UNAVAILABLE;
   bool buy = c.side == "BUY";
   ENUM_SYMBOL_TRADE_MODE sm = (ENUM_SYMBOL_TRADE_MODE)SymbolInfoInteger(c.symbol, SYMBOL_TRADE_MODE);
   if(!(sm == SYMBOL_TRADE_MODE_FULL || (buy && sm == SYMBOL_TRADE_MODE_LONGONLY) || (!buy && sm == SYMBOL_TRADE_MODE_SHORTONLY)))
      return R_SYMBOL_TRADE_DISABLED;
   MqlTick tick;
   if(!SymbolInfoTick(c.symbol, tick))
      return R_QUOTE_INVALID;
   bid = tick.bid;
   ask = tick.ask;
   double point = SymbolInfoDouble(c.symbol, SYMBOL_POINT);
   int digits = (int)SymbolInfoInteger(c.symbol, SYMBOL_DIGITS);
   if(!MathIsValidNumber(bid) || !MathIsValidNumber(ask) || !MathIsValidNumber(point) || bid <= 0.0 || ask < bid || point <= 0.0)
      return R_QUOTE_INVALID;
   double spread_points = (ask - bid) / point;
   if(spread_points > InpMaxSpreadPoints + 1e-9)
      return R_SPREAD_TOO_WIDE;
   if(AccountInfoString(ACCOUNT_CURRENCY) != "USD")
      return R_ACCOUNT_CURRENCY_NOT_USD;               // the day-loss cap is in USD: any other currency fails closed
   double pnl = 0.0;
   if(!DailyPnl(pnl))
      return R_DAILY_PNL_UNAVAILABLE;
   if(pnl <= -InpMaxDailyLossUsd)
      return R_DAILY_LOSS_LIMIT;
//--- lots: on the live step, at least the broker minimum, at most the micro-canary cap and the broker maximum
   double step = SymbolInfoDouble(c.symbol, SYMBOL_VOLUME_STEP);
   double vmin = SymbolInfoDouble(c.symbol, SYMBOL_VOLUME_MIN);
   double vmax = SymbolInfoDouble(c.symbol, SYMBOL_VOLUME_MAX);
   if(!MathIsValidNumber(step) || !MathIsValidNumber(vmin) || !MathIsValidNumber(vmax) || step <= 0.0 || vmin <= 0.0 || vmax <= 0.0)
      return R_SYMBOL_UNAVAILABLE;
   if(DecimalPlaces(c.volume_text) > StepDigits(step))
      return R_VOLUME_OFF_STEP;                        // "0.0100000001" is not on a 0.01 grid, whatever OnStep's tolerance says
   vol = StringToDouble(c.volume_text);
   if(!OnStep(vol, step))
      return R_VOLUME_OFF_STEP;
   if(vol < vmin - step * 1e-6)
      return R_BELOW_MIN_LOT;
   if(vol > InpMaxLotPerOrder + 1e-9)
      return R_ABOVE_MAX_LOT_PER_ORDER;
   if(vol > vmax + 1e-9)
      return R_ABOVE_BROKER_MAX_LOT;
   vol = NormalizeDouble(vol, StepDigits(step));
//--- mandatory protective stop loss, beyond the price the position closes at and the broker's stops level
   double tick_size = SymbolInfoDouble(c.symbol, SYMBOL_TRADE_TICK_SIZE);
   double min_dist = (double)SymbolInfoInteger(c.symbol, SYMBOL_TRADE_STOPS_LEVEL) * point;
   double half = point * 0.5;
   if(!c.has_sl)
      return R_STOP_LOSS_MISSING;
   if(DecimalPlaces(c.sl_text) > digits)
      return R_STOP_LOSS_OFF_POINT;
   sl = NormalizeDouble(StringToDouble(c.sl_text), digits);
   if(sl <= 0.0)
      return R_STOP_LOSS_MISSING;
   if(tick_size > point * 1.5 && !OnStep(sl, tick_size))
      return R_STOP_LOSS_OFF_POINT;
   if(buy)
     {
      if(!(sl < bid - half))
         return R_STOP_LOSS_WRONG_SIDE;
      if(bid - sl < min_dist - half)
         return R_STOP_LOSS_INSIDE_STOPS_LEVEL;
     }
   else
     {
      if(!(sl > ask + half))
         return R_STOP_LOSS_WRONG_SIDE;
      if(sl - ask < min_dist - half)
         return R_STOP_LOSS_INSIDE_STOPS_LEVEL;
     }
   tp = 0.0;
   if(c.has_tp)
     {
      if(DecimalPlaces(c.tp_text) > digits)
         return R_TAKE_PROFIT_OFF_POINT;
      tp = NormalizeDouble(StringToDouble(c.tp_text), digits);
      if(tick_size > point * 1.5 && !OnStep(tp, tick_size))
         return R_TAKE_PROFIT_OFF_POINT;
      if(buy)
        {
         if(!(tp > ask + half))
            return R_TAKE_PROFIT_WRONG_SIDE;
         if(tp - bid < min_dist - half)
            return R_TAKE_PROFIT_INSIDE_STOPS_LEVEL;
        }
      else
        {
         if(!(tp < bid - half))
            return R_TAKE_PROFIT_WRONG_SIDE;
         if(ask - tp < min_dist - half)
            return R_TAKE_PROFIT_INSIDE_STOPS_LEVEL;
        }
     }
   return "";
  }

void ExecuteOpen(const ApexCommand &c, ApexAck &ack)
  {
   double vol = 0.0, sl = 0.0, tp = 0.0, bid = 0.0, ask = 0.0;
   string why = OpeningRefusal(c, vol, sl, tp, bid, ask);
   if(why != "")
     {
      ack.status = "rejected";
      ack.reason = why;
      ack.retcode = 0;
      return;
     }
   bool buy = c.side == "BUY";
   long dev = c.deviation_points < (long)InpDeviationPoints ? c.deviation_points : (long)InpDeviationPoints;
   MqlTradeRequest req;
   ZeroMemory(req);
   req.action = TRADE_ACTION_DEAL;
   req.symbol = c.symbol;
   req.volume = vol;
   req.type = buy ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   req.price = buy ? ask : bid;
   req.sl = sl;
   req.tp = tp;
   req.deviation = (ulong)dev;
   req.magic = InpMagicNumber;
   req.comment = c.comment;
   req.type_filling = FillingFor(c.symbol, false);
   req.type_time = ORDER_TIME_GTC;
   MqlTradeCheckResult chk;
   ZeroMemory(chk);
   if(!OrderCheck(req, chk))
     {
      ack.status = "rejected";
      ack.reason = R_ORDER_CHECK_FAILED;
      ack.retcode = (long)chk.retcode;
      return;
     }
   SendDeal(c, req, ack, 0);
  }

//+------------------------------------------------------------------+
//| Reductions: never open, never flip, never blocked by the opening  |
//| gates. Hedging closes the named ticket; netting closes against    |
//| the symbol's one net position. Volume is clamped to the position. |
//+------------------------------------------------------------------+
string ReduceTarget(const ApexCommand &c, const ENUM_ACCOUNT_MARGIN_MODE mm, ulong &ticket, double &pos_vol)
  {
   ticket = 0;
   pos_vol = 0.0;
   bool hedging = mm == ACCOUNT_MARGIN_MODE_RETAIL_HEDGING;
   if(hedging)
     {
      // hedging: only the named ticket on this symbol, closed from the opposite side
      if(!c.has_ticket || !PositionSelectByTicket((ulong)c.position_ticket))
         return R_REDUCE_ONLY_POSITION_NOT_FOUND;
      if(PositionGetString(POSITION_SYMBOL) != c.symbol)
         return R_REDUCE_ONLY_POSITION_NOT_FOUND;
      ticket = (ulong)c.position_ticket;
     }
   else
      if(mm == ACCOUNT_MARGIN_MODE_RETAIL_NETTING || mm == ACCOUNT_MARGIN_MODE_EXCHANGE)
        {
         // netting: one net position per symbol; flat means any deal would OPEN a position
         if(!PositionSelect(c.symbol))
            return R_REDUCE_ONLY_WOULD_OPEN_OR_FLIP;
         ticket = (ulong)PositionGetInteger(POSITION_TICKET);
         if(c.has_ticket && (ulong)c.position_ticket != ticket)
            return R_REDUCE_ONLY_POSITION_NOT_FOUND;
        }
      else
         return R_MARGIN_MODE_UNSUPPORTED;          // unknown semantics: a deal cannot be proven reduce-only
   ENUM_POSITION_TYPE pt = (ENUM_POSITION_TYPE)PositionGetInteger(POSITION_TYPE);
   pos_vol = PositionGetDouble(POSITION_VOLUME);
   bool closes = (pt == POSITION_TYPE_BUY && c.side == "SELL") || (pt == POSITION_TYPE_SELL && c.side == "BUY");
   if(!closes)
      return hedging ? R_REDUCE_ONLY_WRONG_SIDE : R_REDUCE_ONLY_WOULD_OPEN_OR_FLIP;
   if(pos_vol <= 0.0)
      return hedging ? R_REDUCE_ONLY_POSITION_NOT_FOUND : R_REDUCE_ONLY_WOULD_OPEN_OR_FLIP;
   return "";
  }

void ExecuteReduce(const ApexCommand &c, ApexAck &ack)
  {
   if(!SymbolSelect(c.symbol, true))
     {
      ack.status = "rejected";
      ack.reason = R_SYMBOL_UNAVAILABLE;
      return;
     }
   ENUM_ACCOUNT_MARGIN_MODE mm = (ENUM_ACCOUNT_MARGIN_MODE)AccountInfoInteger(ACCOUNT_MARGIN_MODE);
   ulong ticket = 0;
   double pos_vol = 0.0;
   string why = ReduceTarget(c, mm, ticket, pos_vol);
   if(why != "")
     {
      ack.status = "rejected";
      ack.reason = why;
      return;
     }
   double step = SymbolInfoDouble(c.symbol, SYMBOL_VOLUME_STEP);
   double vmax = SymbolInfoDouble(c.symbol, SYMBOL_VOLUME_MAX);
   if(step <= 0.0 || !MathIsValidNumber(step))
     {
      ack.status = "rejected";
      ack.reason = R_SYMBOL_UNAVAILABLE;
      return;
     }
   double want = StringToDouble(c.volume_text);
   double vol = MathMin(want, PositionGetDouble(POSITION_VOLUME));   // never more than the position: cannot open or flip
   if(vmax > 0.0 && MathIsValidNumber(vmax))
      vol = MathMin(vol, vmax);
   vol = FloorToStep(vol, step);
   if(vol <= 0.0)
     {
      ack.status = "rejected";
      ack.reason = R_REDUCE_ONLY_NOTHING_TO_REDUCE;
      return;
     }
//--- re-read the position immediately before the send: it may have been closed by its stop since
   why = ReduceTarget(c, mm, ticket, pos_vol);
   if(why != "")
     {
      ack.status = "rejected";
      ack.reason = why;
      return;
     }
   if(vol > pos_vol + 1e-9)
      vol = FloorToStep(pos_vol, step);
   if(vol <= 0.0)
     {
      ack.status = "rejected";
      ack.reason = R_REDUCE_ONLY_NOTHING_TO_REDUCE;
      return;
     }
   bool buy = c.side == "BUY";
   MqlTick tick;
   double price = 0.0;
   if(SymbolInfoTick(c.symbol, tick))
      price = buy ? tick.ask : tick.bid;
   long dev = c.deviation_points > (long)InpDeviationPoints ? c.deviation_points : (long)InpDeviationPoints;
   MqlTradeRequest req;
   ZeroMemory(req);
   req.action = TRADE_ACTION_DEAL;
   req.position = ticket;                                 // the server refuses a close of a position that is gone
   req.symbol = c.symbol;
   req.volume = vol;
   req.type = buy ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   req.price = price;
   req.deviation = (ulong)dev;
   req.magic = InpMagicNumber;
   req.comment = c.comment;
   req.type_filling = FillingFor(c.symbol, true);
   req.type_time = ORDER_TIME_GTC;
   SendDeal(c, req, ack, ticket);
  }

//+------------------------------------------------------------------+
//| One inbox command. true = handled (acked, refused, quarantined or |
//| dropped); false = only skipped for now (unreadable this tick), so |
//| it does not use up the tick's budget.                             |
//+------------------------------------------------------------------+
bool ProcessCommandFile(const string name)
  {
   int n = StringLen(name);
   string ext = n > 5 ? StringSubstr(name, n - 5) : "";
   string ext_lower = ext;
   StringToLower(ext_lower);
   string stem = n > 5 ? StringSubstr(name, 0, n - 5) : "";
   if(ext != ".json" || !ValidComment(stem))
     {
      if(ext_lower == ".json" && ext != ".json")
         WarnThrottled("an inbox file with an upper-case .JSON extension was quarantined");
      Quarantine(name);                              // never read, and never left behind to wedge the inbox
      return true;
     }
   string inbox_path = g_inbox + "\\" + name;
   ApexAck ack;
   AckInit(ack, stem);
//--- (1) an ack already exists: the comment was handled once; drop the inbox copy, act on nothing
   if(FileIsExist(g_outbox + "\\" + name, FILE_COMMON))
     {
      FileDelete(inbox_path, FILE_COMMON);
      return true;
     }
//--- (2) the journal says it was handed to OrderSend (crash before the ack): reconcile, never resend
   if(FileIsExist(g_journal + "\\" + name, FILE_COMMON))
     {
      string jt = ReadText(g_journal + "\\" + name, 1024);
      ack.cloid = JournalCloid(jt);
      ack.reduce_only = JournalReduceOnly(jt);
      if(FindByComment(stem, ack) != 1)
        {
         ack.status = "unknown";
         ack.reason = R_SEND_INTERRUPTED;
         ack.retcode = 0;
        }
      ack.idempotent = true;
      FinishCommand(stem, ack, NeedsReconcile(ack) ? "RECONCILE" : "FINAL");
      return true;
     }
//--- (3) integrity: size, SHA-256, strict parse
   uchar raw[];
   int size = ReadAllBytes(inbox_path, raw, APEX_CMD_MAX_BYTES);
   if(size == -1)
      return false;                                  // not readable this tick: skipped, not handled
   ApexCommand cmd;
   CommandInit(cmd);
   string why = size < 0 ? R_BAD_COMMAND_SIZE : VerifyAndParse(raw, size, stem, cmd);
   if(why != "")
     {
      Refuse(stem, ack, why);
      return true;
     }
   ack.cloid = cmd.cloid;
   ack.symbol = cmd.symbol;
   ack.side = cmd.side;
   ack.reduce_only = cmd.reduce_only ? 1 : 0;
//--- (4) idempotency against the venue BEFORE any OrderSend: history order + its deals, positions, working orders
   int seen = FindByComment(stem, ack);
   if(seen == 1)
     {
      ack.idempotent = true;
      FinishCommand(stem, ack, NeedsReconcile(ack) ? "RECONCILE" : "FINAL");
      return true;
     }
   if(seen < 0 && !cmd.reduce_only)
     {
      Refuse(stem, ack, R_HISTORY_UNAVAILABLE);      // cannot prove it never went: an opening fails closed
      return true;
     }
//--- (5) expiry
   why = TimeRefusal(cmd);
   if(why != "")
     {
      Refuse(stem, ack, why);
      return true;
     }
//--- (6) route
   if(cmd.reduce_only)
      ExecuteReduce(cmd, ack);
   else
      ExecuteOpen(cmd, ack);
   FinishCommand(stem, ack, JournalPhaseFor(ack));
   if(ack.status != "filled")
      PrintFormat("APEX bridge: %s %s %s retcode %I64d", stem, ack.status, ack.reason, ack.retcode);
   return true;
  }

// 1 = says reduce_only, 0 = anything else, -1 = unreadable this tick. A peek for ORDERING only: the digest and every
// rule are checked when the command runs, so a forged "reduce_only":true only gets refused sooner.
int PeekReduceOnly(const string name)
  {
   uchar raw[];
   int size = ReadAllBytes(g_inbox + "\\" + name, raw, APEX_CMD_MAX_BYTES);
   if(size == -1)
      return -1;
   if(size <= 0)
      return 0;
   return StringFind(CharArrayToString(raw, 0, size, CP_UTF8), "\"reduce_only\":true") >= 0 ? 1 : 0;
  }

// every reduction before any opening: reductions are never queued behind a burst of openings, never cut off by the
// listing cap, and no opening runs in a tick that still has a reduction (or an unreadable command) waiting
void ProcessInbox()
  {
   g_inbox_unreadable = 0;
   string name = "";
   long h = FileFindFirst(g_inbox + "\\*.json", name, FILE_COMMON);
   if(h == INVALID_HANDLE)
     {
      g_inbox_pending = 0;
      return;
     }
   string names[];
   int count = 0;
   do
     {
      int len = StringLen(name);
      if(len > 0 && StringGetCharacter(name, len - 1) != '\\')
        {
         ArrayResize(names, count + 1, 256);
         names[count] = name;
         count++;
        }
     }
   while(count < APEX_MAX_INBOX_SCAN && FileFindNext(h, name));
   FileFindClose(h);
   g_inbox_pending = count;
   string reduces[];
   string opens[];
   int nr = 0;
   int no = 0;
   for(int i = 0; i < count; i++)
     {
      if(!InboxNameValid(names[i]))
        {
         ProcessCommandFile(names[i]);               // quarantined, never read
         continue;
        }
      int kind = PeekReduceOnly(names[i]);
      if(kind < 0)
        {
         g_inbox_unreadable++;
         continue;
        }
      if(kind == 1)
        {
         ArrayResize(reduces, nr + 1, 64);
         reduces[nr] = names[i];
         nr++;
        }
      else
        {
         ArrayResize(opens, no + 1, 64);
         opens[no] = names[i];
         no++;
        }
     }
   int reductions_left = nr;
   for(int i = 0; i < nr && i < APEX_MAX_REDUCTIONS_PER_TICK; i++)
      if(ProcessCommandFile(reduces[i]))
         reductions_left--;
   if(reductions_left > 0 || g_inbox_unreadable > 0)
      return;                                        // no opening while a reduction is still waiting
   int done = 0;
   for(int i = 0; i < no && done < APEX_MAX_CMDS_PER_TICK; i++)
      if(ProcessCommandFile(opens[i]))
         done++;                                     // a skipped file does not use up the budget
  }

//+------------------------------------------------------------------+
//| Reconcile: commands sent with no complete answer ("placed",       |
//| "unknown", a fill without its deal, or a crash before the ack)    |
//| are looked up again by comment and their ack upgraded once the    |
//| venue shows them. Only journal\pending\ is scanned (live markers  |
//| only), round robin, so no marker can starve the others.           |
//+------------------------------------------------------------------+
// an ack that needs nothing more from the venue
bool OutboxTerminal(const string text)
  {
   if(StringFind(text, "\"status\":\"rejected\"") >= 0 || StringFind(text, "\"status\":\"cancelled\"") >= 0
      || StringFind(text, "\"status\":\"expired\"") >= 0)
      return true;
   bool fill = StringFind(text, "\"status\":\"filled\"") >= 0 || StringFind(text, "\"status\":\"partially_filled\"") >= 0;
   return fill && StringFind(text, "\"deal\":null") < 0;
  }

void ReconcileOne(const string name, const long now)
  {
   int len = StringLen(name);
   string pending = g_pending + "\\" + name;
   if(!InboxNameValid(name))
     {
      FileDelete(pending, FILE_COMMON);
      return;
     }
   string stem = StringSubstr(name, 0, len - 5);
   if(FileIsExist(g_inbox + "\\" + name, FILE_COMMON))
      return;                                        // ProcessCommandFile step (2) owns it
   string text = ReadText(pending, 1024);
   if(text == "")
      return;                                        // unreadable now: next pass
   long ts = JournalTs(text);
   string cloid = JournalCloid(text);
   int reduce_only = JournalReduceOnly(text);
   if(ts <= 0 || now - ts > APEX_RECONCILE_MAX_AGE_MS)
     {
      WriteJournal(stem, "ABANDONED", ts, cloid, reduce_only);   // retired; its last ack stands
      return;
     }
   string out_path = g_outbox + "\\" + name;
   bool has_out = FileIsExist(out_path, FILE_COMMON);
   if(StringFind(text, "\"phase\":\"SENDING\"") >= 0 && has_out && OutboxTerminal(ReadText(out_path, APEX_CMD_MAX_BYTES)))
     {
      WriteJournal(stem, "FINAL", ts, cloid, reduce_only);       // the ack landed before a crash: retire the marker
      return;
     }
   ApexAck ack;
   AckInit(ack, stem);
   ack.cloid = cloid;
   ack.reduce_only = reduce_only;
   ack.idempotent = true;
   int seen = FindByComment(stem, ack);
   if(seen == 1)
     {
      if((ack.status != "placed" || !has_out) && WriteAtomic(out_path, AckJson(ack)))
         WriteJournal(stem, NeedsReconcile(ack) ? "RECONCILE" : "FINAL", ts, cloid, reduce_only);
      return;
     }
   if(!has_out)
     {
      ack.status = "unknown";
      ack.reason = R_SEND_INTERRUPTED;
      ack.retcode = 0;
      if(WriteAtomic(out_path, AckJson(ack)))
         WriteJournal(stem, "RECONCILE", ts, cloid, reduce_only);
     }
  }

void ReconcilePass()
  {
   long now = NowMsFloor();
   if(now - g_last_reconcile_ms < APEX_RECONCILE_EVERY_MS)
      return;
   g_last_reconcile_ms = now;
   string name = "";
   long h = FileFindFirst(g_pending + "\\*.json", name, FILE_COMMON);
   if(h == INVALID_HANDLE)
      return;
   string names[];
   int count = 0;
   do
     {
      int len = StringLen(name);
      if(len > 0 && StringGetCharacter(name, len - 1) != '\\')
        {
         ArrayResize(names, count + 1, 64);
         names[count] = name;
         count++;
        }
     }
   while(count < APEX_MAX_INBOX_SCAN && FileFindNext(h, name));
   FileFindClose(h);
   if(count == 0)
      return;
   int start = (int)(g_reconcile_index % (ulong)count);
   int todo = count < APEX_RECONCILE_PER_TICK ? count : APEX_RECONCILE_PER_TICK;
   for(int k = 0; k < todo; k++)
      ReconcileOne(names[(start + k) % count], now);
   g_reconcile_index = (ulong)(start + todo);        // the next pass starts where this one stopped
  }

//+------------------------------------------------------------------+
//| GLOBAL_HALT: cancel this EA's pending orders                      |
//+------------------------------------------------------------------+
void CancelPendingOrders()
  {
   for(int i = OrdersTotal() - 1; i >= 0; i--)
     {
      ulong t = OrderGetTicket(i);
      if(t == 0 || (ulong)OrderGetInteger(ORDER_MAGIC) != InpMagicNumber)
         continue;
      if(!g_trade.OrderDelete(t))
         WarnThrottled("GLOBAL_HALT: a pending order could not be cancelled");
     }
  }

//+------------------------------------------------------------------+
//| Heartbeat                                                         |
//+------------------------------------------------------------------+
string SymbolSpecJson(const string sym)
  {
   if(SymbolInfoInteger(sym, SYMBOL_SELECT) == 0)
      return "{" + KV("available", "false") + "}";
   int digits = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   double point = SymbolInfoDouble(sym, SYMBOL_POINT);
   MqlTick tick;
   bool has_tick = SymbolInfoTick(sym, tick);
   double bid = has_tick ? tick.bid : 0.0;
   double ask = has_tick ? tick.ask : 0.0;
   bool quote_ok = MathIsValidNumber(point) && MathIsValidNumber(bid) && MathIsValidNumber(ask) && point > 0.0 && bid > 0.0
                   && ask >= bid;
   string spread = quote_ok ? IntegerToString((long)MathRound((ask - bid) / point)) : "null";
   string j = "{";
   j += KV("available", "true");
   j += "," + KV("point", JNum(point, digits));
   j += "," + KV("digits", IntegerToString(digits));
   j += "," + KV("tick_size", JDec(SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE)));
   j += "," + KV("volume_min", JDec(SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN)));
   j += "," + KV("volume_step", JDec(SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP)));
   j += "," + KV("volume_max", JDec(SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX)));
   j += "," + KV("stops_level", IntegerToString(SymbolInfoInteger(sym, SYMBOL_TRADE_STOPS_LEVEL)));
   j += "," + KV("trade_mode", Q(SymbolTradeModeText(sym)));
   j += "," + KV("spread_points", spread);
   j += "," + KV("bid", has_tick ? JNum(bid, digits) : "null");
   j += "," + KV("ask", has_tick ? JNum(ask, digits) : "null");
   j += "," + KV("tick_time_msc_server", has_tick ? IntegerToString(tick.time_msc) : "null");   // venue clock: never compared with ts_ms
   j += "}";
   return j;
  }

string HeartbeatJson()
  {
   double pnl = 0.0;
   bool pnl_ok = DailyPnl(pnl);
   string specs = "{";
   for(int i = 0; i < ArraySize(g_allowed); i++)
     {
      if(i > 0)
         specs += ",";
      specs += Q(g_allowed[i]) + ":" + SymbolSpecJson(g_allowed[i]);
     }
   specs += "}";
   string j = "{";
   j += KV("schema", Q(APEX_HB_SCHEMA));
   j += "," + KV("ts_ms", IntegerToString(NowMsFloor()));
   j += "," + KV("ea", Q(APEX_EA_NAME));
   j += "," + KV("ea_version", Q(APEX_EA_VERSION));
   j += "," + KV("account_login_masked", Q(MaskedLogin()));
   j += "," + KV("trade_mode", Q(TradeModeText()));
   j += "," + KV("margin_mode", Q(MarginModeText()));
   j += "," + KV("currency", Q(AccountInfoString(ACCOUNT_CURRENCY)));
   j += "," + KV("live_armed", JBool(InpLiveArmed));
   j += "," + KV("require_real_account", JBool(InpRequireRealAccount));
   j += "," + KV("inputs_ok", JBool(g_inputs_ok));
   j += "," + KV("global_halt", JBool(g_halt));
   j += "," + KV("connected", JBool(TerminalConnected()));
   j += "," + KV("trade_allowed", JBool(TradingAllowed()));
   j += "," + KV("equity", JNum(AccountInfoDouble(ACCOUNT_EQUITY), 2));
   j += "," + KV("balance", JNum(AccountInfoDouble(ACCOUNT_BALANCE), 2));
   j += "," + KV("free_margin", JNum(AccountInfoDouble(ACCOUNT_MARGIN_FREE), 2));
   j += "," + KV("margin_level", JNum(AccountInfoDouble(ACCOUNT_MARGIN_LEVEL), 2));
   j += "," + KV("open_positions_count", IntegerToString(PositionsTotal()));
   j += "," + KV("daily_pnl", pnl_ok ? JNum(pnl, 2) : "null");
   j += "," + KV("max_lot_per_order", JDec(InpMaxLotPerOrder));
   j += "," + KV("max_spread_points", JDec(InpMaxSpreadPoints));
   j += "," + KV("max_daily_loss_usd", JDec(InpMaxDailyLossUsd));
   j += "," + KV("magic", StringFormat("%I64u", InpMagicNumber));
   j += "," + KV("inbox_pending", IntegerToString(g_inbox_pending));
   j += "," + KV("inbox_unreadable", IntegerToString(g_inbox_unreadable));
   j += "," + KV("symbol_specs", specs);
   j += "}";
   return j;
  }

void WriteHeartbeat()
  {
   if(!WriteAtomic(g_dir + "\\" + APEX_HEARTBEAT_FILE, HeartbeatJson()))
      WarnThrottled("heartbeat.json could not be written");
  }

//+------------------------------------------------------------------+
//| Inputs                                                            |
//+------------------------------------------------------------------+
void ParseAllowedSymbols()
  {
   ArrayResize(g_allowed, 0);
   string parts[];
   int n = StringSplit(InpAllowedSymbols, (ushort)',', parts);
   for(int i = 0; i < n; i++)
     {
      string s = parts[i];
      StringTrimLeft(s);
      StringTrimRight(s);
      if(!ValidSymbolName(s) || SymbolAllowed(s))
         continue;
      int k = ArraySize(g_allowed);
      ArrayResize(g_allowed, k + 1);
      g_allowed[k] = s;
     }
  }

bool InputsValid()
  {
   return MathIsValidNumber(InpMaxLotPerOrder) && InpMaxLotPerOrder > 0.0 && InpMaxLotPerOrder <= 100.0
          && MathIsValidNumber(InpMaxSpreadPoints) && InpMaxSpreadPoints > 0.0
          && MathIsValidNumber(InpMaxDailyLossUsd) && InpMaxDailyLossUsd > 0.0
          && InpDeviationPoints >= 0 && InpDeviationPoints <= APEX_MAX_DEVIATION
          && InpMagicNumber > 0 && ArraySize(g_allowed) > 0;
  }

//+------------------------------------------------------------------+
//| Lifecycle                                                         |
//+------------------------------------------------------------------+
int OnInit()
  {
   if(!ValidSubdir(InpBridgeSubdir))
     {
      Print("APEX bridge: InpBridgeSubdir must be 1..64 characters of [A-Za-z0-9_-]");
      return INIT_PARAMETERS_INCORRECT;
     }
   g_dir = InpBridgeSubdir;
   g_inbox = g_dir + "\\" + APEX_INBOX;
   g_outbox = g_dir + "\\" + APEX_OUTBOX;
   g_journal = g_dir + "\\" + APEX_JOURNAL;
   g_quarantine = g_dir + "\\" + APEX_QUARANTINE;
   g_pending = g_journal + "\\" + APEX_JOURNAL_PENDING;
   FolderCreate(g_dir, FILE_COMMON);
   FolderCreate(g_inbox, FILE_COMMON);
   FolderCreate(g_outbox, FILE_COMMON);
   FolderCreate(g_journal, FILE_COMMON);
   FolderCreate(g_pending, FILE_COMMON);
   FolderCreate(g_quarantine, FILE_COMMON);
//--- one EA per bridge folder: the lock is held open without FILE_SHARE_* for the EA's lifetime
   g_lock_handle = FileOpen(g_dir + "\\" + APEX_LOCK_FILE, FILE_WRITE | FILE_BIN | FILE_COMMON);
   if(g_lock_handle == INVALID_HANDLE)
     {
      Print("APEX bridge: the bridge folder is locked by another ApexLiveBridgeEA (or not writable); refusing to start");
      return INIT_FAILED;
     }
   ParseAllowedSymbols();
   for(int i = 0; i < ArraySize(g_allowed); i++)
      if(!SymbolSelect(g_allowed[i], true))
         PrintFormat("APEX bridge: allowed symbol %s is not offered by this server", g_allowed[i]);
   g_inputs_ok = InputsValid();
   if(!g_inputs_ok)
      Print("APEX bridge: inputs out of range: every opening is refused (INPUTS_INVALID); reductions still go");
   g_trade.SetExpertMagicNumber(InpMagicNumber);
   g_trade.SetAsyncMode(false);
   int ms = InpTimerMs;
   if(ms < APEX_TIMER_MIN_MS)
      ms = APEX_TIMER_MIN_MS;
   if(ms > APEX_TIMER_MAX_MS)
      ms = APEX_TIMER_MAX_MS;
   if(!EventSetMillisecondTimer(ms))
     {
      Print("APEX bridge: timer could not be set");
      return INIT_FAILED;
     }
   PrintFormat("APEX bridge: started on %s (%s / %s), armed=%s, max lot %.2f, common folder %s",
               g_dir, TradeModeText(), MarginModeText(), InpLiveArmed ? "true" : "false", InpMaxLotPerOrder,
               TerminalInfoString(TERMINAL_COMMONDATA_PATH));
   OnTimer();
   return INIT_SUCCEEDED;
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
   if(g_lock_handle != INVALID_HANDLE)
     {
      // a stopped EA has no heartbeat: the transport reads "missing" at once and refuses openings
      FileDelete(g_dir + "\\" + APEX_HEARTBEAT_FILE, FILE_COMMON);
      FileClose(g_lock_handle);
      g_lock_handle = INVALID_HANDLE;
     }
   PrintFormat("APEX bridge: stopped (reason %d)", reason);
  }

void OnTimer()
  {
   if(g_lock_handle == INVALID_HANDLE)
      return;
   g_halt = HaltPresent();
   if(g_halt)
      CancelPendingOrders();
   ProcessInbox();
   ReconcilePass();
   WriteHeartbeat();
  }

void OnTick()
  {
  }
//+------------------------------------------------------------------+
