//+------------------------------------------------------------------+
//|                              B7PROX_MT4_ExternalSignalBridge.mq4 |
//|     EA Connector: Bridge sinyal External Indicator MT4 ->        |
//|     B7PROXTRADING (/api/external_signal atau /api/signal_relay)  |
//|     Letakkan di folder: MQL4\Experts\                            |
//+------------------------------------------------------------------+
#property copyright "B7PROXTRADING"
#property version   "2.10"
#property strict

//--- Input Parameters
input string AppUrl            = "http://127.0.0.1:8080/api/external_signal"; // Lokal: /api/external_signal | VPS/Relay: http://<IP>:8080/api/signal_relay
input string RelaySecret       = "";                  // Opsional: samakan dengan 'Relay Secret' di menu Telegram B7PROXTRADING
input string TargetPair        = "Z-CRY/IDX";         // Pair tujuan di aplikasi (kosong = Symbol chart)
input string ExtIndicatorName  = "ExternalIndicator"; // Nama file external indicator (tanpa .ex4)
input int    BuyBufferIndex    = 0;                   // Index buffer sinyal BUY pada external indicator
input int    SellBufferIndex   = 1;                   // Index buffer sinyal SELL pada external indicator
input int    SignalBarShift    = 1;                   // 0 = Candle berjalan, 1 = Candle baru tutup (lebih akurat)
input int    DurationSeconds   = 60;                  // Expiry (detik): 5, 15, 30, 60, 120, 180, 240, 300, 900, 1800, 3600
input string PatternTag        = "MT4_EXTERNAL";      // Label pattern di dashboard & Telegram
input bool   DrawChartArrows   = true;                // Gambar panah sinyal di chart saat terkirim
input bool   ShowChartStatus   = true;                // Tampilkan status EA di pojok kiri atas chart
input bool   EnableAlert       = true;                // Bunyikan Alert MT4 saat sinyal terkirim

//--- State Deduplikasi & Monitoring
datetime g_lastSentBarTime = 0;
string   g_lastSentDir     = "";
string   g_lastStatusText  = "EA CONNECTOR AKTIF - MENUNGGU SINYAL EXTERNAL...";
int      g_sentCount       = 0;

//+------------------------------------------------------------------+
//| Helper: Escape karakter khusus JSON                              |
//+------------------------------------------------------------------+
string JsonEscape(string s)
{
   StringReplace(s, "\\", "\\\\");
   StringReplace(s, "\"", "\\\"");
   StringReplace(s, "\r", " ");
   StringReplace(s, "\n", " ");
   return s;
}

//+------------------------------------------------------------------+
//| Helper: Normalisasi durasi expiry sesuai VALID_EXPIRY_SECONDS    |
//+------------------------------------------------------------------+
int NormalizeDurationSeconds(int raw)
{
   if(raw == 5 || raw == 15 || raw == 30 || raw == 60 || raw == 120 ||
      raw == 180 || raw == 240 || raw == 300 || raw == 900 || raw == 1800 || raw == 3600)
      return raw;
   return 60;
}

//+------------------------------------------------------------------+
//| Expert initialization function                                   |
//+------------------------------------------------------------------+
int OnInit()
{
   EventSetTimer(1); // Polling tiap 1 detik agar tetap responsif meski tick sepi
   if(NormalizeDurationSeconds(DurationSeconds) != DurationSeconds)
      Print("[B7PROX EA Connector] Peringatan: DurationSeconds=", DurationSeconds, " tidak valid, fallback ke 60s.");
   UpdateChartComment("READY (EA Connector) | Target: " + ResolvePairName());
   Print("[B7PROX EA Connector] Initialized v2.10. Indicator=", ExtIndicatorName,
         " BuyBuf=", BuyBufferIndex, " SellBuf=", SellBufferIndex,
         " Pair=", ResolvePairName(), " Expiry=", NormalizeDurationSeconds(DurationSeconds),
         "s URL=", AppUrl, " RelaySecret=", (StringLen(RelaySecret) > 0 ? "SET" : "OFF"));
   return(INIT_SUCCEEDED);
}

//+------------------------------------------------------------------+
//| Expert deinitialization function                                 |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   EventKillTimer();
   if(ShowChartStatus)
      Comment("");
   if(reason == REASON_REMOVE)
      ObjectsDeleteAll(0, "B7PROX_SIG_");
}

//+------------------------------------------------------------------+
//| Expert tick function                                             |
//+------------------------------------------------------------------+
void OnTick()
{
   CheckAndSendSignal();
}

//+------------------------------------------------------------------+
//| Timer function                                                   |
//+------------------------------------------------------------------+
void OnTimer()
{
   CheckAndSendSignal();
}

//+------------------------------------------------------------------+
//| Resolve pair name                                                |
//+------------------------------------------------------------------+
string ResolvePairName()
{
   string p = TargetPair;
   StringTrimLeft(p);
   StringTrimRight(p);
   if(StringLen(p) == 0)
      return Symbol();
   return p;
}

//+------------------------------------------------------------------+
//| Validasi nilai buffer sinyal external indicator                  |
//+------------------------------------------------------------------+
bool IsValidSignal(double val)
{
   if(!MathIsValidNumber(val))
      return false;
   if(val == EMPTY_VALUE || val == 0.0)
      return false;
   return true;
}

//+------------------------------------------------------------------+
//| Gambar panah visual di chart menggunakan Object                  |
//+------------------------------------------------------------------+
void DrawSignalArrow(string direction, datetime barTime, int shift)
{
   if(!DrawChartArrows)
      return;

   string objName = StringFormat("B7PROX_SIG_%s_%I64d", direction, (long)barTime);
   if(ObjectFind(0, objName) >= 0)
      return;

   if(direction == "BUY")
   {
      double price = Low[shift] - (10 * Point);
      if(ObjectCreate(0, objName, OBJ_ARROW_UP, 0, barTime, price))
      {
         ObjectSetInteger(0, objName, OBJPROP_COLOR, clrLime);
         ObjectSetInteger(0, objName, OBJPROP_WIDTH, 2);
         ObjectSetInteger(0, objName, OBJPROP_ANCHOR, ANCHOR_TOP);
      }
   }
   else if(direction == "SELL")
   {
      double price = High[shift] + (10 * Point);
      if(ObjectCreate(0, objName, OBJ_ARROW_DOWN, 0, barTime, price))
      {
         ObjectSetInteger(0, objName, OBJPROP_COLOR, clrRed);
         ObjectSetInteger(0, objName, OBJPROP_WIDTH, 2);
         ObjectSetInteger(0, objName, OBJPROP_ANCHOR, ANCHOR_BOTTOM);
      }
   }
}

//+------------------------------------------------------------------+
//| Kirim HTTP POST JSON ke B7PROXTRADING /external_signal atau relay|
//+------------------------------------------------------------------+
bool SendSignalToApp(string direction, double price, datetime barTime)
{
   string pairName = ResolvePairName();
   int dur = NormalizeDurationSeconds(DurationSeconds);

   long candleId = (long)(barTime - (barTime % 60));
   string reasonStr = StringFormat("EA:%s Buf(%d/%d) Bar:%d",
                                   ExtIndicatorName, BuyBufferIndex, SellBufferIndex, SignalBarShift);

   string secTrim = RelaySecret;
   StringTrimLeft(secTrim);
   StringTrimRight(secTrim);
   string secretJson = "";
   if(StringLen(secTrim) > 0)
      secretJson = StringFormat(",\"secret\":\"%s\"", JsonEscape(secTrim));

   string jsonPayload = StringFormat(
      "{\"pair\":\"%s\",\"direction\":\"%s\",\"duration_seconds\":%d,\"pattern\":\"%s\",\"reason\":\"%s\",\"price\":%.6f,\"candle_id\":%I64d,\"source\":\"MT4_EA\"%s}",
      JsonEscape(pairName),
      JsonEscape(direction),
      dur,
      JsonEscape(PatternTag),
      JsonEscape(reasonStr),
      price,
      candleId,
      secretJson
   );

   char postData[];
   char resultData[];
   string resHeaders = "";
   int len = StringToCharArray(jsonPayload, postData, 0, WHOLE_ARRAY, CP_UTF8);
   if(len > 0)
      ArrayResize(postData, len - 1); // Hapus null terminator

   string headers = "Content-Type: application/json\r\n";
   if(StringLen(secTrim) > 0)
      headers += "X-Relay-Secret: " + secTrim + "\r\n";

   ResetLastError();
   int httpCode = WebRequest("POST", AppUrl, headers, 3000, postData, resultData, resHeaders);

   if(httpCode == 200)
   {
      string resp = CharArrayToString(resultData, 0, WHOLE_ARRAY, CP_UTF8);
      if(StringFind(resp, "\"ok\":false") >= 0 || StringFind(resp, "\"ok\": false") >= 0)
      {
         g_lastStatusText = "DITOLAK APP: " + resp;
         Print("[B7PROX EA Connector] HTTP 200 tapi ditolak aplikasi: ", resp);
         UpdateChartComment(g_lastStatusText);
         return false;
      }
      g_sentCount++;
      g_lastStatusText = StringFormat("TERKIRIM #%d: %s -> %s (%s)",
                                      g_sentCount, direction, pairName, TimeToString(TimeLocal(), TIME_SECONDS));
      Print("[B7PROX EA Connector] OK (HTTP 200): ", resp);
      UpdateChartComment(g_lastStatusText);
      return true;
   }

   int err = GetLastError();
   if(err == 4060)
   {
      g_lastStatusText = "ERROR 4060: Tambahkan URL " + AppUrl + " di Tools->Options->Expert Advisors->Allow WebRequest!";
   }
   else if(err == 5203 || httpCode == -1)
   {
      g_lastStatusText = StringFormat("KONEKSI GAGAL (Err=%d): Pastikan B7PROXTRADING berjalan & port 8080 aktif", err);
   }
   else
   {
      g_lastStatusText = StringFormat("GAGAL HTTP=%d Err=%d", httpCode, err);
   }
   Print("[B7PROX EA Connector] ", g_lastStatusText);
   UpdateChartComment(g_lastStatusText);
   return false;
}

//+------------------------------------------------------------------+
//| Update label status di chart                                     |
//+------------------------------------------------------------------+
void UpdateChartComment(string statusMsg)
{
   if(!ShowChartStatus)
      return;
   string secTrim = RelaySecret;
   StringTrimLeft(secTrim);
   StringTrimRight(secTrim);
   Comment(
      "=== B7PROX MT4 EA CONNECTOR v2.10 ===\n",
      "External Indicator : ", ExtIndicatorName, " (BuyBuf=", BuyBufferIndex, ", SellBuf=", SellBufferIndex, ")\n",
      "Pair Tujuan        : ", ResolvePairName(), " | Expiry: ", NormalizeDurationSeconds(DurationSeconds), "s\n",
      "URL Aplikasi       : ", AppUrl, " | RelaySecret: ", (StringLen(secTrim) > 0 ? "SET" : "OFF"), "\n",
      "Terkirim           : ", g_sentCount, " sinyal\n",
      "Status             : ", statusMsg
   );
}

//+------------------------------------------------------------------+
//| Cek buffer external indicator dan kirim sinyal jika valid        |
//+------------------------------------------------------------------+
void CheckAndSendSignal()
{
   if(Bars <= SignalBarShift + 2)
      return;

   int shift = SignalBarShift;
   datetime sigBarTime = Time[shift];

   // Baca buffer external indicator via iCustom
   double buyVal  = iCustom(Symbol(), Period(), ExtIndicatorName, BuyBufferIndex, shift);
   double sellVal = iCustom(Symbol(), Period(), ExtIndicatorName, SellBufferIndex, shift);

   bool isBuy  = IsValidSignal(buyVal);
   bool isSell = IsValidSignal(sellVal);

   string detectedDir = "";
   if(isBuy && !isSell)
      detectedDir = "BUY";
   else if(isSell && !isBuy)
      detectedDir = "SELL";

   // Cegah pengiriman ganda pada bar & arah yang sama
   if(detectedDir != "" && (sigBarTime != g_lastSentBarTime || detectedDir != g_lastSentDir))
   {
      g_lastSentBarTime = sigBarTime;
      g_lastSentDir     = detectedDir;

      DrawSignalArrow(detectedDir, sigBarTime, shift);

      double sigPrice = Close[shift];
      bool ok = SendSignalToApp(detectedDir, sigPrice, sigBarTime);
      if(ok && EnableAlert)
      {
         Alert("[B7PROX EA] Sinyal ", detectedDir, " (", ResolvePairName(), ") terkirim dari ", ExtIndicatorName);
      }
   }
}
//+------------------------------------------------------------------+
