//+------------------------------------------------------------------+
//| GoldSAR.mq5 - stop-and-reverse trailing scalper (APEX gold_sar)  |
//|                                                                  |
//| Research EA for the MT5 Strategy Tester ("Every tick based on    |
//| real ticks") and DEMO accounts only. It refuses to start on a    |
//| real account outside the tester (OnInit returns INIT_FAILED).    |
//|                                                                  |
//| Rule: docs/pending/gold_sar_scalper.md and brief section 2.      |
//| The Python twin is apex/gold_sar/engine.py; both follow the same |
//| order of operations so they can be compared trade by trade.      |
//|                                                                  |
//| Every order event goes to a CSV in MQL5\Files (tester: the       |
//| agent's Files folder): time_msc (server clock), event, ticket,   |
//| side, price, level, bid, ask, spread, slippage vs the trigger.   |
//+------------------------------------------------------------------+
#property copyright "APEX research (paper/demo only)"
#property version   "1.00"

#include <Trade\Trade.mqh>

enum ENUM_TRAIL_MODE { TRAIL_TICK = 0, TRAIL_BAR_CLOSE = 1 };
enum ENUM_SESSIONS   { SESS_ALL = 0, SESS_LONDON_NY = 1 };
enum ENUM_FIRST      { FIRST_BOTH_STOPS = 0, FIRST_MARKET_LAST_CLOSE = 1 };

input double          InpLots               = 0.10;   // fixed lots, never increased
input double          InpInitStop           = 0.30;   // entry fill to initial SL (price)
input double          InpRevGap             = 0.00;   // SL to the opposite stop's entry (price)
input double          InpTrailDist          = 0.30;   // SL distance behind the best price once trailing
input double          InpTrailStart         = 0.30;   // profit (price) before trailing starts
input double          InpTrailStep          = 0.05;   // minimum SL improvement before a modify
input ENUM_TRAIL_MODE InpTrailMode          = TRAIL_TICK;
input double          InpRevSL              = 0.30;   // the resting stop's own SL from its entry (price)
input double          InpMaxSpread          = 0.25;   // no new first entry while the spread is wider (price)
input ENUM_SESSIONS   InpSessions           = SESS_ALL;
input int             InpSessionStartMin    = 420;    // london_ny start, minutes after 00:00 UTC
input int             InpSessionEndMin      = 1200;   // london_ny end, minutes after 00:00 UTC
input int             InpServerUtcOffsetMin = -1;     // server minus UTC in minutes; -1 = use InpServerClockEET
input bool            InpServerClockEET     = false;  // false: New York + 7 h (IC Markets); true: EET with EU DST (MetaQuotes-Demo, measured)
input int             InpNewsBlackoutMin    = 0;      // 0 = off; live/demo only (the tester has no calendar)
input int             InpMaxFlipsPerHour    = 0;      // 0 = off
input double          InpDailyLossCapUSD    = 0.0;    // 0 = off
input double          InpDailyProfitLockUSD = 0.0;    // 0 = off
input ENUM_FIRST      InpFirstEntry         = FIRST_BOTH_STOPS;
input bool            InpRearmAfterStopout  = true;
input int             InpMaxModsPerSec      = 2;      // per order; 0 = off
input long            InpMagic              = 20261126;
input bool            InpLogCsv             = true;
input string          InpCsvName            = "GoldSAR_events.csv";
input bool            InpDumpTicks          = false;  // parity: write every tick the EA sees (time_msc, bid, ask, flags)
input string          InpTickCsvName        = "GoldSAR_ticks.csv";

CTrade   trade;
int      g_csv = INVALID_HANDLE;
int      g_tcsv = INVALID_HANDLE;
double   g_point, g_tick;
int      g_digits;
ulong    g_pos_ticket = 0;      // the position we manage
int      g_pos_side = 0;        // +1 long, -1 short
double   g_entry = 0, g_best = 0, g_best_prev = 0, g_sl = 0;
bool     g_need_init = false;
long     g_adopted_tick = -1;     // the tick a new position was first seen on
datetime g_last_bar = 0;
bool     g_new_bar = false;
long     g_ring_sl[8];
long     g_ring_st[8];
int      g_cur_day = -1;
bool     g_locked = false;
long     g_flat_since = -1;     // tick counter at which we went flat
long     g_tick_no = 0;
double   g_close1 = EMPTY_VALUE, g_close2 = EMPTY_VALUE;
double   g_prev_mid = 0;
double   g_bs_px = 0, g_ss_px = 0;   // last placed buy / sell stop prices (for the double-fill rule)

//+------------------------------------------------------------------+
void Log(const string ev, const ulong ticket, const int side, const double price, const double level, const MqlTick &tk, const double slip)
{
   if(!InpLogCsv || g_csv == INVALID_HANDLE) return;
   FileWrite(g_csv, (long)tk.time_msc, ev, (long)ticket, side, DoubleToString(price, g_digits), DoubleToString(level, g_digits),
             DoubleToString(tk.bid, g_digits), DoubleToString(tk.ask, g_digits), DoubleToString(tk.ask - tk.bid, g_digits), DoubleToString(slip, g_digits));
   FileFlush(g_csv);
}

double RT(const double x) { return NormalizeDouble(MathRound(x / g_tick) * g_tick, g_digits); }

long UtcMs(const long server_ms)
{
   if(InpServerUtcOffsetMin >= 0) return server_ms - (long)InpServerUtcOffsetMin * 60000;
   if(InpServerClockEET)
   {  // EET/EEST: UTC+3 from the last Sunday of March 03:00 to the last Sunday of October 04:00 (server clock), else UTC+2
      MqlDateTime e; TimeToStruct((datetime)(server_ms / 1000), e);
      MqlDateTime q; q.year = e.year; q.mon = 3; q.day = 31; q.hour = 3; q.min = 0; q.sec = 0;
      datetime mar31 = StructToTime(q); MqlDateTime w; TimeToStruct(mar31, w);
      datetime on = mar31 - w.day_of_week * 86400;
      q.mon = 10; q.day = 31; q.hour = 4; datetime oct31 = StructToTime(q); TimeToStruct(oct31, w);
      datetime off = oct31 - w.day_of_week * 86400;
      datetime st = (datetime)(server_ms / 1000);
      return server_ms - (long)((st >= on && st < off) ? 3 : 2) * 3600000;
   }
   // server = New York + 7 h: winter UTC+2, summer UTC+3 (US DST: second Sunday of March to first Sunday of November, 02:00 local)
   MqlDateTime d; TimeToStruct((datetime)(server_ms / 1000 - 7 * 3600), d);
   int y = d.year;
   MqlDateTime m; m.year = y; m.mon = 3; m.day = 1; m.hour = 2; m.min = 0; m.sec = 0;
   datetime mar1 = StructToTime(m); MqlDateTime t1; TimeToStruct(mar1, t1);
   int add_m = (7 - t1.day_of_week) % 7 + 7;           // second Sunday
   datetime dst_on = mar1 + add_m * 86400;
   m.mon = 11; datetime nov1 = StructToTime(m); MqlDateTime t2; TimeToStruct(nov1, t2);
   int add_n = (7 - t2.day_of_week) % 7;               // first Sunday
   datetime dst_off = nov1 + add_n * 86400;
   datetime ny = (datetime)(server_ms / 1000 - 7 * 3600);
   int off_h = (ny >= dst_on && ny < dst_off) ? 3 : 2;
   return server_ms - (long)off_h * 3600000;
}

bool ThrottleOk(long &ring[], const long now_ms)
{
   int k = MathMin(InpMaxModsPerSec, 8);
   if(k <= 0) return true;
   long oldest = ring[0];
   for(int j = 1; j < k; j++) if(ring[j] < oldest) oldest = ring[j];
   return now_ms - oldest >= 1000;
}

void ThrottlePush(long &ring[], const long now_ms)
{
   int k = MathMin(InpMaxModsPerSec, 8);
   if(k <= 0) return;
   int jm = 0;
   for(int j = 1; j < k; j++) if(ring[j] < ring[jm]) jm = j;
   ring[jm] = now_ms;
}

bool TradeOpen(const datetime server_time)
{  // inside one of the symbol's trade sessions (quotes outside them are indicative: the server fills nothing and refuses changes)
   MqlDateTime d; TimeToStruct(server_time, d);
   uint secs = (uint)(server_time % 86400);
   datetime from, to;
   for(uint i = 0; SymbolInfoSessionTrade(_Symbol, (ENUM_DAY_OF_WEEK)d.day_of_week, i, from, to); i++)
      if(secs >= (uint)from && secs < (uint)to) return true;
   return false;
}

int OnInit()
{
   bool tester = (bool)MQLInfoInteger(MQL_TESTER);
   if(!tester && AccountInfoInteger(ACCOUNT_TRADE_MODE) == ACCOUNT_TRADE_MODE_REAL)
   {
      Print("GoldSAR refuses a real account: Strategy Tester and demo only (owner's rule).");
      return INIT_FAILED;
   }
   g_point = SymbolInfoDouble(_Symbol, SYMBOL_POINT);
   g_tick = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   if(g_tick <= 0) g_tick = g_point;
   g_digits = (int)SymbolInfoInteger(_Symbol, SYMBOL_DIGITS);
   trade.SetExpertMagicNumber(InpMagic);
   trade.SetDeviationInPoints(0);
   trade.SetAsyncMode(false);
   ArrayInitialize(g_ring_sl, -1000000000000);
   ArrayInitialize(g_ring_st, -1000000000000);
   if(InpLogCsv)
   {
      g_csv = FileOpen(InpCsvName, FILE_CSV | FILE_WRITE | FILE_SHARE_READ | FILE_ANSI, ',');
      if(g_csv != INVALID_HANDLE)
         FileWrite(g_csv, "time_msc", "event", "ticket", "side", "price", "level", "bid", "ask", "spread", "slip");
   }
   if(InpDumpTicks)
   {
      g_tcsv = FileOpen(InpTickCsvName, FILE_CSV | FILE_WRITE | FILE_SHARE_READ | FILE_ANSI, ',');
      if(g_tcsv != INVALID_HANDLE) FileWrite(g_tcsv, "time_msc", "bid", "ask", "flags");
      int sc = FileOpen("GoldSAR_sessions.csv", FILE_CSV | FILE_WRITE | FILE_ANSI, ',');
      if(sc != INVALID_HANDLE)
      {  // the symbol's trade sessions on the server clock, for the simulator's mask
         FileWrite(sc, "day_of_week", "index", "from_sec", "to_sec");
         datetime from, to;
         for(int dw = 0; dw < 7; dw++)
            for(uint i = 0; SymbolInfoSessionTrade(_Symbol, (ENUM_DAY_OF_WEEK)dw, i, from, to); i++)
               FileWrite(sc, dw, (int)i, (long)from, (long)to);
         FileClose(sc);
      }
   }
   return INIT_SUCCEEDED;
}

void OnDeinit(const int reason)
{
   if(g_csv != INVALID_HANDLE) FileClose(g_csv);
   if(g_tcsv != INVALID_HANDLE) FileClose(g_tcsv);
}

//--- our pending stops
bool FindStop(const ENUM_ORDER_TYPE type, ulong &ticket, double &price)
{
   for(int i = OrdersTotal() - 1; i >= 0; i--)
   {
      ulong t = OrderGetTicket(i);
      if(t == 0) continue;
      if(OrderGetString(ORDER_SYMBOL) != _Symbol || OrderGetInteger(ORDER_MAGIC) != InpMagic) continue;
      if((ENUM_ORDER_TYPE)OrderGetInteger(ORDER_TYPE) != type) continue;
      ticket = t; price = OrderGetDouble(ORDER_PRICE_OPEN);
      return true;
   }
   return false;
}

void CancelAll(const MqlTick &tk)
{
   for(int i = OrdersTotal() - 1; i >= 0; i--)
   {
      ulong t = OrderGetTicket(i);
      if(t == 0) continue;
      if(OrderGetString(ORDER_SYMBOL) != _Symbol || OrderGetInteger(ORDER_MAGIC) != InpMagic) continue;
      double px = OrderGetDouble(ORDER_PRICE_OPEN);
      int side = ((ENUM_ORDER_TYPE)OrderGetInteger(ORDER_TYPE) == ORDER_TYPE_BUY_STOP) ? 1 : -1;
      if(trade.OrderDelete(t)) Log("cancel_stop", t, side, px, px, tk, 0);
   }
}

//--- our positions (a hedging account could hold two; netting holds one)
int CountPositions(ulong &tickets[], int &sides[], datetime &opened[])
{
   int n = 0;
   ArrayResize(tickets, 0); ArrayResize(sides, 0); ArrayResize(opened, 0);
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong t = PositionGetTicket(i);
      if(t == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) != _Symbol || PositionGetInteger(POSITION_MAGIC) != InpMagic) continue;
      ArrayResize(tickets, n + 1); ArrayResize(sides, n + 1); ArrayResize(opened, n + 1);
      tickets[n] = t;
      sides[n] = (PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY) ? 1 : -1;
      opened[n] = (datetime)PositionGetInteger(POSITION_TIME_MSC);
      n++;
   }
   return n;
}

bool InSession(const long utc_ms)
{
   if(InpSessions == SESS_ALL) return true;
   long day = utc_ms / 86400000;
   int wd = (int)((day + 3) % 7);                      // 0 = Monday
   int mm = (int)((utc_ms % 86400000) / 60000);
   return wd < 5 && mm >= InpSessionStartMin && mm < InpSessionEndMin;
}

double DayPnl(const long server_ms)
{
   datetime from = (datetime)(server_ms / 1000 - ((UtcMs(server_ms) % 86400000) / 1000));   // the UTC day's start on the server clock
   if(!HistorySelect(from, (datetime)(server_ms / 1000) + 1)) return 0;
   double s = 0;
   for(int i = HistoryDealsTotal() - 1; i >= 0; i--)
   {
      ulong d = HistoryDealGetTicket(i);
      if(HistoryDealGetString(d, DEAL_SYMBOL) != _Symbol || HistoryDealGetInteger(d, DEAL_MAGIC) != InpMagic) continue;
      s += HistoryDealGetDouble(d, DEAL_PROFIT) + HistoryDealGetDouble(d, DEAL_COMMISSION) + HistoryDealGetDouble(d, DEAL_SWAP);
   }
   return s;
}

bool FlipsOk(const long server_ms)
{
   if(InpMaxFlipsPerHour <= 0) return true;
   if(!HistorySelect((datetime)(server_ms / 1000 - 3600), (datetime)(server_ms / 1000) + 1)) return true;
   int n = 0;
   for(int i = HistoryDealsTotal() - 1; i >= 0; i--)
   {
      ulong d = HistoryDealGetTicket(i);
      if(HistoryDealGetString(d, DEAL_SYMBOL) != _Symbol || HistoryDealGetInteger(d, DEAL_MAGIC) != InpMagic) continue;
      if(HistoryDealGetInteger(d, DEAL_ENTRY) == DEAL_ENTRY_IN) n++;
   }
   return n < InpMaxFlipsPerHour;
}

bool NewsBlackout(const datetime now)
{
   if(InpNewsBlackoutMin <= 0 || MQLInfoInteger(MQL_TESTER)) return false;
   MqlCalendarValue v[];
   if(CalendarValueHistory(v, now - InpNewsBlackoutMin * 60, now + InpNewsBlackoutMin * 60, NULL, "USD") <= 0) return false;
   for(int i = 0; i < ArraySize(v); i++)
   {
      MqlCalendarEvent e;
      if(CalendarEventById(v[i].event_id, e) && e.importance == CALENDAR_IMPORTANCE_HIGH) return true;
   }
   return false;
}

void CloseAllMarket(const MqlTick &tk, const string why)
{
   ulong tks[]; int sds[]; datetime op[];
   int n = CountPositions(tks, sds, op);
   for(int i = 0; i < n; i++)
      if(trade.PositionClose(tks[i])) Log(why, tks[i], -sds[i], trade.ResultPrice(), 0, tk, 0);
   CancelAll(tk);
   g_pos_ticket = 0; g_pos_side = 0;
}

bool StopLevelOk(const int side, const double level, const MqlTick &tk)
{
   double sl_lvl = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * g_point;
   double eps = g_tick * 1e-6;
   if(side > 0) return (tk.bid - level >= sl_lvl - eps) && (level < tk.bid - eps);    // a long's SL / a sell stop below the bid
   return (level - tk.ask >= sl_lvl - eps) && (level > tk.ask + eps);                   // a short's SL / a buy stop above the ask
}

bool FreezeOk(const int side, const double current, const MqlTick &tk)
{
   double fz = (double)SymbolInfoInteger(_Symbol, SYMBOL_TRADE_FREEZE_LEVEL) * g_point;
   if(fz <= 0) return true;
   return side > 0 ? (tk.bid - current) > fz : (current - tk.ask) > fz;
}

void PlaceStop(const int side, const double level, const MqlTick &tk)
{
   double px = RT(level);
   bool ok;
   if(side > 0) ok = trade.BuyStop(InpLots, px, _Symbol, RT(px - InpRevSL), 0, ORDER_TIME_GTC, 0, "gsar");
   else         ok = trade.SellStop(InpLots, px, _Symbol, RT(px + InpRevSL), 0, ORDER_TIME_GTC, 0, "gsar");
   uint rc = trade.ResultRetcode();
   if(ok && (rc == TRADE_RETCODE_DONE || rc == TRADE_RETCODE_PLACED))
   {
      if(side > 0) g_bs_px = px; else g_ss_px = px;
      Log(side > 0 ? "place_buy_stop" : "place_sell_stop", trade.ResultOrder(), side, px, side > 0 ? RT(px - InpRevSL) : RT(px + InpRevSL), tk, 0);
   }
   else
      Log("reject_place", 0, side, px, (double)rc, tk, 0);              // retried on a later tick, never resent blindly on this one
}

//+------------------------------------------------------------------+
void OnTradeTransaction(const MqlTradeTransaction &trans, const MqlTradeRequest &request, const MqlTradeResult &result)
{
   if(trans.type != TRADE_TRANSACTION_DEAL_ADD) return;
   if(!HistoryDealSelect(trans.deal)) return;
   if(HistoryDealGetString(trans.deal, DEAL_SYMBOL) != _Symbol || HistoryDealGetInteger(trans.deal, DEAL_MAGIC) != InpMagic) return;
   MqlTick tk; SymbolInfoTick(_Symbol, tk);
   long entry = HistoryDealGetInteger(trans.deal, DEAL_ENTRY);
   int side = (HistoryDealGetInteger(trans.deal, DEAL_TYPE) == DEAL_TYPE_BUY) ? 1 : -1;
   double px = HistoryDealGetDouble(trans.deal, DEAL_PRICE);
   double vol = HistoryDealGetDouble(trans.deal, DEAL_VOLUME);
   long reason = HistoryDealGetInteger(trans.deal, DEAL_REASON);
   double trig = 0;
   ulong ord = (ulong)HistoryDealGetInteger(trans.deal, DEAL_ORDER);
   if(HistoryOrderSelect(ord)) trig = HistoryOrderGetDouble(ord, ORDER_PRICE_OPEN);
   if(entry == DEAL_ENTRY_IN)
   {
      double slip = (trig > 0) ? side * (px - trig) : 0;
      Log("fill_entry", trans.position, side, px, trig, tk, slip);
      if(vol < InpLots - 1e-9) Log("partial_fill", trans.position, side, px, vol, tk, 0);
   }
   else
   {
      double lvl = (reason == DEAL_REASON_SL) ? g_sl : 0;
      double slip = (reason == DEAL_REASON_SL && lvl > 0) ? side * (px - lvl) : 0;          // adverse vs the SL level (exit deal side)
      Log(reason == DEAL_REASON_SL ? "fill_exit" : "close_deal", trans.position, side, px, lvl, tk, slip);
   }
}

//+------------------------------------------------------------------+
void OnTick()
{
   MqlTick tk;
   if(!SymbolInfoTick(_Symbol, tk)) return;
   if(g_tcsv != INVALID_HANDLE)
      FileWrite(g_tcsv, (long)tk.time_msc, DoubleToString(tk.bid, g_digits), DoubleToString(tk.ask, g_digits), (long)tk.flags);
   if(!TradeOpen((datetime)(tk.time_msc / 1000))) return;     // the simulator drops the same ticks (apex/gold_sar/mt5io.trade_session_mask)
   g_tick_no++;
   long utc = UtcMs(tk.time_msc);
   double spread = tk.ask - tk.bid;
   double mid = 0.5 * (tk.ask + tk.bid);

   int day = (int)(utc / 86400000);
   if(day != g_cur_day) { g_cur_day = day; g_locked = false; }
   datetime bar = iTime(_Symbol, PERIOD_M5, 0);
   g_new_bar = (g_last_bar != 0 && bar != g_last_bar);
   if(g_new_bar) { g_close2 = g_close1; g_close1 = g_prev_mid; }
   g_last_bar = bar;

   // ---- positions; the no-two-positions guard (hedging accounts)
   ulong tks[]; int sds[]; datetime op[];
   int n = CountPositions(tks, sds, op);
   if(n > 1)
   {  // never two opposite positions. A reverse stop that filled before the SL: close the older (managed) leg. Both stops filled on one
      // tick from flat (a spread wider than the two stops apart): keep the leg that went further past its own stop, close the other.
      int ci = -1;
      for(int i = 0; i < n; i++) if(tks[i] == g_pos_ticket) ci = i;
      if(ci < 0)
      {
         bool keep_long = (tk.ask - g_bs_px) >= (g_ss_px - tk.bid);
         for(int i = 0; i < n; i++) if((sds[i] > 0) != keep_long) ci = i;
      }
      if(ci < 0) ci = 0;
      if(trade.PositionClose(tks[ci])) Log("guard_close", tks[ci], -sds[ci], trade.ResultPrice(), 0, tk, 0);
      if(tks[ci] == g_pos_ticket) { g_pos_ticket = 0; g_pos_side = 0; }
      n = CountPositions(tks, sds, op);
   }
   if(n == 1 && tks[0] != g_pos_ticket)
   {  // a new position: from a stop fill (or a market first entry)
      g_pos_ticket = tks[0]; g_pos_side = sds[0];
      PositionSelectByTicket(g_pos_ticket);
      g_entry = PositionGetDouble(POSITION_PRICE_OPEN);
      g_sl = PositionGetDouble(POSITION_SL);
      g_best = (g_pos_side > 0) ? tk.bid : tk.ask;
      g_best_prev = g_best;
      g_need_init = true;
      g_adopted_tick = g_tick_no;
      // the stop that did not fill (both_stops first entry) is cancelled; the reverse stop is placed below
      ulong ot; double opx;
      if(FindStop(g_pos_side > 0 ? ORDER_TYPE_SELL_STOP : ORDER_TYPE_BUY_STOP, ot, opx))
         if(trade.OrderDelete(ot)) Log("cancel_stop", ot, -g_pos_side, opx, opx, tk, 0);
   }
   if(n == 0 && g_pos_ticket != 0)
   {  // stopped out with no reverse fill (rev_gap > 0): flat
      g_pos_ticket = 0; g_pos_side = 0; g_flat_since = g_tick_no;
      if(InpRearmAfterStopout) CancelAll(tk);
   }

   // ---- session, day caps
   double dp = (InpDailyLossCapUSD > 0 || InpDailyProfitLockUSD > 0) ? DayPnl(tk.time_msc) : 0;
   if((InpDailyLossCapUSD > 0 && dp <= -InpDailyLossCapUSD) || (InpDailyProfitLockUSD > 0 && dp >= InpDailyProfitLockUSD)) g_locked = true;
   if(!InSession(utc) || g_locked)
   {
      if(n > 0 || OrdersTotal() > 0) CloseAllMarket(tk, g_locked ? "day_cap_flat" : "session_close");
      g_prev_mid = mid;
      return;
   }

   if(g_pos_side != 0)
   {
      if(g_pos_side > 0 && tk.bid > g_best) g_best = tk.bid;
      if(g_pos_side < 0 && tk.ask < g_best) g_best = tk.ask;
      // SL to fill -/+ init_stop right after the fill
      if(g_need_init)
      {
         double target = (g_pos_side > 0) ? RT(g_entry - InpInitStop) : RT(g_entry + InpInitStop);
         bool better = (g_pos_side > 0) ? target > g_sl + 0.5 * g_tick : target < g_sl - 0.5 * g_tick;
         if(!better) g_need_init = false;
         else if(StopLevelOk(g_pos_side, target, tk) && FreezeOk(g_pos_side, g_sl, tk) && ThrottleOk(g_ring_sl, tk.time_msc))
         {
            if(trade.PositionModify(g_pos_ticket, target, 0))
            {
               ThrottlePush(g_ring_sl, tk.time_msc);
               g_sl = target; g_need_init = false;
               Log("modify_sl", g_pos_ticket, g_pos_side, target, target, tk, 0);
               ulong st0; double st0px;
               if(FindStop(g_pos_side > 0 ? ORDER_TYPE_SELL_STOP : ORDER_TYPE_BUY_STOP, st0, st0px))
               {
                  double nst = (g_pos_side > 0) ? RT(target - InpRevGap) : RT(target + InpRevGap);
                  double nsl = (g_pos_side > 0) ? RT(nst + InpRevSL) : RT(nst - InpRevSL);
                  if(MathAbs(nst - st0px) > 0.5 * g_tick && trade.OrderModify(st0, nst, nsl, 0, ORDER_TIME_GTC, 0))
                     Log("modify_stop", st0, -g_pos_side, nst, nst, tk, 0);
               }
            }
            else Log("reject_modify", g_pos_ticket, g_pos_side, target, (double)trade.ResultRetcode(), tk, 0);
         }
         else Log(!StopLevelOk(g_pos_side, target, tk) ? "skip_stops_level" : (!FreezeOk(g_pos_side, g_sl, tk) ? "skip_freeze_level" : "skip_throttle"),
                  g_pos_ticket, g_pos_side, target, target, tk, 0);
      }
      // the opposite stop at SL -/+ rev_gap
      ulong st; double stpx;
      bool have_st = FindStop(g_pos_side > 0 ? ORDER_TYPE_SELL_STOP : ORDER_TYPE_BUY_STOP, st, stpx);
      if(!have_st && FlipsOk(tk.time_msc))
      {
         double lvl = (g_pos_side > 0) ? RT(g_sl - InpRevGap) : RT(g_sl + InpRevGap);
         if(StopLevelOk(g_pos_side, lvl, tk)) { PlaceStop(-g_pos_side, lvl, tk); have_st = FindStop(g_pos_side > 0 ? ORDER_TYPE_SELL_STOP : ORDER_TYPE_BUY_STOP, st, stpx); }
      }
      // trail
      bool eval_now = ((InpTrailMode == TRAIL_TICK) || g_new_bar) && g_tick_no != g_adopted_tick;
      if(eval_now)
      {
         double ref = (InpTrailMode == TRAIL_BAR_CLOSE) ? g_best_prev : g_best;
         double prof = (g_pos_side > 0) ? ref - g_entry : g_entry - ref;
         if(prof >= InpTrailStart - 1e-9)
         {
            double cand = (g_pos_side > 0) ? RT(ref - InpTrailDist) : RT(ref + InpTrailDist);
            bool better = (g_pos_side > 0) ? cand >= g_sl + InpTrailStep - 1e-9 : cand <= g_sl - InpTrailStep + 1e-9;
            if(better)
            {
               double st_new = (g_pos_side > 0) ? RT(cand - InpRevGap) : RT(cand + InpRevGap);
               bool lvl_ok = StopLevelOk(g_pos_side, cand, tk);
               bool frz_ok = FreezeOk(g_pos_side, g_sl, tk) && (!have_st || FreezeOk(g_pos_side, stpx, tk));
               bool thr_ok = ThrottleOk(g_ring_sl, tk.time_msc) && ThrottleOk(g_ring_st, tk.time_msc);
               if(lvl_ok && frz_ok && thr_ok)
               {
                  if(trade.PositionModify(g_pos_ticket, cand, 0))
                  {
                     ThrottlePush(g_ring_sl, tk.time_msc);
                     g_sl = cand;
                     Log("modify_sl", g_pos_ticket, g_pos_side, cand, cand, tk, 0);
                     if(have_st)
                     {
                        double st_sl = (g_pos_side > 0) ? RT(st_new + InpRevSL) : RT(st_new - InpRevSL);
                        if(trade.OrderModify(st, st_new, st_sl, 0, ORDER_TIME_GTC, 0))
                        {
                           ThrottlePush(g_ring_st, tk.time_msc);
                           Log("modify_stop", st, -g_pos_side, st_new, st_new, tk, 0);
                        }
                        else Log("reject_modify", st, -g_pos_side, st_new, (double)trade.ResultRetcode(), tk, 0);
                     }
                  }
                  else Log("reject_modify", g_pos_ticket, g_pos_side, cand, (double)trade.ResultRetcode(), tk, 0);
               }
               else Log(!lvl_ok ? "skip_stops_level" : (!frz_ok ? "skip_freeze_level" : "skip_throttle"), g_pos_ticket, g_pos_side, cand, cand, tk, 0);
            }
         }
      }
      g_best_prev = g_best;
   }
   else if(g_tick_no > g_flat_since)
   {
      ulong b1, s1; double bp, sp;
      bool hb = FindStop(ORDER_TYPE_BUY_STOP, b1, bp), hs = FindStop(ORDER_TYPE_SELL_STOP, s1, sp);
      if(InpRearmAfterStopout && (hb != hs))
      {
         CancelAll(tk);
         g_flat_since = g_tick_no;
         g_prev_mid = mid;
         return;
      }
      if(!hb && !hs && spread <= InpMaxSpread + 1e-9 && FlipsOk(tk.time_msc) && !NewsBlackout((datetime)(tk.time_msc / 1000)))
      {
         if(InpFirstEntry == FIRST_BOTH_STOPS)
         {
            double up = RT(tk.ask + InpInitStop), dn = RT(tk.bid - InpInitStop);
            if(StopLevelOk(-1, up, tk) && StopLevelOk(1, dn, tk)) { PlaceStop(1, up, tk); PlaceStop(-1, dn, tk); }
         }
         else
         {
            int d = (g_close1 == EMPTY_VALUE || g_close2 == EMPTY_VALUE || g_close1 >= g_close2) ? 1 : -1;
            double px = (d > 0) ? tk.ask : tk.bid;
            double sl = (d > 0) ? RT(px - InpInitStop) : RT(px + InpInitStop);
            bool ok = (d > 0) ? trade.Buy(InpLots, _Symbol, 0, sl, 0, "gsar") : trade.Sell(InpLots, _Symbol, 0, sl, 0, "gsar");
            if(ok) Log("market_entry", trade.ResultOrder(), d, trade.ResultPrice(), 0, tk, 0);
            else   Log("reject_market", 0, d, px, (double)trade.ResultRetcode(), tk, 0);
         }
      }
   }
   g_prev_mid = mid;
}
//+------------------------------------------------------------------+
