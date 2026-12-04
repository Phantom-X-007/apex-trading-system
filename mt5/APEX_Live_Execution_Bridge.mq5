//+------------------------------------------------------------------+
//| APEX_Live_Execution_Bridge.mq5                                    |
//|                                                                  |
//| Wave 60 PR-A2: the IC Markets MT5 end of the APEX Stage 4 live    |
//| rail for XAUUSD and the FX majors (EURUSD, GBPUSD, USDJPY,         |
//| AUDUSD, USDCHF, USDCAD). Python side: apex/live/mt5_gold_fx_exec.py|
//| (the rail) and Mt5BridgeTransport / build_mt5_command in           |
//| apex/live/deribit_mt5_pred_transports.py (the command envelope).   |
//|                                                                  |
//| SHIPPED DISARMED. InpLiveArmed is false by default: the EA then    |
//| opens NOTHING. It still publishes the heartbeat, answers           |
//| order_lookup / account_summary / positions_list, and ALWAYS runs   |
//| reduce_only and close_all_flatten (risk reductions are never       |
//| blocked by arming, spread, quote age or HALT).                     |
//|                                                                  |
//| Account guard (OnInit and again at every opening):                 |
//|   * ACCOUNT_TRADE_MODE_CONTEST is refused unconditionally;         |
//|   * InpRequireRealAccount (default true) refuses DEMO.             |
//|                                                                  |
//| Wire protocol. Every path below is under                           |
//| Terminal\Common\Files\<InpBridgeRoot> (FILE_COMMON):               |
//|   commands\cmd_*.json        signed commands IN (consumed once)    |
//|   results\res_<nonce>.json   one answer per authenticated command  |
//|   outbox\<comment>.json      deal result per cloid comment, the     |
//|                              record Mt5BridgeTransport.lookup reads |
//|   telemetry\heartbeat.json   250 ms heartbeat (temp + FileMove)    |
//|   heartbeat.json             same document for Mt5BridgeTransport  |
//|                              (InpLegacyRootHeartbeat)              |
//|   HALT                       present: no openings                  |
//|   FLATTEN                    present: close every InpMagicNumber    |
//|                              position, latch HALT                  |
//|   inbox\*.json               unsigned legacy commands: never run,  |
//|                              answered "rejected" in outbox         |
//|                                                                  |
//| Command envelope (ASCII JSON, exactly these six keys):             |
//|   {"schema":"apex.mt5_live_bridge.v1","op":<op>,"ts_ms":<int>,     |
//|    "nonce":<32 lowercase hex>,"args":{...},                       |
//|    "hmac_sha256":<64 lowercase hex>}                              |
//| hmac_sha256 = HMAC-SHA256(secret, schema "\n" op "\n" ts_ms "\n"   |
//|   nonce "\n" args), where ts_ms and args are the EXACT bytes in    |
//| the file (the signer writes args once, with dumps_exact). Checked |
//| before anything runs: HMAC, then ts_ms freshness (<= 5000 ms old, |
//| <= 1000 ms ahead, not before this EA started), then the replay     |
//| nonce ring. ts_ms is this PC's UTC clock (TimeGMT), never the      |
//| trade server's.                                                   |
//| ops: open, reduce_only (args = build_mt5_command envelope,         |
//|   schema apex.mt5.bridge.cmd.v1), close_all_flatten, order_lookup  |
//|   ({"comment"} or {"cloid"}), account_summary, positions_list.     |
//|                                                                  |
//| Shared secret: hex text (>= 32 bytes) in InpSecretFile under       |
//| Terminal\Common\Files (outside the repo), or InpSharedSecretHex.   |
//| No secret: every command is refused (AUTH_SECRET_MISSING); the     |
//| heartbeat, HALT and FLATTEN files still work.                      |
//|                                                                  |
//| Opening invariants: lookup-first idempotency (outbox, open         |
//| positions, pending orders and deal / order history matched on      |
//| magic == InpMagicNumber and comment == cloid comment); server-side |
//| SL mandatory and on the right side (BUY: SL < bid, SELL: SL > ask);|
//| lots rounded DOWN to SYMBOL_VOLUME_STEP and capped by              |
//| InpMaxLotsPerOrder; InpMaxSpreadPoints; InpMaxSlippagePoints.      |
//+------------------------------------------------------------------+
#property copyright "APEX Quant Desk"
#property version   "60.2"
#property description "APEX Stage 4 IC Markets MT5 live execution bridge (XAUUSD + FX majors). Shipped DISARMED."
#property description "HMAC-SHA256 signed commands only; CONTEST refused; server-side SL mandatory; flatten never blocked."
#property strict

#include <Trade\Trade.mqh>

//+------------------------------------------------------------------+
//| Protocol constants (pinned by                                      |
//| tests/test_wave60_a2_mt5_live_ea_protocol.py)                      |
//+------------------------------------------------------------------+
#define APEX_BRIDGE_SCHEMA     "apex.mt5_live_bridge.v1"
#define APEX_RESULT_SCHEMA     "apex.mt5_live_bridge.result.v1"
#define APEX_CMD_SCHEMA        "apex.mt5.bridge.cmd.v1"
#define APEX_OUTBOX_SCHEMA     "apex.mt5.bridge.result.v1"
#define APEX_EA_VERSION        "60.2.0"
#define NONCE_RING_SIZE        1024
#define NONCE_HEX_LEN          32
#define HMAC_HEX_LEN           64
#define HMAC_BLOCK             64
#define MIN_SECRET_BYTES       32
#define CLOCK_SLACK_MS         1000
#define MAX_COMMAND_AGE_CAP_MS 5000
#define COMMENT_LEN            24
#define COMMENT_MAX            31
#define MAX_COMMAND_BYTES      65536
#define MAX_SECRET_FILE_BYTES  4096
#define MAX_DEVIATION_POINTS   1000
#define REDUCE_RETRIES         3

#define JT_STRING 0
#define JT_NUMBER 1
#define JT_BOOL   2
#define JT_NULL   3
#define JT_OBJECT 4
#define JT_ARRAY  5

// The only symbols this bridge may ever trade (apex/live/mt5_gold_fx_exec.py DEFAULT_SYMBOLS).
const string SUPPORTED_SYMBOLS[] = {"XAUUSD", "EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCHF", "USDCAD"};
// The exact key set of build_mt5_command (apex/live/deribit_mt5_pred_transports.py).
const string DEAL_ARG_KEYS[] = {"schema", "cloid", "comment", "magic", "action", "symbol", "side", "volume", "sl", "tp",
                                "position_ticket", "reduce_only", "deviation_points", "created_ms", "expires_ms", "digest"};
const string ENVELOPE_KEYS[] = {"schema", "op", "ts_ms", "nonce", "args", "hmac_sha256"};

//+------------------------------------------------------------------+
//| Inputs (every one is a key of                                      |
//| mt5/sets/APEX_Live_Execution_Bridge_ICMarkets.set)                 |
//+------------------------------------------------------------------+
input group "Arming (shipped disarmed: false opens nothing; reductions and flatten always run)"
input bool   InpLiveArmed               = false;
input bool   InpRequireRealAccount      = true;
input long   InpMagicNumber             = 260420;

input group "Risk caps (openings only)"
input double InpMaxLotsPerOrder         = 0.10;
input int    InpMaxSpreadPoints         = 45;
input int    InpMaxSlippagePoints       = 30;
input int    InpMaxQuoteAgeSec          = 60;
input int    InpFlattenDeviationPoints  = 5000;

input group "Symbols (canonical names; broker name = name + suffix)"
input string InpSymbols                 = "XAUUSD,EURUSD,GBPUSD,USDJPY,AUDUSD,USDCHF,USDCAD";
input string InpSymbolSuffix            = "";

input group "Bridge (paths under Terminal\\Common\\Files)"
input string InpBridgeRoot              = "APEX\\mt5_live_bridge";
input string InpSecretFile              = "APEX\\secrets\\mt5_live_bridge.key";
input string InpSharedSecretHex         = "";
input int    InpTimerMs                 = 250;
input int    InpMaxCommandAgeMs         = 5000;
input int    InpMaxCommandsPerTick      = 16;
input int    InpHistoryLookbackDays     = 90;
input bool   InpLegacyRootHeartbeat     = true;

//+------------------------------------------------------------------+
//| State                                                             |
//+------------------------------------------------------------------+
CTrade g_trade;
uchar  g_secret[];
bool   g_auth_ready = false;
string g_sym_canon[];
string g_sym_broker[];
bool   g_sym_ok[];
string g_nonce[NONCE_RING_SIZE];
long   g_nonce_ts[NONCE_RING_SIZE];
int    g_nonce_next = 0;
long   g_init_ms = 0;
long   g_clock_sec = 0;
ulong  g_clock_tick = 0;
bool   g_halt_latched = false;
string g_halt_reason = "";
bool   g_halt_file = false;
bool   g_flatten_file = false;
bool   g_flatten_cmd_active = false;
ulong  g_last_flatten_try = 0;
long   g_hb_seq = 0;
long   g_cnt_ok = 0;
long   g_cnt_refused = 0;
long   g_cnt_auth_fail = 0;
long   g_cnt_flatten_closes = 0;
string g_last_op = "";
string g_last_reason = "";
string g_last_nonce = "";
bool   g_last_ok = false;

struct DealArgs
  {
   string            cloid;
   string            comment;
   string            symbol;
   string            broker;
   string            side;
   double            volume;
   bool              has_sl;
   double            sl;
   bool              has_tp;
   double            tp;
   bool              has_ticket;
   long              ticket;
   long              magic;
   long              deviation;
   long              created_ms;
   bool              has_expires;
   long              expires_ms;
   bool              reduce_only;
   string            digest;
  };

struct VenueHit
  {
   bool              found;
   string            where;
   long              ticket;
   long              position_id;
   long              deal;
   long              order;
   double            volume;
  };

//+------------------------------------------------------------------+
//| Small text helpers                                                |
//+------------------------------------------------------------------+
int HexNibble(const ushort c)
  {
   if(c >= '0' && c <= '9')
      return (int)(c - '0');
   if(c >= 'a' && c <= 'f')
      return (int)(c - 'a') + 10;
   if(c >= 'A' && c <= 'F')
      return (int)(c - 'A') + 10;
   return -1;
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

string ToHex(const uchar &b[])
  {
   string s = "";
   int n = ArraySize(b);
   for(int i = 0; i < n; i++)
      s += StringFormat("%02x", b[i]);
   return s;
  }

bool HexToBytes(const string hex, uchar &out[])
  {
   int n = StringLen(hex);
   if(n == 0 || n % 2 != 0)
      return false;
   ArrayResize(out, n / 2);
   for(int i = 0; i < n / 2; i++)
     {
      int hi = HexNibble(StringGetCharacter(hex, 2 * i));
      int lo = HexNibble(StringGetCharacter(hex, 2 * i + 1));
      if(hi < 0 || lo < 0)
        {
         ArrayFill(out, 0, ArraySize(out), 0);
         ArrayFree(out);
         return false;
        }
      out[i] = (uchar)(hi * 16 + lo);
     }
   return true;
  }

// Printable ASCII text to bytes, one byte per character (callers only pass ASCII).
void AsciiBytes(const string s, uchar &out[])
  {
   int n = StringLen(s);
   ArrayResize(out, n);
   for(int i = 0; i < n; i++)
      out[i] = (uchar)(StringGetCharacter(s, i) & 0xFF);
  }

bool EndsWith(const string s, const string suffix)
  {
   int n = StringLen(s), m = StringLen(suffix);
   return n >= m && StringSubstr(s, n - m) == suffix;
  }

bool StartsWith(const string s, const string prefix)
  {
   int m = StringLen(prefix);
   return StringLen(s) >= m && StringSubstr(s, 0, m) == prefix;
  }

bool CharIn(const ushort c, const string allowed)
  {
   return StringFind(allowed, ShortToString(c)) >= 0;
  }

bool IsAlnum(const ushort c)
  {
   return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
  }

// MT5 comment / bridge file name: [A-Za-z0-9_-]{1,31} (no ":" and no ".").
bool ValidComment(const string s)
  {
   int n = StringLen(s);
   if(n < 1 || n > COMMENT_MAX)
      return false;
   for(int i = 0; i < n; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(!IsAlnum(c) && c != '_' && c != '-')
         return false;
     }
   return true;
  }

// cloid label: [A-Za-z0-9_.:-]{1,64} (deribit_mt5_pred_transports._LABEL_RE).
bool ValidCloid(const string s)
  {
   int n = StringLen(s);
   if(n < 1 || n > 64)
      return false;
   for(int i = 0; i < n; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(!IsAlnum(c) && !CharIn(c, "_.:-"))
         return false;
     }
   return true;
  }

bool ValidSymbolText(const string s)
  {
   int n = StringLen(s);
   if(n < 1 || n > 32)
      return false;
   for(int i = 0; i < n; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(!IsAlnum(c) && !CharIn(c, "_.#+-"))
         return false;
     }
   return true;
  }

// -?[0-9]{1,18} without leading zeros.
bool IsIntText(const string s)
  {
   int n = StringLen(s), i = 0;
   if(n > 0 && StringGetCharacter(s, 0) == '-')
      i = 1;
   int digits = n - i;
   if(digits < 1 || digits > 18)
      return false;
   if(digits > 1 && StringGetCharacter(s, i) == '0')
      return false;
   for(; i < n; i++)
     {
      ushort c = StringGetCharacter(s, i);
      if(c < '0' || c > '9')
         return false;
     }
   return true;
  }

// Unsigned plain decimal ("2650", "0.1", "1.08455"): no sign, no exponent (deribit_mt5_pred_transports.plain).
bool IsDecimalText(const string s)
  {
   int n = StringLen(s);
   if(n < 1 || n > 32)
      return false;
   int dots = 0, digits = 0;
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
         if(c >= '0' && c <= '9')
            digits++;
         else
            return false;
     }
   return digits > 0;
  }

string JsonEsc(const string s)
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
               out += StringFormat("\\u%04x", c);
            else
               out += ShortToString(c);
     }
   return out;
  }

string JStr(const string s)            { return "\"" + JsonEsc(s) + "\""; }
string JBool(const bool b)             { return b ? "true" : "false"; }
string JInt(const long v)              { return IntegerToString(v); }
string JTicket(const long v)           { return v > 0 ? IntegerToString(v) : "null"; }
string JNum(const double v, const int digits)
  {
   if(!MathIsValidNumber(v))
      return "null";
   return DoubleToString(v, digits);
  }
string JDec(const double v, const int digits)
  {
   if(!MathIsValidNumber(v))
      return "null";
   return "\"" + DoubleToString(v, digits) + "\"";
  }

int StepDigits(const double step)
  {
   int d = 0;
   double x = step;
   while(d < 8 && MathAbs(x - MathRound(x)) > 1e-9)
     {
      x *= 10.0;
      d++;
     }
   return d;
  }

// Rounding onto a step. The 1e-9 step-unit tolerance only absorbs binary noise (0.3 / 0.01 = 29.999999999999996).
double FloorStep(const double v, const double step) { return MathFloor(v / step + 1e-9) * step; }
double CeilStep(const double v, const double step)  { return MathCeil(v / step - 1e-9) * step; }

//+------------------------------------------------------------------+
//| Minimal strict JSON object reader: one object level, duplicate     |
//| keys refused, printable-ASCII strings only, nested values kept as  |
//| their exact raw text (so the HMAC is checked over the bytes read). |
//+------------------------------------------------------------------+
class CJsonObject
  {
private:
   string            m_keys[];
   string            m_vals[];
   int               m_types[];
   int               m_count;
   string            m_error;

   bool              Fail(const string why) { m_error = why; return false; }
   void              SkipWs(const string &s, int &i, const int n);
   bool              ParseString(const string &s, int &i, const int n, string &out);
   bool              ScanComposite(const string &s, int &i, const int n);
   bool              ParseValue(const string &s, int &i, const int n, int &type, string &val);

public:
                     CJsonObject(void) : m_count(0), m_error("") {}
   bool              Parse(const string &s);
   string            Error(void) const { return m_error; }
   int               Count(void) const { return m_count; }
   string            KeyAt(const int i) const { return m_keys[i]; }
   int               Find(const string key) const;
   int               TypeOf(const string key) const;
   bool              Has(const string key) const { return Find(key) >= 0; }
   bool              IsNull(const string key) const { return TypeOf(key) == JT_NULL; }
   bool              GetString(const string key, string &out) const;
   bool              GetRaw(const string key, string &out) const;
   bool              GetBool(const string key, bool &out) const;
   bool              GetLong(const string key, long &out) const;
   bool              GetDecimal(const string key, double &out) const;
  };

void CJsonObject::SkipWs(const string &s, int &i, const int n)
  {
   while(i < n)
     {
      ushort c = StringGetCharacter(s, i);
      if(c != ' ' && c != '\t' && c != '\r' && c != '\n')
         break;
      i++;
     }
  }

bool CJsonObject::ParseString(const string &s, int &i, const int n, string &out)
  {
   out = "";
   if(i >= n || StringGetCharacter(s, i) != '"')
      return Fail("JSON_STRING_EXPECTED");
   i++;
   while(i < n)
     {
      ushort c = StringGetCharacter(s, i);
      i++;
      if(c == '"')
         return true;
      if(c < 0x20 || c > 0x7E)
         return Fail("JSON_STRING_CHAR");
      if(c != '\\')
        {
         out += ShortToString(c);
         continue;
        }
      if(i >= n)
         break;
      ushort e = StringGetCharacter(s, i);
      i++;
      if(e == '"' || e == '\\' || e == '/')
        {
         out += ShortToString(e);
         continue;
        }
      if(e != 'u' || i + 4 > n)
         return Fail("JSON_ESCAPE");
      int code = 0;
      for(int k = 0; k < 4; k++)
        {
         int h = HexNibble(StringGetCharacter(s, i));
         i++;
         if(h < 0)
            return Fail("JSON_ESCAPE");
         code = code * 16 + h;
        }
      if(code < 0x20 || code > 0x7E)
         return Fail("JSON_ESCAPE_NOT_PRINTABLE");
      out += ShortToString((ushort)code);
     }
   return Fail("JSON_STRING_UNTERMINATED");
  }

bool CJsonObject::ScanComposite(const string &s, int &i, const int n)
  {
   string stack = "";
   bool in_str = false;
   while(i < n)
     {
      ushort c = StringGetCharacter(s, i);
      i++;
      if(in_str)
        {
         if(c == '\\')
           {
            if(i >= n)
               break;
            i++;
           }
         else
            if(c == '"')
               in_str = false;
         continue;
        }
      if(c == '"')
         in_str = true;
      else
         if(c == '{' || c == '[')
           {
            if(StringLen(stack) >= 16)
               return Fail("JSON_TOO_DEEP");
            stack += ShortToString(c);
           }
         else
            if(c == '}' || c == ']')
              {
               int depth = StringLen(stack);
               if(depth == 0)
                  return Fail("JSON_BRACKETS");
               ushort open = StringGetCharacter(stack, depth - 1);
               if((c == '}' && open != '{') || (c == ']' && open != '['))
                  return Fail("JSON_BRACKETS");
               stack = StringSubstr(stack, 0, depth - 1);
               if(depth == 1)
                  return true;
              }
     }
   return Fail("JSON_UNTERMINATED");
  }

bool CJsonObject::ParseValue(const string &s, int &i, const int n, int &type, string &val)
  {
   SkipWs(s, i, n);
   if(i >= n)
      return Fail("JSON_VALUE_EXPECTED");
   ushort c = StringGetCharacter(s, i);
   if(c == '"')
     {
      type = JT_STRING;
      return ParseString(s, i, n, val);
     }
   if(c == '{' || c == '[')
     {
      int start = i;
      if(!ScanComposite(s, i, n))
         return false;
      type = (c == '{') ? JT_OBJECT : JT_ARRAY;
      val = StringSubstr(s, start, i - start);
      return true;
     }
   if(StringSubstr(s, i, 4) == "true")
     {
      type = JT_BOOL;
      val = "true";
      i += 4;
      return true;
     }
   if(StringSubstr(s, i, 5) == "false")
     {
      type = JT_BOOL;
      val = "false";
      i += 5;
      return true;
     }
   if(StringSubstr(s, i, 4) == "null")
     {
      type = JT_NULL;
      val = "null";
      i += 4;
      return true;
     }
   if(c == '-' || (c >= '0' && c <= '9'))
     {
      int start = i;
      while(i < n)
        {
         ushort d = StringGetCharacter(s, i);
         if((d >= '0' && d <= '9') || d == '-' || d == '+' || d == '.' || d == 'e' || d == 'E')
            i++;
         else
            break;
        }
      type = JT_NUMBER;
      val = StringSubstr(s, start, i - start);
      return true;
     }
   return Fail("JSON_VALUE_INVALID");
  }

bool CJsonObject::Parse(const string &s)
  {
   m_count = 0;
   m_error = "";
   ArrayResize(m_keys, 0);
   ArrayResize(m_vals, 0);
   ArrayResize(m_types, 0);
   int n = StringLen(s), i = 0;
   SkipWs(s, i, n);
   if(i >= n || StringGetCharacter(s, i) != '{')
      return Fail("JSON_OBJECT_EXPECTED");
   i++;
   SkipWs(s, i, n);
   if(i < n && StringGetCharacter(s, i) == '}')
     {
      i++;
      SkipWs(s, i, n);
      return i == n ? true : Fail("JSON_TRAILING_DATA");
     }
   while(true)
     {
      SkipWs(s, i, n);
      string key = "";
      if(!ParseString(s, i, n, key))
         return false;
      if(Find(key) >= 0)
         return Fail("JSON_DUPLICATE_KEY");
      SkipWs(s, i, n);
      if(i >= n || StringGetCharacter(s, i) != ':')
         return Fail("JSON_COLON_EXPECTED");
      i++;
      int type = -1;
      string val = "";
      if(!ParseValue(s, i, n, type, val))
         return false;
      if(m_count >= 64)
         return Fail("JSON_TOO_MANY_KEYS");
      ArrayResize(m_keys, m_count + 1);
      ArrayResize(m_vals, m_count + 1);
      ArrayResize(m_types, m_count + 1);
      m_keys[m_count] = key;
      m_vals[m_count] = val;
      m_types[m_count] = type;
      m_count++;
      SkipWs(s, i, n);
      if(i >= n)
         return Fail("JSON_UNTERMINATED");
      ushort c = StringGetCharacter(s, i);
      i++;
      if(c == ',')
         continue;
      if(c == '}')
         break;
      return Fail("JSON_SEPARATOR_EXPECTED");
     }
   SkipWs(s, i, n);
   return i == n ? true : Fail("JSON_TRAILING_DATA");
  }

int CJsonObject::Find(const string key) const
  {
   for(int i = 0; i < m_count; i++)
      if(m_keys[i] == key)
         return i;
   return -1;
  }

int CJsonObject::TypeOf(const string key) const
  {
   int k = Find(key);
   return k < 0 ? -1 : m_types[k];
  }

bool CJsonObject::GetString(const string key, string &out) const
  {
   int k = Find(key);
   if(k < 0 || m_types[k] != JT_STRING)
      return false;
   out = m_vals[k];
   return true;
  }

bool CJsonObject::GetRaw(const string key, string &out) const
  {
   int k = Find(key);
   if(k < 0)
      return false;
   out = m_vals[k];
   return true;
  }

bool CJsonObject::GetBool(const string key, bool &out) const
  {
   int k = Find(key);
   if(k < 0 || m_types[k] != JT_BOOL)
      return false;
   out = (m_vals[k] == "true");
   return true;
  }

bool CJsonObject::GetLong(const string key, long &out) const
  {
   int k = Find(key);
   if(k < 0 || m_types[k] != JT_NUMBER || !IsIntText(m_vals[k]))
      return false;
   out = StringToInteger(m_vals[k]);
   return true;
  }

// An exact-decimal value written as a JSON string ("0.1") or a plain JSON number.
bool CJsonObject::GetDecimal(const string key, double &out) const
  {
   int k = Find(key);
   if(k < 0 || (m_types[k] != JT_STRING && m_types[k] != JT_NUMBER) || !IsDecimalText(m_vals[k]))
      return false;
   out = StringToDouble(m_vals[k]);
   return MathIsValidNumber(out);
  }

//+------------------------------------------------------------------+
//| SHA-256 (CryptEncode) and HMAC-SHA256 (RFC 2104, pure MQL5)        |
//+------------------------------------------------------------------+
bool Sha256(const uchar &data[], uchar &out[])
  {
   uchar nokey[];
   ArrayResize(nokey, 0);
   ArrayFree(out);
   int n = CryptEncode(CRYPT_HASH_SHA256, data, nokey, out);
   return n == 32 && ArraySize(out) == 32;
  }

bool HmacSha256(const uchar &key[], const uchar &msg[], uchar &out[])
  {
   uchar k[];
   if(ArraySize(key) > HMAC_BLOCK)
     {
      if(!Sha256(key, k))
         return false;
     }
   else
      ArrayCopy(k, key);
   int kn = ArraySize(k);
   int mn = ArraySize(msg);
   uchar inner_in[];
   uchar outer_in[];
   ArrayResize(inner_in, HMAC_BLOCK + mn);
   ArrayResize(outer_in, HMAC_BLOCK + 32);
   for(int i = 0; i < HMAC_BLOCK; i++)
     {
      uchar b = (i < kn) ? k[i] : (uchar)0;
      inner_in[i] = (uchar)(b ^ 0x36);
      outer_in[i] = (uchar)(b ^ 0x5c);
     }
   for(int j = 0; j < mn; j++)
      inner_in[HMAC_BLOCK + j] = msg[j];
   uchar inner[];
   bool ok = Sha256(inner_in, inner);
   if(ok)
     {
      for(int j = 0; j < 32; j++)
         outer_in[HMAC_BLOCK + j] = inner[j];
      ok = Sha256(outer_in, out);
     }
   if(kn > 0)
      ArrayFill(k, 0, kn, 0);
   ArrayFill(inner_in, 0, HMAC_BLOCK, 0);
   ArrayFill(outer_in, 0, HMAC_BLOCK, 0);
   return ok;
  }

string Sha256HexOfText(const string s)
  {
   uchar b[], h[];
   AsciiBytes(s, b);
   if(!Sha256(b, h))
      return "";
   return ToHex(h);
  }

string HmacHexOfText(const uchar &key[], const string msg)
  {
   uchar m[], h[];
   AsciiBytes(msg, m);
   if(!HmacSha256(key, m, h))
      return "";
   return ToHex(h);
  }

// Constant-time comparison of two lowercase hex digests.
bool DigestEqual(const string a, const string b)
  {
   int n = StringLen(a);
   if(n != StringLen(b) || n == 0)
      return false;
   int diff = 0;
   for(int i = 0; i < n; i++)
      diff |= (int)(StringGetCharacter(a, i) ^ StringGetCharacter(b, i));
   return diff == 0;
  }

// Known-answer tests (FIPS 180-2 "abc"; RFC 4231 test cases 2 and 6). Any mismatch: INIT_FAILED.
bool CryptoSelfTest(void)
  {
   if(Sha256HexOfText("abc") != "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
      return false;
   uchar k2[];
   AsciiBytes("Jefe", k2);
   if(HmacHexOfText(k2, "what do ya want for nothing?") != "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843")
      return false;
   uchar k6[];
   ArrayResize(k6, 131);
   ArrayFill(k6, 0, 131, 0xaa);
   if(HmacHexOfText(k6, "Test Using Larger Than Block-Size Key - Hash Key First") !=
      "60e431591ee0b67f0d8a26aacbf5b77f8e0bc6213728c5140546040f0ee37f54")
      return false;
   return true;
  }

// The order comment for a cloid (deribit_mt5_pred_transports.mt5_comment): a 24-char rail cloid is its own comment; anything else
// maps to "apx" + the first 21 hex characters of its SHA-256.
bool ExpectedComment(const string cloid, string &comment)
  {
   if(!ValidCloid(cloid))
      return false;
   if(StringLen(cloid) == COMMENT_LEN && ValidComment(cloid))
     {
      comment = cloid;
      return true;
     }
   string h = Sha256HexOfText(cloid);
   if(StringLen(h) != 64)
      return false;
   comment = "apx" + StringSubstr(h, 0, COMMENT_LEN - 3);
   return true;
  }

//+------------------------------------------------------------------+
//| Clock: this PC's UTC clock in ms (TimeGMT + tick count inside the  |
//| second). Never compared with trade-server time.                    |
//+------------------------------------------------------------------+
long PcUtcMs(void)
  {
   long sec = (long)TimeGMT();
   ulong tick = GetTickCount64();
   if(sec != g_clock_sec)
     {
      g_clock_sec = sec;
      g_clock_tick = tick;
     }
   long frac = (long)(tick - g_clock_tick);
   if(frac > 999)
      frac = 999;
   if(frac < 0)
      frac = 0;
   return sec * 1000 + frac;
  }

//+------------------------------------------------------------------+
//| Files (all FILE_COMMON)                                            |
//+------------------------------------------------------------------+
string Root(void)                          { return InpBridgeRoot; }
string CommandsDir(void)                   { return Root() + "\\commands"; }
string ResultPath(const string nonce)      { return Root() + "\\results\\res_" + nonce + ".json"; }
string OutboxPath(const string comment)    { return Root() + "\\outbox\\" + comment + ".json"; }
string HeartbeatPath(void)                 { return Root() + "\\telemetry\\heartbeat.json"; }
string LegacyHeartbeatPath(void)           { return Root() + "\\heartbeat.json"; }
string HaltPath(void)                      { return Root() + "\\HALT"; }
string FlattenPath(void)                   { return Root() + "\\FLATTEN"; }

// Whole file as text; refused when empty, larger than max_bytes, or not printable ASCII / whitespace.
bool ReadAsciiFile(const string path, const int max_bytes, string &text, string &why)
  {
   text = "";
   ResetLastError();
   int h = FileOpen(path, FILE_READ | FILE_BIN | FILE_SHARE_READ | FILE_COMMON);
   if(h == INVALID_HANDLE)
     {
      why = "FILE_OPEN_FAILED";
      return false;
     }
   ulong sz = FileSize(h);
   if(sz == 0 || sz > (ulong)max_bytes)
     {
      FileClose(h);
      why = "FILE_SIZE_INVALID";
      return false;
     }
   uchar buf[];
   uint got = FileReadArray(h, buf, 0, (int)sz);
   FileClose(h);
   if(got != (uint)sz)
     {
      why = "FILE_READ_SHORT";
      return false;
     }
   for(int i = 0; i < (int)sz; i++)
     {
      uchar c = buf[i];
      if(c > 0x7E || (c < 0x20 && c != '\r' && c != '\n' && c != '\t'))
        {
         why = "FILE_NOT_ASCII";
         return false;
        }
     }
   text = CharArrayToString(buf, 0, (int)sz, CP_ACP);
   return StringLen(text) == (int)sz;
  }

// temp file + FileMove(..., FILE_REWRITE): a reader sees the old document or the new one, never half of one.
bool WriteAtomic(const string path, const string text)
  {
   string tmp = path + ".tmp";
   uchar buf[];
   AsciiBytes(text, buf);
   int h = FileOpen(tmp, FILE_WRITE | FILE_BIN | FILE_COMMON);
   if(h == INVALID_HANDLE)
      return false;
   uint w = FileWriteArray(h, buf, 0, ArraySize(buf));
   FileFlush(h);
   FileClose(h);
   if(w != (uint)ArraySize(buf) || !FileMove(tmp, FILE_COMMON, path, FILE_REWRITE | FILE_COMMON))
     {
      FileDelete(tmp, FILE_COMMON);
      return false;
     }
   return true;
  }

void EnsureFolders(void)
  {
   FolderCreate(Root(), FILE_COMMON);
   FolderCreate(Root() + "\\commands", FILE_COMMON);
   FolderCreate(Root() + "\\results", FILE_COMMON);
   FolderCreate(Root() + "\\outbox", FILE_COMMON);
   FolderCreate(Root() + "\\telemetry", FILE_COMMON);
  }

// Every file matching filter (names only), sorted ascending, at most max_count.
int ListFiles(const string filter, string &names[], const int max_count)
  {
   ArrayResize(names, 0);
   string name = "";
   long h = FileFindFirst(filter, name, FILE_COMMON);
   if(h == INVALID_HANDLE)
      return 0;
   int n = 0;
   do
     {
      if(n >= 4 * max_count)
         break;
      ArrayResize(names, n + 1);
      names[n++] = name;
     }
   while(FileFindNext(h, name));
   FileFindClose(h);
   for(int i = 1; i < n; i++)
     {
      string x = names[i];
      int j = i - 1;
      while(j >= 0 && StringCompare(names[j], x) > 0)
        {
         names[j + 1] = names[j];
         j--;
        }
      names[j + 1] = x;
     }
   if(n > max_count)
     {
      ArrayResize(names, max_count);
      n = max_count;
     }
   return n;
  }

//+------------------------------------------------------------------+
//| Shared secret (never hardcoded): InpSecretFile, else the input     |
//+------------------------------------------------------------------+
bool LoadSecret(string &source)
  {
   g_auth_ready = false;
   if(ArraySize(g_secret) > 0)
      ArrayFill(g_secret, 0, ArraySize(g_secret), 0);
   ArrayFree(g_secret);
   string hex = "";
   source = "none";
   if(StringLen(InpSecretFile) > 0 && FileIsExist(InpSecretFile, FILE_COMMON))
     {
      string why = "";
      if(ReadAsciiFile(InpSecretFile, MAX_SECRET_FILE_BYTES, hex, why))
         source = "file";
      else
         PrintFormat("APEX bridge: secret file unreadable (%s)", why);
     }
   if(source == "none" && StringLen(InpSharedSecretHex) > 0)
     {
      hex = InpSharedSecretHex;
      source = "input";
     }
   StringTrimLeft(hex);
   StringTrimRight(hex);
   if(source == "none")
      return false;
   uchar key[];
   if(!HexToBytes(hex, key) || ArraySize(key) < MIN_SECRET_BYTES)
     {
      if(ArraySize(key) > 0)
         ArrayFill(key, 0, ArraySize(key), 0);
      hex = "";
      source = "invalid";
      return false;
     }
   ArrayCopy(g_secret, key);
   ArrayFill(key, 0, ArraySize(key), 0);
   hex = "";
   g_auth_ready = true;
   return true;
  }

void WipeSecret(void)
  {
   if(ArraySize(g_secret) > 0)
      ArrayFill(g_secret, 0, ArraySize(g_secret), 0);
   ArrayFree(g_secret);
   g_auth_ready = false;
  }

//+------------------------------------------------------------------+
//| Replay protection: a ring of authenticated nonces. A slot is only  |
//| reused once its command is older than the freshness window, so a   |
//| replay can never outlive its nonce (ring full: fail closed).       |
//+------------------------------------------------------------------+
bool NonceSeen(const string nonce)
  {
   for(int i = 0; i < NONCE_RING_SIZE; i++)
      if(g_nonce[i] == nonce)
         return true;
   return false;
  }

bool NonceRemember(const string nonce, const long cmd_ts_ms, const long now_ms)
  {
   if(g_nonce[g_nonce_next] != "" && g_nonce_ts[g_nonce_next] >= now_ms - InpMaxCommandAgeMs - CLOCK_SLACK_MS)
      return false;
   g_nonce[g_nonce_next] = nonce;
   g_nonce_ts[g_nonce_next] = cmd_ts_ms;
   g_nonce_next = (g_nonce_next + 1) % NONCE_RING_SIZE;
   return true;
  }

//+------------------------------------------------------------------+
//| Account / symbols                                                 |
//+------------------------------------------------------------------+
string AccountModeName(void)
  {
   long m = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(m == ACCOUNT_TRADE_MODE_REAL)
      return "REAL";
   if(m == ACCOUNT_TRADE_MODE_DEMO)
      return "DEMO";
   if(m == ACCOUNT_TRADE_MODE_CONTEST)
      return "CONTEST";
   return "UNKNOWN";
  }

string MarginModeName(void)
  {
   return AccountInfoInteger(ACCOUNT_MARGIN_MODE) == ACCOUNT_MARGIN_MODE_RETAIL_HEDGING ? "HEDGING" : "NETTING";
  }

bool IsHedging(void) { return AccountInfoInteger(ACCOUNT_MARGIN_MODE) == ACCOUNT_MARGIN_MODE_RETAIL_HEDGING; }

// "" when this account may hold openings; else the refusal. CONTEST is refused whatever the inputs say.
string AccountPolicyRefusal(void)
  {
   long m = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(m == ACCOUNT_TRADE_MODE_CONTEST)
      return "MT5_CONTEST_ACCOUNT_REFUSED";
   if(m != ACCOUNT_TRADE_MODE_REAL && m != ACCOUNT_TRADE_MODE_DEMO)
      return "MT5_TRADE_MODE_UNKNOWN";
   if(InpRequireRealAccount && m == ACCOUNT_TRADE_MODE_DEMO)
      return "MT5_REAL_ACCOUNT_REQUIRED";
   return "";
  }

bool IsSupportedSymbol(const string s)
  {
   for(int i = 0; i < ArraySize(SUPPORTED_SYMBOLS); i++)
      if(SUPPORTED_SYMBOLS[i] == s)
         return true;
   return false;
  }

bool InitSymbols(string &why)
  {
   ArrayResize(g_sym_canon, 0);
   ArrayResize(g_sym_broker, 0);
   ArrayResize(g_sym_ok, 0);
   string parts[];
   int n = StringSplit(InpSymbols, ',', parts);
   int k = 0;
   for(int i = 0; i < n; i++)
     {
      string s = parts[i];
      StringTrimLeft(s);
      StringTrimRight(s);
      if(s == "")
         continue;
      if(!IsSupportedSymbol(s))
        {
         why = "SYMBOL_NOT_SUPPORTED:" + s;
         return false;
        }
      for(int j = 0; j < k; j++)
         if(g_sym_canon[j] == s)
           {
            why = "SYMBOL_DUPLICATE:" + s;
            return false;
           }
      string broker = s + InpSymbolSuffix;
      if(!ValidSymbolText(broker))
        {
         why = "SYMBOL_INVALID:" + broker;
         return false;
        }
      ArrayResize(g_sym_canon, k + 1);
      ArrayResize(g_sym_broker, k + 1);
      ArrayResize(g_sym_ok, k + 1);
      g_sym_canon[k] = s;
      g_sym_broker[k] = broker;
      g_sym_ok[k] = SymbolSelect(broker, true);
      if(!g_sym_ok[k])
         PrintFormat("APEX bridge: symbol %s not available on this server: openings on it are refused", broker);
      k++;
     }
   if(k == 0)
     {
      why = "NO_SYMBOLS";
      return false;
     }
   return true;
  }

int SymbolIndex(const string canon)
  {
   for(int i = 0; i < ArraySize(g_sym_canon); i++)
      if(g_sym_canon[i] == canon)
         return i;
   return -1;
  }

string CanonOfBroker(const string broker)
  {
   for(int i = 0; i < ArraySize(g_sym_broker); i++)
      if(g_sym_broker[i] == broker)
         return g_sym_canon[i];
   return broker;
  }

ENUM_ORDER_TYPE_FILLING FillingFor(const string broker)
  {
   long fm = SymbolInfoInteger(broker, SYMBOL_FILLING_MODE);
   if((fm & SYMBOL_FILLING_FOK) == SYMBOL_FILLING_FOK)
      return ORDER_FILLING_FOK;
   if((fm & SYMBOL_FILLING_IOC) == SYMBOL_FILLING_IOC)
      return ORDER_FILLING_IOC;
   return ORDER_FILLING_RETURN;
  }

bool TradePermitted(void)
  {
   return TerminalInfoInteger(TERMINAL_TRADE_ALLOWED) != 0 && MQLInfoInteger(MQL_TRADE_ALLOWED) != 0
          && AccountInfoInteger(ACCOUNT_TRADE_ALLOWED) != 0 && AccountInfoInteger(ACCOUNT_TRADE_EXPERT) != 0;
  }

bool Halted(void) { return g_halt_latched || g_halt_file || g_flatten_file || g_flatten_cmd_active; }

string HaltReason(void)
  {
   if(g_flatten_file)
      return "FLATTEN_FILE";
   if(g_flatten_cmd_active)
      return "FLATTEN_COMMAND";
   if(g_halt_file)
      return "HALT_FILE";
   return g_halt_reason;
  }

//+------------------------------------------------------------------+
//| Lookup first: has the venue ever seen this comment under our       |
//| magic? Open positions, pending orders, deal history and filled     |
//| history orders. Returns false only when history cannot be read.   |
//+------------------------------------------------------------------+
bool CommentMatches(const string venue_comment, const string comment)
  {
   return venue_comment == comment || StartsWith(venue_comment, comment);
  }

bool VenueLookup(const string comment, VenueHit &hit)
  {
   hit.found = false;
   hit.where = "";
   hit.ticket = 0;
   hit.position_id = 0;
   hit.deal = 0;
   hit.order = 0;
   hit.volume = 0.0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagicNumber)
         continue;
      if(CommentMatches(PositionGetString(POSITION_COMMENT), comment))
        {
         hit.found = true;
         hit.where = "position";
         hit.ticket = (long)t;
         hit.position_id = PositionGetInteger(POSITION_IDENTIFIER);
         hit.volume = PositionGetDouble(POSITION_VOLUME);
         return true;
        }
     }
   for(int i = OrdersTotal() - 1; i >= 0; i--)
     {
      ulong t = OrderGetTicket(i);
      if(t == 0 || OrderGetInteger(ORDER_MAGIC) != InpMagicNumber)
         continue;
      if(CommentMatches(OrderGetString(ORDER_COMMENT), comment))
        {
         hit.found = true;
         hit.where = "order";
         hit.order = (long)t;
         hit.ticket = (long)t;
         hit.volume = OrderGetDouble(ORDER_VOLUME_CURRENT);
         return true;
        }
     }
   datetime to = TimeCurrent() + 86400;
   datetime from = to - (datetime)((long)InpHistoryLookbackDays * 86400 + 86400);
   if(!HistorySelect(from, to))
      return false;
   int deals = HistoryDealsTotal();
   for(int i = deals - 1; i >= 0; i--)
     {
      ulong t = HistoryDealGetTicket(i);
      if(t == 0 || HistoryDealGetInteger(t, DEAL_MAGIC) != InpMagicNumber)
         continue;
      if(CommentMatches(HistoryDealGetString(t, DEAL_COMMENT), comment))
        {
         hit.found = true;
         hit.where = "deal";
         hit.deal = (long)t;
         hit.ticket = (long)t;
         hit.order = HistoryDealGetInteger(t, DEAL_ORDER);
         hit.position_id = HistoryDealGetInteger(t, DEAL_POSITION_ID);
         hit.volume = HistoryDealGetDouble(t, DEAL_VOLUME);
         return true;
        }
     }
   int orders = HistoryOrdersTotal();
   for(int i = orders - 1; i >= 0; i--)
     {
      ulong t = HistoryOrderGetTicket(i);
      if(t == 0 || HistoryOrderGetInteger(t, ORDER_MAGIC) != InpMagicNumber)
         continue;
      long st = HistoryOrderGetInteger(t, ORDER_STATE);
      if(st != ORDER_STATE_FILLED && st != ORDER_STATE_PARTIAL)
         continue;
      if(CommentMatches(HistoryOrderGetString(t, ORDER_COMMENT), comment))
        {
         hit.found = true;
         hit.where = "history_order";
         hit.order = (long)t;
         hit.ticket = (long)t;
         hit.position_id = HistoryOrderGetInteger(t, ORDER_POSITION_ID);
         hit.volume = HistoryOrderGetDouble(t, ORDER_VOLUME_INITIAL) - HistoryOrderGetDouble(t, ORDER_VOLUME_CURRENT);
         return true;
        }
     }
   return true;
  }

// 0: no outbox record; -1: a dead record (rejected / cancelled / expired, nothing filled: a retry may go); 1: a live record
// (or one that cannot be read: fail closed) which is never overwritten.
int OutboxState(const string comment)
  {
   string path = OutboxPath(comment);
   if(!FileIsExist(path, FILE_COMMON))
      return 0;
   string text = "", why = "";
   if(!ReadAsciiFile(path, MAX_COMMAND_BYTES, text, why))
      return 1;
   CJsonObject o;
   if(!o.Parse(text))
      return 1;
   string st = "";
   double filled = 0.0;
   if(!o.GetString("status", st) || !o.GetDecimal("volume_filled", filled))
      return 1;
   StringToLower(st);
   if((st == "rejected" || st == "cancelled" || st == "canceled" || st == "expired") && filled == 0.0)
      return -1;
   return 1;
  }

// The record Mt5BridgeTransport.lookup / normalize_mt5_result reads: comment, int retcode, status, exact-text volume_filled,
// order / deal / position_ticket as ints.
bool WriteOutbox(const string comment, const string cloid, const string status, const long retcode, const string reason,
                 const double volume_filled, const int vdig, const long order, const long deal, const long position_ticket,
                 const double price, const int pdig, const double slippage_points)
  {
   string j = "{" + JStr("schema") + ":" + JStr(APEX_OUTBOX_SCHEMA)
              + "," + JStr("comment") + ":" + JStr(comment)
              + "," + JStr("cloid") + ":" + JStr(cloid)
              + "," + JStr("status") + ":" + JStr(status)
              + "," + JStr("retcode") + ":" + JInt(retcode)
              + "," + JStr("reason") + ":" + JStr(reason)
              + "," + JStr("volume_filled") + ":" + JDec(volume_filled, vdig)
              + "," + JStr("order") + ":" + JTicket(order)
              + "," + JStr("deal") + ":" + JTicket(deal)
              + "," + JStr("position_ticket") + ":" + JTicket(position_ticket)
              + "," + JStr("price") + ":" + (price > 0.0 ? JDec(price, pdig) : "null")
              + "," + JStr("slippage_points") + ":" + JNum(slippage_points, 1)
              + "," + JStr("magic") + ":" + JInt(InpMagicNumber)
              + "," + JStr("ts_ms") + ":" + JInt(PcUtcMs())
              + "}";
   return WriteAtomic(OutboxPath(comment), j);
  }

// A refusal goes to the outbox as a dead record unless a live record already holds the comment (never overwrite a fill).
void OutboxRefusal(const string comment, const string cloid, const string reason)
  {
   if(!ValidComment(comment) || OutboxState(comment) == 1)
      return;
   WriteOutbox(comment, cloid, "rejected", 0, reason, 0.0, 2, 0, 0, 0, 0.0, 2, 0.0);
  }

// MT5 retcode -> rail status (MT5_RETCODES in deribit_mt5_pred_transports.py). A timeout, lost connection or a send with no
// answer may have reached the server: "unknown" is not dead, so the rail never resends it blind.
string StatusForRetcode(const uint rc)
  {
   if(rc == TRADE_RETCODE_DONE)
      return "filled";
   if(rc == TRADE_RETCODE_DONE_PARTIAL)
      return "partially_filled";
   if(rc == TRADE_RETCODE_PLACED)
      return "placed";
   if(rc == 0 || rc == TRADE_RETCODE_TIMEOUT || rc == TRADE_RETCODE_CONNECTION)
      return "unknown";
   return "rejected";
  }

long PositionIdOfDeal(const ulong deal)
  {
   if(deal == 0 || !HistoryDealSelect(deal))
      return 0;
   return HistoryDealGetInteger(deal, DEAL_POSITION_ID);
  }

//+------------------------------------------------------------------+
//| build_mt5_command arguments                                       |
//+------------------------------------------------------------------+
bool ParseDealArgs(CJsonObject &a, DealArgs &d, string &why)
  {
   d.cloid = "";
   d.comment = "";
   d.symbol = "";
   d.broker = "";
   d.side = "";
   d.volume = 0.0;
   d.has_sl = false;
   d.sl = 0.0;
   d.has_tp = false;
   d.tp = 0.0;
   d.has_ticket = false;
   d.ticket = 0;
   d.magic = 0;
   d.deviation = 0;
   d.created_ms = 0;
   d.has_expires = false;
   d.expires_ms = 0;
   d.reduce_only = false;
   d.digest = "";
   if(a.Count() != ArraySize(DEAL_ARG_KEYS))
     {
      why = "ARGS_KEYS_INVALID";
      return false;
     }
   for(int i = 0; i < ArraySize(DEAL_ARG_KEYS); i++)
      if(!a.Has(DEAL_ARG_KEYS[i]))
        {
         why = "ARGS_KEYS_INVALID";
         return false;
        }
   string schema = "", action = "";
   if(!a.GetString("schema", schema) || schema != APEX_CMD_SCHEMA)
     {
      why = "ARGS_SCHEMA_MISMATCH";
      return false;
     }
   if(!a.GetString("cloid", d.cloid) || !ValidCloid(d.cloid))
     {
      why = "CLOID_INVALID";
      return false;
     }
   if(!a.GetString("comment", d.comment) || !ValidComment(d.comment))
     {
      why = "MT5_COMMENT_INVALID";
      return false;
     }
   string expect = "";
   if(!ExpectedComment(d.cloid, expect) || expect != d.comment)
     {
      why = "COMMENT_MISMATCH";
      return false;
     }
   if(!a.GetString("action", action) || action != "DEAL")
     {
      why = "MT5_ACTION_UNSUPPORTED";
      return false;
     }
   if(!a.GetString("symbol", d.symbol) || !ValidSymbolText(d.symbol))
     {
      why = "SYMBOL_INVALID";
      return false;
     }
   if(!a.GetString("side", d.side) || (d.side != "BUY" && d.side != "SELL"))
     {
      why = "SIDE_INVALID";
      return false;
     }
   if(!a.GetDecimal("volume", d.volume) || d.volume <= 0.0)
     {
      why = "VOLUME_INVALID";
      return false;
     }
   if(!a.GetBool("reduce_only", d.reduce_only))
     {
      why = "REDUCE_ONLY_NOT_BOOL";
      return false;
     }
   if(!a.GetLong("magic", d.magic) || d.magic < 0)
     {
      why = "MAGIC_INVALID";
      return false;
     }
   if(!a.GetLong("deviation_points", d.deviation) || d.deviation < 0 || d.deviation > MAX_DEVIATION_POINTS)
     {
      why = "DEVIATION_INVALID";
      return false;
     }
   if(!a.GetLong("created_ms", d.created_ms))
     {
      why = "CLOCK_INVALID";
      return false;
     }
   if(a.IsNull("expires_ms"))
      d.has_expires = false;
   else
      if(a.GetLong("expires_ms", d.expires_ms))
         d.has_expires = true;
      else
        {
         why = "CLOCK_INVALID";
         return false;
        }
   if(a.IsNull("sl"))
      d.has_sl = false;
   else
      if(a.GetDecimal("sl", d.sl) && d.sl > 0.0)
         d.has_sl = true;
      else
        {
         why = "SL_INVALID";
         return false;
        }
   if(a.IsNull("tp"))
      d.has_tp = false;
   else
      if(a.GetDecimal("tp", d.tp) && d.tp > 0.0)
         d.has_tp = true;
      else
        {
         why = "TP_INVALID";
         return false;
        }
   if(a.IsNull("position_ticket"))
      d.has_ticket = false;
   else
      if(a.GetLong("position_ticket", d.ticket) && d.ticket > 0)
         d.has_ticket = true;
      else
        {
         why = "POSITION_TICKET_INVALID";
         return false;
        }
   if(!a.GetString("digest", d.digest) || !IsLowerHex(d.digest, 64))
     {
      why = "DIGEST_INVALID";
      return false;
     }
   int idx = SymbolIndex(d.symbol);
   d.broker = idx >= 0 ? g_sym_broker[idx] : d.symbol + InpSymbolSuffix;
   return true;
  }

string StringUpper(const string s)
  {
   string u = s;
   StringToUpper(u);
   return u;
  }

//+------------------------------------------------------------------+
//| op: open (risk-adding). Every gate below must pass.                |
//+------------------------------------------------------------------+
bool OpOpen(CJsonObject &a, string &reason, string &data)
  {
   DealArgs d;
   if(!ParseDealArgs(a, d, reason))
     {
      if(ValidComment(d.comment))
         OutboxRefusal(d.comment, d.cloid, reason);
      return false;
     }
   data = "{" + JStr("comment") + ":" + JStr(d.comment) + "," + JStr("cloid") + ":" + JStr(d.cloid) + "}";
   if(d.reduce_only)
     {
      reason = "OP_ARGS_MISMATCH";
      OutboxRefusal(d.comment, d.cloid, reason);
      return false;
     }
   // ---- lookup first: never send a comment the bridge or the venue has already seen
   if(OutboxState(d.comment) == 1)
     {
      reason = "DUPLICATE";
      return false;
     }
   VenueHit hit;
   if(!VenueLookup(d.comment, hit))
     {
      reason = "LOOKUP_UNAVAILABLE";
      OutboxRefusal(d.comment, d.cloid, reason);
      return false;
     }
   if(hit.found)
     {
      reason = "DUPLICATE";
      WriteOutbox(d.comment, d.cloid, "already_at_venue", 0, "ALREADY_AT_VENUE:" + hit.where, hit.volume, 2, hit.order, hit.deal,
                  hit.position_id, 0.0, 2, 0.0);
      return false;
     }
   // ---- arming, HALT, account, permissions
   string refusal = "";
   if(Halted())
      refusal = "HALTED";
   else
      if(!InpLiveArmed)
         refusal = "NOT_ARMED";
   if(refusal == "")
      refusal = AccountPolicyRefusal();
   if(refusal == "" && !TradePermitted())
      refusal = "AUTOTRADING_DISABLED";
   if(refusal == "" && d.magic != InpMagicNumber)
      refusal = "MAGIC_MISMATCH";
   if(refusal == "" && d.has_ticket)
      refusal = "OPENING_TAKES_NO_TICKET";
   if(refusal == "" && !d.has_sl)
      refusal = "OPENING_NEEDS_STOP_LOSS";
   long now = PcUtcMs();
   if(refusal == "" && !d.has_expires)
      refusal = "OPENING_NEEDS_EXPIRY";
   if(refusal == "" && now > d.expires_ms)
      refusal = "COMMAND_EXPIRED";
   int idx = SymbolIndex(d.symbol);
   if(refusal == "" && idx < 0)
      refusal = "SYMBOL_NOT_ALLOWLISTED";
   if(refusal == "" && !g_sym_ok[idx])
      refusal = "SYMBOL_UNAVAILABLE";
   if(refusal != "")
     {
      reason = refusal;
      OutboxRefusal(d.comment, d.cloid, reason);
      return false;
     }
   string sym = d.broker;
   bool buy = (d.side == "BUY");
   long tm = SymbolInfoInteger(sym, SYMBOL_TRADE_MODE);
   if(tm != SYMBOL_TRADE_MODE_FULL && !(buy && tm == SYMBOL_TRADE_MODE_LONGONLY) && !(!buy && tm == SYMBOL_TRADE_MODE_SHORTONLY))
      refusal = "SYMBOL_TRADE_DISABLED";
   // ---- quote: sane, fresh (server clock vs server clock), tight
   MqlTick tick;
   ZeroMemory(tick);
   int digits = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
   double point = SymbolInfoDouble(sym, SYMBOL_POINT);
   double tick_size = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE);
   if(tick_size <= 0.0)
      tick_size = point;
   if(refusal == "" && (!SymbolInfoTick(sym, tick) || tick.bid <= 0.0 || tick.ask < tick.bid || point <= 0.0))
      refusal = "QUOTE_INVALID";
   if(refusal == "" && (long)(TimeTradeServer() - tick.time) > (long)InpMaxQuoteAgeSec)
      refusal = "QUOTE_STALE";
   double spread_points = 0.0;
   if(refusal == "")
     {
      spread_points = MathRound((tick.ask - tick.bid) / point);
      if(spread_points > (double)InpMaxSpreadPoints)
         refusal = "SPREAD_TOO_WIDE";
     }
   // ---- lots: DOWN onto the volume step, never up; then min / max / InpMaxLotsPerOrder
   double vstep = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
   double vmin = SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN);
   double vmax = SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX);
   int vdig = vstep > 0.0 ? StepDigits(vstep) : 2;
   double lots = 0.0;
   if(refusal == "")
     {
      if(vstep <= 0.0)
         refusal = "VOLUME_STEP_UNKNOWN";
      else
        {
         lots = NormalizeDouble(FloorStep(d.volume, vstep), vdig);
         if(lots <= 0.0 || lots < vmin)
            refusal = "BELOW_MIN_LOT";
         else
            if(lots > InpMaxLotsPerOrder + 1e-12 || (vmax > 0.0 && lots > vmax + 1e-12))
               refusal = "ABOVE_MAX_LOT";
        }
     }
   // ---- server-side stop loss: mandatory, beyond the closing price (BUY: SL < bid, SELL: SL > ask), moved onto the tick
   //      grid TOWARD the entry (tighter, never wider). Optional TP on the other side, outside the quote.
   double sl = 0.0, tp = 0.0;
   if(refusal == "")
     {
      sl = NormalizeDouble(buy ? CeilStep(d.sl, tick_size) : FloorStep(d.sl, tick_size), digits);
      if(buy ? !(sl < tick.bid) : !(sl > tick.ask))
         refusal = "STOP_LOSS_INVERTED";
     }
   double stops = (double)SymbolInfoInteger(sym, SYMBOL_TRADE_STOPS_LEVEL) * point;
   if(refusal == "" && stops > 0.0 && (buy ? (tick.bid - sl) < stops : (sl - tick.ask) < stops))
      refusal = "STOP_LOSS_INSIDE_STOPS_LEVEL";
   if(refusal == "" && d.has_tp)
     {
      tp = NormalizeDouble(buy ? FloorStep(d.tp, tick_size) : CeilStep(d.tp, tick_size), digits);
      if(buy ? !(tp > tick.ask) : !(tp < tick.bid))
         refusal = "TAKE_PROFIT_INVERTED";
      else
         if(stops > 0.0 && (buy ? (tp - tick.ask) < stops : (tick.bid - tp) < stops))
            refusal = "TAKE_PROFIT_INSIDE_STOPS_LEVEL";
     }
   double price = buy ? tick.ask : tick.bid;
   if(refusal == "")
     {
      double margin = 0.0;
      if(!OrderCalcMargin(buy ? ORDER_TYPE_BUY : ORDER_TYPE_SELL, sym, lots, price, margin))
         refusal = "MARGIN_CALC_FAILED";
      else
         if(margin > AccountInfoDouble(ACCOUNT_MARGIN_FREE))
            refusal = "INSUFFICIENT_MARGIN";
     }
   if(refusal != "")
     {
      reason = refusal;
      OutboxRefusal(d.comment, d.cloid, reason);
      return false;
     }
   // ---- send once
   long dev = d.deviation < (long)InpMaxSlippagePoints ? d.deviation : (long)InpMaxSlippagePoints;
   MqlTradeRequest req;
   MqlTradeResult res;
   ZeroMemory(req);
   ZeroMemory(res);
   req.action = TRADE_ACTION_DEAL;
   req.symbol = sym;
   req.volume = lots;
   req.type = buy ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   req.price = price;
   req.sl = sl;
   req.tp = d.has_tp ? tp : 0.0;
   req.deviation = (ulong)dev;
   req.magic = (ulong)InpMagicNumber;
   req.comment = d.comment;
   req.type_filling = FillingFor(sym);
   req.type_time = ORDER_TIME_GTC;
   if(!g_trade.OrderSend(req, res) && res.retcode == 0)
      PrintFormat("APEX bridge: open %s: OrderSend returned no retcode (error %d): recorded as unknown", d.comment, GetLastError());
   string status = StatusForRetcode(res.retcode);
   double filled = (status == "filled" || status == "partially_filled") ? res.volume : 0.0;
   double slip = 0.0;
   if(filled > 0.0 && res.price > 0.0)
      slip = MathAbs(res.price - price) / point;
   long pos_id = PositionIdOfDeal(res.deal);
   string why = res.comment;
   if(slip > (double)InpMaxSlippagePoints)
      why = "SLIPPAGE_EXCEEDED " + why;
   WriteOutbox(d.comment, d.cloid, status, (long)res.retcode, why, filled, vdig, (long)res.order, (long)res.deal, pos_id,
               res.price, digits, slip);
   data = "{" + JStr("comment") + ":" + JStr(d.comment) + "," + JStr("cloid") + ":" + JStr(d.cloid)
          + "," + JStr("status") + ":" + JStr(status) + "," + JStr("retcode") + ":" + JInt((long)res.retcode)
          + "," + JStr("volume_requested") + ":" + JDec(d.volume, 8) + "," + JStr("volume_sent") + ":" + JDec(lots, vdig)
          + "," + JStr("volume_filled") + ":" + JDec(filled, vdig) + "," + JStr("price") + ":" + JDec(res.price, digits)
          + "," + JStr("sl") + ":" + JDec(sl, digits) + "," + JStr("tp") + ":" + (d.has_tp ? JDec(tp, digits) : "null")
          + "," + JStr("spread_points") + ":" + JNum(spread_points, 0) + "," + JStr("slippage_points") + ":" + JNum(slip, 1)
          + "," + JStr("position_ticket") + ":" + JTicket(pos_id) + "}";
   reason = status == "filled" || status == "partially_filled" || status == "placed" ? "" : "SEND_" + StringUpper(status);
   return reason == "";
  }

//+------------------------------------------------------------------+
//| op: reduce_only. Never blocked by arming, HALT, spread, quote age  |
//| or expiry; only a deal that could ADD risk is refused.             |
//+------------------------------------------------------------------+
bool OpReduce(CJsonObject &a, string &reason, string &data)
  {
   DealArgs d;
   if(!ParseDealArgs(a, d, reason))
     {
      if(ValidComment(d.comment))
         OutboxRefusal(d.comment, d.cloid, reason);
      return false;
     }
   data = "{" + JStr("comment") + ":" + JStr(d.comment) + "," + JStr("cloid") + ":" + JStr(d.cloid) + "}";
   if(!d.reduce_only)
     {
      reason = "OP_ARGS_MISMATCH";
      OutboxRefusal(d.comment, d.cloid, reason);
      return false;
     }
   if(OutboxState(d.comment) == 1)
     {
      reason = "DUPLICATE";
      return false;
     }
   VenueHit hit;
   if(VenueLookup(d.comment, hit) && hit.found)
     {
      reason = "DUPLICATE";
      WriteOutbox(d.comment, d.cloid, "already_at_venue", 0, "ALREADY_AT_VENUE:" + hit.where, hit.volume, 2, hit.order, hit.deal,
                  hit.position_id, 0.0, 2, 0.0);
      return false;
     }
   // ---- the position: by ticket (required on a hedging account, where a ticketless deal would OPEN a position)
   bool selected = false;
   if(d.has_ticket)
      selected = PositionSelectByTicket((ulong)d.ticket);
   else
      if(IsHedging())
        {
         reason = "REDUCE_NEEDS_POSITION_TICKET";
         OutboxRefusal(d.comment, d.cloid, reason);
         return false;
        }
      else
         selected = PositionSelect(d.broker);
   if(!selected)
     {
      reason = "NOTHING_TO_REDUCE";
      OutboxRefusal(d.comment, d.cloid, reason);
      return false;
     }
   ulong ticket = (ulong)PositionGetInteger(POSITION_TICKET);
   string psym = PositionGetString(POSITION_SYMBOL);
   long ptype = PositionGetInteger(POSITION_TYPE);
   double pvol = PositionGetDouble(POSITION_VOLUME);
   string refusal = "";
   if(PositionGetInteger(POSITION_MAGIC) != InpMagicNumber)
      refusal = "POSITION_NOT_OURS";
   else
      if(psym != d.broker && psym != d.symbol)
         refusal = "SYMBOL_MISMATCH";
      else
         if((ptype == POSITION_TYPE_BUY && d.side != "SELL") || (ptype == POSITION_TYPE_SELL && d.side != "BUY"))
            refusal = "SIDE_WOULD_ADD_RISK";
   double vstep = SymbolInfoDouble(psym, SYMBOL_VOLUME_STEP);
   int vdig = vstep > 0.0 ? StepDigits(vstep) : 2;
   double lots = vstep > 0.0 ? NormalizeDouble(FloorStep(MathMin(d.volume, pvol), vstep), vdig) : 0.0;
   if(refusal == "" && lots <= 0.0)
      refusal = "NOTHING_TO_REDUCE";
   if(refusal != "")
     {
      reason = refusal;
      OutboxRefusal(d.comment, d.cloid, reason);
      return false;
     }
   bool sell = (d.side == "SELL");
   int digits = (int)SymbolInfoInteger(psym, SYMBOL_DIGITS);
   long dev = d.deviation > (long)InpMaxSlippagePoints ? d.deviation : (long)InpMaxSlippagePoints;
   MqlTradeResult res;
   ZeroMemory(res);
   for(int attempt = 0; attempt < REDUCE_RETRIES; attempt++)
     {
      MqlTick tick;
      ZeroMemory(tick);
      if(!SymbolInfoTick(psym, tick))
         PrintFormat("APEX bridge: reduce %s: no tick for %s, sending anyway", d.comment, psym);
      MqlTradeRequest req;
      ZeroMemory(req);
      ZeroMemory(res);
      req.action = TRADE_ACTION_DEAL;
      req.position = ticket;
      req.symbol = psym;
      req.volume = lots;
      req.type = sell ? ORDER_TYPE_SELL : ORDER_TYPE_BUY;
      req.price = sell ? tick.bid : tick.ask;
      req.deviation = (ulong)dev;
      req.magic = (ulong)InpMagicNumber;
      req.comment = d.comment;
      req.type_filling = FillingFor(psym);
      req.type_time = ORDER_TIME_GTC;
      if(!g_trade.OrderSend(req, res) && res.retcode == 0)
         PrintFormat("APEX bridge: reduce %s: OrderSend returned no retcode (error %d)", d.comment, GetLastError());
      if(res.retcode != TRADE_RETCODE_REQUOTE && res.retcode != TRADE_RETCODE_PRICE_CHANGED && res.retcode != TRADE_RETCODE_PRICE_OFF)
         break;
     }
   string status = StatusForRetcode(res.retcode);
   double filled = (status == "filled" || status == "partially_filled") ? res.volume : 0.0;
   WriteOutbox(d.comment, d.cloid, status, (long)res.retcode, res.comment, filled, vdig, (long)res.order, (long)res.deal,
               (long)ticket, res.price, digits, 0.0);
   data = "{" + JStr("comment") + ":" + JStr(d.comment) + "," + JStr("cloid") + ":" + JStr(d.cloid)
          + "," + JStr("status") + ":" + JStr(status) + "," + JStr("retcode") + ":" + JInt((long)res.retcode)
          + "," + JStr("volume_filled") + ":" + JDec(filled, vdig) + "," + JStr("position_ticket") + ":" + JTicket((long)ticket) + "}";
   reason = status == "filled" || status == "partially_filled" || status == "placed" ? "" : "SEND_" + StringUpper(status);
   return reason == "";
  }

//+------------------------------------------------------------------+
//| close_all_flatten / FLATTEN file: close every InpMagicNumber       |
//| position and delete its pending orders. Never gated by arming,     |
//| HALT, spread or quotes. Retried each timer tick until nothing of   |
//| ours is left. Latches HALT until the EA is reloaded.               |
//+------------------------------------------------------------------+
int OwnExposure(void)
  {
   int n = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t != 0 && PositionGetInteger(POSITION_MAGIC) == InpMagicNumber)
         n++;
     }
   for(int i = OrdersTotal() - 1; i >= 0; i--)
     {
      ulong t = OrderGetTicket(i);
      if(t != 0 && OrderGetInteger(ORDER_MAGIC) == InpMagicNumber)
         n++;
     }
   return n;
  }

int FlattenAll(int &closed)
  {
   closed = 0;
   g_trade.SetDeviationInPoints((ulong)InpFlattenDeviationPoints);
   for(int i = OrdersTotal() - 1; i >= 0; i--)
     {
      ulong t = OrderGetTicket(i);
      if(t == 0 || OrderGetInteger(ORDER_MAGIC) != InpMagicNumber)
         continue;
      if(!g_trade.OrderDelete(t))
         PrintFormat("APEX bridge: flatten could not delete order %I64u (retcode %u)", t, g_trade.ResultRetcode());
     }
   for(int i = PositionsTotal() - 1; i >= 0; i--)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagicNumber)
         continue;
      g_trade.SetTypeFillingBySymbol(PositionGetString(POSITION_SYMBOL));
      if(g_trade.PositionClose(t, (ulong)InpFlattenDeviationPoints))
        {
         uint rc = g_trade.ResultRetcode();
         if(rc == TRADE_RETCODE_DONE || rc == TRADE_RETCODE_DONE_PARTIAL || rc == TRADE_RETCODE_PLACED)
            closed++;
        }
     }
   g_trade.SetDeviationInPoints((ulong)InpMaxSlippagePoints);
   g_cnt_flatten_closes += closed;
   return OwnExposure();
  }

void RunFlatten(const bool force)
  {
   ulong now = GetTickCount64();
   if(!force && g_last_flatten_try != 0 && now - g_last_flatten_try < 1000)
      return;
   g_last_flatten_try = now;
   if(OwnExposure() == 0)
     {
      g_flatten_cmd_active = false;
      return;
     }
   int closed = 0;
   int left = FlattenAll(closed);
   if(left == 0)
      g_flatten_cmd_active = false;
   else
      PrintFormat("APEX bridge: flatten closed %d, %d of ours still open: retrying", closed, left);
  }

void LatchHalt(const string why)
  {
   if(!g_halt_latched)
      PrintFormat("APEX bridge: HALT latched (%s): no openings until the EA is reloaded", why);
   g_halt_latched = true;
   g_halt_reason = why;
  }

bool OpFlatten(string &reason, string &data)
  {
   LatchHalt("FLATTEN_COMMAND");
   g_flatten_cmd_active = true;
   int closed = 0;
   int left = (OwnExposure() == 0) ? 0 : FlattenAll(closed);
   if(left == 0)
      g_flatten_cmd_active = false;
   g_last_flatten_try = GetTickCount64();
   data = "{" + JStr("closed") + ":" + JInt(closed) + "," + JStr("remaining") + ":" + JInt(left) + "," + JStr("halt_latched") + ":true}";
   reason = left == 0 ? "" : "FLATTEN_PENDING";
   return true;
  }

void RefreshRiskFiles(void)
  {
   g_halt_file = FileIsExist(HaltPath(), FILE_COMMON);
   bool fl = FileIsExist(FlattenPath(), FILE_COMMON);
   if(fl && !g_flatten_file)
     {
      LatchHalt("FLATTEN_FILE");
      RunFlatten(true);
     }
   g_flatten_file = fl;
  }

//+------------------------------------------------------------------+
//| Read-only ops                                                     |
//+------------------------------------------------------------------+
string PositionsJson(int &foreign)
  {
   foreign = 0;
   string out = "[";
   int k = 0;
   for(int i = 0; i < PositionsTotal(); i++)
     {
      ulong t = PositionGetTicket(i);
      if(t == 0)
         continue;
      if(PositionGetInteger(POSITION_MAGIC) != InpMagicNumber)
        {
         foreign++;
         continue;
        }
      string sym = PositionGetString(POSITION_SYMBOL);
      int dg = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
      double vs = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
      int vd = vs > 0.0 ? StepDigits(vs) : 2;
      if(k++ > 0)
         out += ",";
      out += "{" + JStr("ticket") + ":" + JInt((long)t)
             + "," + JStr("symbol") + ":" + JStr(CanonOfBroker(sym))
             + "," + JStr("broker_symbol") + ":" + JStr(sym)
             + "," + JStr("side") + ":" + JStr(PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY ? "BUY" : "SELL")
             + "," + JStr("volume") + ":" + JDec(PositionGetDouble(POSITION_VOLUME), vd)
             + "," + JStr("price_open") + ":" + JDec(PositionGetDouble(POSITION_PRICE_OPEN), dg)
             + "," + JStr("sl") + ":" + JDec(PositionGetDouble(POSITION_SL), dg)
             + "," + JStr("tp") + ":" + JDec(PositionGetDouble(POSITION_TP), dg)
             + "," + JStr("profit") + ":" + JNum(PositionGetDouble(POSITION_PROFIT), 2)
             + "," + JStr("swap") + ":" + JNum(PositionGetDouble(POSITION_SWAP), 2)
             + "," + JStr("comment") + ":" + JStr(PositionGetString(POSITION_COMMENT))
             + "," + JStr("position_id") + ":" + JInt(PositionGetInteger(POSITION_IDENTIFIER)) + "}";
     }
   return out + "]";
  }

string AccountJson(void)
  {
   return JStr("account_mode") + ":" + JStr(AccountModeName())
          + "," + JStr("trade_mode") + ":" + JStr(AccountModeName())
          + "," + JStr("margin_mode") + ":" + JStr(MarginModeName())
          + "," + JStr("currency") + ":" + JStr(AccountInfoString(ACCOUNT_CURRENCY))
          + "," + JStr("company") + ":" + JStr(AccountInfoString(ACCOUNT_COMPANY))
          + "," + JStr("server") + ":" + JStr(AccountInfoString(ACCOUNT_SERVER))
          + "," + JStr("leverage") + ":" + JInt(AccountInfoInteger(ACCOUNT_LEVERAGE))
          + "," + JStr("equity") + ":" + JNum(AccountInfoDouble(ACCOUNT_EQUITY), 2)
          + "," + JStr("balance") + ":" + JNum(AccountInfoDouble(ACCOUNT_BALANCE), 2)
          + "," + JStr("margin") + ":" + JNum(AccountInfoDouble(ACCOUNT_MARGIN), 2)
          + "," + JStr("free_margin") + ":" + JNum(AccountInfoDouble(ACCOUNT_MARGIN_FREE), 2)
          + "," + JStr("margin_level") + ":" + JNum(AccountInfoDouble(ACCOUNT_MARGIN_LEVEL), 2)
          + "," + JStr("live_armed") + ":" + JBool(InpLiveArmed)
          + "," + JStr("require_real_account") + ":" + JBool(InpRequireRealAccount)
          + "," + JStr("halted") + ":" + JBool(Halted())
          + "," + JStr("halt_reason") + ":" + JStr(HaltReason())
          + "," + JStr("trade_allowed") + ":" + JBool(TradePermitted());
  }

bool OpOrderLookup(CJsonObject &a, string &reason, string &data)
  {
   string comment = "", cloid = "";
   if(a.Count() != 1)
     {
      reason = "ARGS_KEYS_INVALID";
      return false;
     }
   if(a.GetString("cloid", cloid))
     {
      if(!ExpectedComment(cloid, comment))
        {
         reason = "CLOID_INVALID";
         return false;
        }
     }
   else
      if(!a.GetString("comment", comment) || !ValidComment(comment))
        {
         reason = "MT5_COMMENT_INVALID";
         return false;
        }
   VenueHit hit;
   bool readable = VenueLookup(comment, hit);
   string outbox = "null";
   if(FileIsExist(OutboxPath(comment), FILE_COMMON))
     {
      string text = "", why = "";
      CJsonObject o;
      if(ReadAsciiFile(OutboxPath(comment), MAX_COMMAND_BYTES, text, why) && o.Parse(text))
         outbox = text;
     }
   data = "{" + JStr("comment") + ":" + JStr(comment)
          + "," + JStr("history_readable") + ":" + JBool(readable)
          + "," + JStr("found") + ":" + JBool(hit.found)
          + "," + JStr("where") + ":" + JStr(hit.where)
          + "," + JStr("ticket") + ":" + JTicket(hit.ticket)
          + "," + JStr("order") + ":" + JTicket(hit.order)
          + "," + JStr("deal") + ":" + JTicket(hit.deal)
          + "," + JStr("position_ticket") + ":" + JTicket(hit.position_id)
          + "," + JStr("volume") + ":" + JDec(hit.volume, 8)
          + "," + JStr("outbox") + ":" + outbox + "}";
   reason = readable ? "" : "LOOKUP_UNAVAILABLE";
   return readable;
  }

//+------------------------------------------------------------------+
//| Command intake: read, consume, authenticate, then dispatch         |
//+------------------------------------------------------------------+
void WriteResult(const string nonce, const string op, const bool ok, const string reason, const string data)
  {
   if(!IsLowerHex(nonce, NONCE_HEX_LEN))
      return;
   string path = ResultPath(nonce);
   if(FileIsExist(path, FILE_COMMON))
      return;
   string j = "{" + JStr("schema") + ":" + JStr(APEX_RESULT_SCHEMA)
              + "," + JStr("nonce") + ":" + JStr(nonce)
              + "," + JStr("op") + ":" + JStr(op)
              + "," + JStr("ok") + ":" + JBool(ok)
              + "," + JStr("reason") + ":" + JStr(reason)
              + "," + JStr("ts_ms") + ":" + JInt(PcUtcMs())
              + "," + JStr("live_armed") + ":" + JBool(InpLiveArmed)
              + "," + JStr("data") + ":" + (data == "" ? "null" : data) + "}";
   WriteAtomic(path, j);
  }

void Finish(const string nonce, const string op, const bool ok, const string reason, const string data, const bool auth_failure)
  {
   if(ok)
      g_cnt_ok++;
   else
      g_cnt_refused++;
   if(auth_failure)
      g_cnt_auth_fail++;
   g_last_op = op;
   g_last_ok = ok;
   g_last_reason = reason;
   g_last_nonce = nonce;
   WriteResult(nonce, op, ok, reason, data);
   if(!ok)
      PrintFormat("APEX bridge: %s refused: %s", op == "" ? "command" : op, reason);
  }

bool IsKnownOp(const string op)
  {
   return op == "open" || op == "reduce_only" || op == "close_all_flatten" || op == "order_lookup" || op == "account_summary"
          || op == "positions_list";
  }

void HandleCommandFile(const string fname)
  {
   string path = CommandsDir() + "\\" + fname;
   string text = "", why = "";
   bool read_ok = ReadAsciiFile(path, MAX_COMMAND_BYTES, text, why);
   FileDelete(path, FILE_COMMON);              // consumed once, whatever happens next
   if(!read_ok)
     {
      Finish("", "", false, why, "", false);
      return;
     }
   CJsonObject env;
   if(!env.Parse(text))
     {
      Finish("", "", false, env.Error(), "", false);
      return;
     }
   string nonce = "";
   if(!env.GetString("nonce", nonce) || !IsLowerHex(nonce, NONCE_HEX_LEN))
     {
      Finish("", "", false, "NONCE_INVALID", "", true);
      return;
     }
   bool shape = env.Count() == ArraySize(ENVELOPE_KEYS);
   for(int i = 0; shape && i < ArraySize(ENVELOPE_KEYS); i++)
      shape = env.Has(ENVELOPE_KEYS[i]);
   string schema = "", op = "", ts_raw = "", args_raw = "", mac = "";
   if(!shape || !env.GetString("schema", schema) || schema != APEX_BRIDGE_SCHEMA || !env.GetString("op", op)
      || env.TypeOf("ts_ms") != JT_NUMBER || !env.GetRaw("ts_ms", ts_raw) || !IsIntText(ts_raw)
      || env.TypeOf("args") != JT_OBJECT || !env.GetRaw("args", args_raw)
      || !env.GetString("hmac_sha256", mac) || !IsLowerHex(mac, HMAC_HEX_LEN))
     {
      Finish(nonce, op, false, "ENVELOPE_INVALID", "", true);
      return;
     }
   // ---- 1. HMAC over the exact bytes read
   if(!g_auth_ready)
     {
      Finish(nonce, op, false, "AUTH_SECRET_MISSING", "", true);
      return;
     }
   string msg = APEX_BRIDGE_SCHEMA + "\n" + op + "\n" + ts_raw + "\n" + nonce + "\n" + args_raw;
   string expect = HmacHexOfText(g_secret, msg);
   if(StringLen(expect) != HMAC_HEX_LEN || !DigestEqual(expect, mac))
     {
      Finish(nonce, op, false, "AUTH_HMAC_INVALID", "", true);
      return;
     }
   // ---- 2. freshness on this PC's clock
   long ts = StringToInteger(ts_raw);
   long now = PcUtcMs();
   if(now - ts > InpMaxCommandAgeMs)
     {
      Finish(nonce, op, false, "AUTH_STALE", "", true);
      return;
     }
   if(ts - now > CLOCK_SLACK_MS)
     {
      Finish(nonce, op, false, "AUTH_FUTURE", "", true);
      return;
     }
   if(ts < g_init_ms)
     {
      Finish(nonce, op, false, "AUTH_BEFORE_START", "", true);
      return;
     }
   // ---- 3. replay
   if(NonceSeen(nonce))
     {
      Finish(nonce, op, false, "AUTH_REPLAY", "", true);
      return;
     }
   if(!NonceRemember(nonce, ts, now))
     {
      Finish(nonce, op, false, "AUTH_NONCE_RING_FULL", "", true);
      return;
     }
   // ---- authenticated: dispatch
   CJsonObject args;
   if(!args.Parse(args_raw))
     {
      Finish(nonce, op, false, "ARGS_" + args.Error(), "", false);
      return;
     }
   string reason = "", data = "";
   bool ok = false;
   if(!IsKnownOp(op))
      reason = "OP_UNKNOWN";
   else
      if(op == "close_all_flatten")
         ok = OpFlatten(reason, data);
      else
         if(op == "reduce_only")
            ok = OpReduce(args, reason, data);
         else
            if(op == "open")
               ok = OpOpen(args, reason, data);
            else
               if(op == "order_lookup")
                  ok = OpOrderLookup(args, reason, data);
               else
                  if(op == "account_summary")
                    {
                     data = "{" + AccountJson() + "}";
                     ok = true;
                    }
                  else
                     if(op == "positions_list")
                       {
                        int foreign = 0;
                        string pos = PositionsJson(foreign);
                        data = "{" + JStr("positions") + ":" + pos + "," + JStr("foreign_positions") + ":" + JInt(foreign) + "}";
                        ok = true;
                       }
   Finish(nonce, op, ok, reason, data, false);
  }

void ProcessCommands(void)
  {
   string names[];
   int n = ListFiles(CommandsDir() + "\\cmd_*.json", names, InpMaxCommandsPerTick);
   for(int i = 0; i < n; i++)
     {
      if(!StartsWith(names[i], "cmd_") || !EndsWith(names[i], ".json"))
         continue;
      HandleCommandFile(names[i]);
     }
  }

// Mt5BridgeTransport inbox commands carry no HMAC: never executed. Each is answered with a dead "rejected" outbox record (so the
// rail's lookup resolves instead of waiting) and removed. A live record for the same comment is never overwritten.
void ProcessLegacyInbox(void)
  {
   string names[];
   int n = ListFiles(Root() + "\\inbox\\*.json", names, InpMaxCommandsPerTick);
   for(int i = 0; i < n; i++)
     {
      if(!EndsWith(names[i], ".json"))
         continue;
      string stem = StringSubstr(names[i], 0, StringLen(names[i]) - 5);
      if(!ValidComment(stem))
         continue;
      OutboxRefusal(stem, "", "UNSIGNED_COMMAND_REFUSED");
      FileDelete(Root() + "\\inbox\\" + names[i], FILE_COMMON);
     }
  }

//+------------------------------------------------------------------+
//| Heartbeat (apex.mt5_live_bridge.v1)                                |
//+------------------------------------------------------------------+
string SymbolsJson(void)
  {
   string out = "{";
   for(int i = 0; i < ArraySize(g_sym_canon); i++)
     {
      string sym = g_sym_broker[i];
      MqlTick tick;
      bool have = g_sym_ok[i] && SymbolInfoTick(sym, tick);
      int dg = (int)SymbolInfoInteger(sym, SYMBOL_DIGITS);
      double pt = SymbolInfoDouble(sym, SYMBOL_POINT);
      double vs = SymbolInfoDouble(sym, SYMBOL_VOLUME_STEP);
      if(i > 0)
         out += ",";
      out += JStr(g_sym_canon[i]) + ":{" + JStr("broker_symbol") + ":" + JStr(sym)
             + "," + JStr("available") + ":" + JBool(g_sym_ok[i])
             + "," + JStr("bid") + ":" + (have ? JNum(tick.bid, dg) : "null")
             + "," + JStr("ask") + ":" + (have ? JNum(tick.ask, dg) : "null")
             + "," + JStr("spread_points") + ":" + (have && pt > 0.0 ? JNum(MathRound((tick.ask - tick.bid) / pt), 0) : "null")
             + "," + JStr("tick_time_msc") + ":" + (have ? JInt((long)tick.time_msc) : "null")
             + "," + JStr("digits") + ":" + JInt(dg)
             + "," + JStr("point") + ":" + JNum(pt, dg)
             + "," + JStr("volume_step") + ":" + JNum(vs, vs > 0.0 ? StepDigits(vs) : 2)
             + "," + JStr("volume_min") + ":" + JNum(SymbolInfoDouble(sym, SYMBOL_VOLUME_MIN), 2)
             + "," + JStr("volume_max") + ":" + JNum(SymbolInfoDouble(sym, SYMBOL_VOLUME_MAX), 2)
             + "," + JStr("contract_size") + ":" + JNum(SymbolInfoDouble(sym, SYMBOL_TRADE_CONTRACT_SIZE), 2)
             + "," + JStr("stops_level") + ":" + JInt(SymbolInfoInteger(sym, SYMBOL_TRADE_STOPS_LEVEL)) + "}";
     }
   return out + "}";
  }

void PublishHeartbeat(void)
  {
   g_hb_seq++;
   int foreign = 0;
   string pos = PositionsJson(foreign);
   string j = "{" + JStr("schema") + ":" + JStr(APEX_BRIDGE_SCHEMA)
              + "," + JStr("ts_ms") + ":" + JInt(PcUtcMs())
              + "," + JStr("seq") + ":" + JInt(g_hb_seq)
              + "," + JStr("ea_version") + ":" + JStr(APEX_EA_VERSION)
              + "," + JStr("status") + ":" + JStr("running")
              + "," + AccountJson()
              + "," + JStr("magic") + ":" + JInt(InpMagicNumber)
              + "," + JStr("auth_ready") + ":" + JBool(g_auth_ready)
              + "," + JStr("halt_file") + ":" + JBool(g_halt_file)
              + "," + JStr("flatten_file") + ":" + JBool(g_flatten_file)
              + "," + JStr("flatten_active") + ":" + JBool(g_flatten_cmd_active || g_flatten_file)
              + "," + JStr("halt_latched") + ":" + JBool(g_halt_latched)
              + "," + JStr("limits") + ":{" + JStr("max_lots_per_order") + ":" + JNum(InpMaxLotsPerOrder, 2)
              + "," + JStr("max_spread_points") + ":" + JInt(InpMaxSpreadPoints)
              + "," + JStr("max_slippage_points") + ":" + JInt(InpMaxSlippagePoints)
              + "," + JStr("max_command_age_ms") + ":" + JInt(InpMaxCommandAgeMs)
              + "," + JStr("max_quote_age_sec") + ":" + JInt(InpMaxQuoteAgeSec) + "}"
              + "," + JStr("symbols") + ":" + SymbolsJson()
              + "," + JStr("positions") + ":" + pos
              + "," + JStr("foreign_positions") + ":" + JInt(foreign)
              + "," + JStr("counters") + ":{" + JStr("commands_ok") + ":" + JInt(g_cnt_ok)
              + "," + JStr("commands_refused") + ":" + JInt(g_cnt_refused)
              + "," + JStr("auth_failures") + ":" + JInt(g_cnt_auth_fail)
              + "," + JStr("flatten_closes") + ":" + JInt(g_cnt_flatten_closes) + "}"
              + "," + JStr("last_command") + ":{" + JStr("op") + ":" + JStr(g_last_op)
              + "," + JStr("ok") + ":" + JBool(g_last_ok)
              + "," + JStr("reason") + ":" + JStr(g_last_reason)
              + "," + JStr("nonce") + ":" + JStr(g_last_nonce) + "}"
              + "}";
   WriteAtomic(HeartbeatPath(), j);
   if(InpLegacyRootHeartbeat)
      WriteAtomic(LegacyHeartbeatPath(), j);
  }

//+------------------------------------------------------------------+
//| Lifecycle                                                         |
//+------------------------------------------------------------------+
int OnInit(void)
  {
   // ---- account guard first: CONTEST is never allowed; DEMO only when real-account mode is off
   long mode = AccountInfoInteger(ACCOUNT_TRADE_MODE);
   if(mode == ACCOUNT_TRADE_MODE_CONTEST)
     {
      Print("APEX bridge: ACCOUNT_TRADE_MODE_CONTEST refused");
      return INIT_FAILED;
     }
   if(InpRequireRealAccount && mode == ACCOUNT_TRADE_MODE_DEMO)
     {
      Print("APEX bridge: ACCOUNT_TRADE_MODE_DEMO refused (InpRequireRealAccount=true)");
      return INIT_FAILED;
     }
   string policy = AccountPolicyRefusal();
   if(policy != "")
     {
      PrintFormat("APEX bridge: account refused (%s)", policy);
      return INIT_FAILED;
     }
   // ---- inputs
   if(InpMagicNumber <= 0 || InpMaxLotsPerOrder <= 0.0 || InpMaxSpreadPoints <= 0 || InpMaxSlippagePoints < 0
      || InpMaxSlippagePoints > MAX_DEVIATION_POINTS || InpFlattenDeviationPoints < InpMaxSlippagePoints || InpMaxQuoteAgeSec <= 0
      || InpTimerMs < 100 || InpTimerMs > 1000 || InpMaxCommandAgeMs <= 0 || InpMaxCommandAgeMs > MAX_COMMAND_AGE_CAP_MS
      || InpMaxCommandsPerTick < 1 || InpMaxCommandsPerTick > 256 || InpHistoryLookbackDays < 1 || InpHistoryLookbackDays > 3650
      || StringLen(InpBridgeRoot) == 0 || StringFind(InpBridgeRoot, "..") >= 0)
     {
      Print("APEX bridge: an input is out of range");
      return INIT_PARAMETERS_INCORRECT;
     }
   if(!CryptoSelfTest())
     {
      Print("APEX bridge: SHA-256 / HMAC-SHA256 self-test FAILED");
      return INIT_FAILED;
     }
   string why = "";
   if(!InitSymbols(why))
     {
      PrintFormat("APEX bridge: symbols refused (%s)", why);
      return INIT_PARAMETERS_INCORRECT;
     }
   EnsureFolders();
   string source = "";
   if(!LoadSecret(source))
      PrintFormat("APEX bridge: no usable shared secret (%s): every command is refused; heartbeat, HALT and FLATTEN still run",
                  source);
   for(int i = 0; i < NONCE_RING_SIZE; i++)
     {
      g_nonce[i] = "";
      g_nonce_ts[i] = 0;
     }
   g_nonce_next = 0;
   g_init_ms = ((long)TimeGMT() + 1) * 1000;   // a command signed before this instance started is never run
   g_halt_latched = false;
   g_halt_reason = "";
   g_flatten_cmd_active = false;
   g_trade.SetExpertMagicNumber((ulong)InpMagicNumber);
   g_trade.SetDeviationInPoints((ulong)InpMaxSlippagePoints);
   g_trade.SetAsyncMode(false);
   g_trade.SetMarginMode();
   g_trade.LogLevel(LOG_LEVEL_ERRORS);
   if(!EventSetMillisecondTimer(InpTimerMs))
     {
      Print("APEX bridge: timer refused");
      return INIT_FAILED;
     }
   RefreshRiskFiles();
   PublishHeartbeat();
   PrintFormat("APEX bridge %s up: account %s / %s, live_armed=%s, auth=%s, %d symbols", APEX_EA_VERSION, AccountModeName(),
               MarginModeName(), InpLiveArmed ? "true" : "false", g_auth_ready ? "ready" : "MISSING", ArraySize(g_sym_canon));
   return INIT_SUCCEEDED;
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
   // No heartbeat is better than a stale one that still looks fresh: the rail reads a missing heartbeat as "bridge down".
   FileDelete(HeartbeatPath(), FILE_COMMON);
   if(InpLegacyRootHeartbeat)
      FileDelete(LegacyHeartbeatPath(), FILE_COMMON);
   WipeSecret();
   PrintFormat("APEX bridge stopped (reason %d)", reason);
  }

void OnTimer(void)
  {
   RefreshRiskFiles();                            // HALT / FLATTEN checked every tick
   if(g_flatten_file || g_flatten_cmd_active)
      RunFlatten(false);
   ProcessCommands();
   ProcessLegacyInbox();
   PublishHeartbeat();
  }

void OnTick(void)
  {
   // Orders are only sent from commands; a tick only speeds up a pending flatten.
   if(g_flatten_file || g_flatten_cmd_active)
      RunFlatten(false);
  }
//+------------------------------------------------------------------+
