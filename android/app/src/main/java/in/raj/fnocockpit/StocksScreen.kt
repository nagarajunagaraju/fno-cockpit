package `in`.raj.fnocockpit

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.launch
import org.json.JSONObject

@Composable
fun StocksScreen(api: Api, go: (Screen) -> Unit) {
    val (d, err) = poll(5000) {
        JSONObject().put("v", api.obj("/api/sensex/stocks"))
            .put("sig", runCatching { api.arr("/api/engine/signals?limit=30") }.getOrNull() ?: org.json.JSONArray())
    }
    val v = d?.optJSONObject("v")
    LazyColumn(Modifier.fillMaxSize().padding(horizontal = 12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
        item {
            Row(Modifier.fillMaxWidth().padding(top = 12.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("BEST STOCKS LIVE", fontSize = 20.sp, fontWeight = FontWeight.Bold, modifier = Modifier.weight(1f))
                Pill("${v?.optInt("trades_today") ?: 0}/${v?.optInt("max_trades") ?: 2} trades", Acc)
            }
            ErrorText(err)
            Text("Top ${v?.optInt("universe") ?: 50} liquid F&O stocks scan · ${v?.optJSONObject("status")?.optString("stage") ?: "…"}",
                color = Mut, fontSize = 12.sp)
        }
        val today = v?.str("day")
        d?.optJSONArray("sig").objs().filter { it.optString("symbol") != "SENSEX" && it.optString("day") == today &&
                it.optString("status") in listOf("TRIGGERED", "ACTIVE") }.forEach { s ->
            item { SignalCard(s) { go(Screen.Signal(s.optLong("id"))) } }
        }
        item { SectionTitle("STOCKS IN PLAY") }
        val play = v?.optJSONArray("in_play").objs()
        if (play.isEmpty()) item { Text("09:30 tarvata strong movers (move ≥0.8%, volume 1.5x+, ninnati high/low daggara) ikkada vastayi.", color = Mut, fontSize = 13.sp) }
        play.forEach { p ->
            item {
                val up = p.optString("side") == "BULL"
                Card(border = if (up) Up else Dn) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text(p.optString("symbol"), fontWeight = FontWeight.Bold, fontSize = 16.sp, modifier = Modifier.weight(1f))
                        Text(n(p.dbl("ltp")), fontWeight = FontWeight.SemiBold)
                        Spacer(Modifier.width(6.dp))
                        Text("${signed(p.dbl("chg"))}%", color = col(p.dbl("chg")))
                    }
                    KV2("Volume", "${n(p.dbl("pace"), 1)}x normal", "Bias", p.optString("bias"), Color.Unspecified, if (up) Up else Dn)
                    KV2("Ninnati high", n(p.dbl("pdh")), "Ninnati low", n(p.dbl("pdl")))
                    if (p.optJSONObject("trade") != null) Text("Trade running (commentary chudu)", color = Acc, fontSize = 12.sp)
                }
            }
        }
        item { SectionTitle("LIVE COMMENTARY") }
        val comm = v?.optJSONArray("commentary").objs().reversed()
        if (comm.isEmpty()) item { Text("Market time lo commentary ikkada vastundi.", color = Mut, fontSize = 13.sp) }
        items(comm) { c ->
            val k = c.optString("kind")
            Row(Modifier.fillMaxWidth().padding(vertical = 2.dp)) {
                Text(c.optString("t"), color = Mut, fontSize = 12.sp, modifier = Modifier.width(44.dp))
                Column(Modifier.weight(1f)
                    .background(if (k == "SIGNAL" || k == "PLAN") Acc.copy(alpha = 0.12f) else Color.Transparent, RoundedCornerShape(6.dp))
                    .padding(horizontal = 6.dp, vertical = 2.dp)) {
                    Text(k, fontSize = 10.sp, fontWeight = FontWeight.Bold,
                        color = when (k) { "SIGNAL", "PLAN" -> Acc; "T1", "EXIT", "TRAIL" -> Up; "WAIT" -> Warn; else -> Mut })
                    Text(c.optString("text"), fontSize = 14.sp, fontWeight = if (c.optBoolean("important")) FontWeight.SemiBold else FontWeight.Normal)
                    if (c.has("signal_id") && !c.isNull("signal_id")) {
                        TextButton(onClick = { go(Screen.Signal(c.optLong("signal_id"))) }, contentPadding = PaddingValues(0.dp)) { Text("Trade plan open →") }
                    }
                }
            }
        }
        item { PositionalLiveCard(api) }
        item { PositionalBacktestCard(api) }
        item { StocksBacktestCard(api) }
        item {
            Text("Rules based commentary, guarantee kaadu. Prati trade ki SL compulsory. App orders pettadu.", color = Mut, fontSize = 11.sp)
            Spacer(Modifier.height(24.dp))
        }
    }
}

@Composable
private fun StocksBacktestCard(api: Api) {
    val scope = rememberCoroutineScope()
    var msg by remember { mutableStateOf<String?>(null) }
    val (b, err) = poll(5000) { api.obj("/api/sensex/stocks/backtest") }
    val job = b?.optJSONObject("job")
    val running = job?.optBoolean("running") == true
    Card {
        Text("Stocks backtest (top 50, gata 120 rojulu)", fontWeight = FontWeight.SemiBold)
        ErrorText(err ?: msg ?: job?.str("error"))
        Button(enabled = !running, onClick = { scope.launch { msg = try { api.post("/api/sensex/stocks/backtest", JSONObject().put("days", 120)); "Started (10-20 min first time)" } catch (e: Exception) { e.message } } }) {
            Text(if (running) "Running: ${job?.optString("stage")}" else "Run stocks backtest")
        }
        val r = b?.optJSONObject("result") ?: return@Card
        val s = r.optJSONObject("stats") ?: JSONObject()
        Text("${r.optInt("days")} days · ${r.optInt("stocks")} stocks · signals ${r.optInt("signals_before_daily_limits")} → taken ${s.optInt("trades")}", color = Mut, fontSize = 12.sp)
        KV2("Win rate", "${n(s.dbl("win_pct"), 1)}%", "Avg / trade", "${signed(s.dbl("avg_r"))}R", Color.Unspecified, col(s.dbl("avg_r")))
        KV2("Avg win", "${n(s.dbl("avg_win_r"))}R", "Avg loss", "${n(s.dbl("avg_loss_r"))}R", Up, Dn)
        KV2("Total", "${signed(s.dbl("total_r"))}R", "Max drawdown", "${n(s.dbl("max_dd_r"))}R", col(s.dbl("total_r")))
        r.optJSONArray("by_month").objs().forEach { m ->
            KV(m.optString("month"), "${m.optInt("trades")} trades · ${n(m.dbl("win_pct"), 0)}% · ${signed(m.dbl("total_r"))}R", col(m.dbl("total_r")))
        }
        Bullets(r.optJSONArray("notes").strs(), color = Mut)
    }
}

private fun posRules(r: JSONObject?): String = if (r == null) "—" else
    "sweep ${r.optInt("sweep_lb")}d · vol ${if ((r.dbl("vol_mult") ?: 0.0) > 0) "${n(r.dbl("vol_mult"), 1)}x" else "any"} · OI ${if (r.optBoolean("oi_filter")) "on" else "off"} · RR 1:${r.optInt("min_rr")} · hold ${r.optInt("max_hold")}d"

@Composable
fun PositionalLiveCard(api: Api) {
    val (d, err) = poll(30000) { api.obj("/api/sensex/positional/live") }
    val rules = d?.optJSONObject("rules")
    val st = d?.optJSONObject("state") ?: JSONObject()
    Card(border = if (rules != null) Up else Line) {
        Text("POSITIONAL (nelaki 3-5 best trades)", fontWeight = FontWeight.Bold)
        ErrorText(err)
        if (rules == null) {
            Text("Off - quality backtest lo pass ayina rule vachaka automatic ga start avutundi.", color = Mut, fontSize = 12.sp)
            return@Card
        }
        Text("Rule: ${posRules(rules)}", color = Mut, fontSize = 11.sp)
        val pos = st.optJSONArray("positions").objs()
        if (pos.isEmpty()) Text("Open positions levu.", color = Mut, fontSize = 13.sp)
        pos.forEach { p ->
            val up = p.optString("side") == "BULL"
            Column(Modifier.fillMaxWidth().padding(vertical = 6.dp)) {
                Text("${if (up) "🟢 BUY CE" else "🔴 BUY PE"} – ${p.optString("symbol")}", fontWeight = FontWeight.Bold, color = if (up) Up else Dn)
                Text(p.optString("option"), fontSize = 12.sp, color = Acc)
                KV2("Entry", n(p.dbl("entry")), "SL (daily close)", n(p.dbl("stop")), Color.Unspecified, Dn)
                KV2("Target 1 (sagam)", n(p.dbl("t1")), "Target 2", n(p.dbl("t2")), Up, Up)
                KV2("Hold till", p.optString("hold_till"), "Max loss", p.str("max_loss")?.let { "₹$it" } ?: "—")
                if (p.optBoolean("half")) Text("T1 done - SL cost lo undi", color = Up, fontSize = 12.sp)
            }
        }
        val watch = st.optJSONArray("watch").objs()
        if (watch.isNotEmpty()) {
            Text("Watch (15-min break ayithe BUY alert):", fontWeight = FontWeight.Medium, fontSize = 13.sp)
            watch.forEach { w -> Text("• ${w.optString("symbol")} ${if (w.optString("side") == "BULL") "CE" else "PE"} (till ${w.optString("valid_till")})", fontSize = 12.sp) }
        }
        val hist = st.optJSONArray("history").objs().takeLast(10).reversed()
        if (hist.isNotEmpty()) {
            Text("Recent:", fontWeight = FontWeight.Medium, fontSize = 13.sp)
            hist.forEach { h -> Text("${h.optString("symbol")} ${h.optString("entry_day")} → ${h.optString("exit_day")} ${h.optString("exit")}", fontSize = 12.sp, color = Mut) }
        }
    }
}

@Composable
private fun PositionalBacktestCard(api: Api) {
    val scope = rememberCoroutineScope()
    var msg by remember { mutableStateOf<String?>(null) }
    val (b, err) = poll(5000) { api.obj("/api/sensex/positional/backtest") }
    val job = b?.optJSONObject("job")
    val running = job?.optBoolean("running") == true
    Card(border = Acc) {
        Text("Quality backtest (3 years, best rule search)", fontWeight = FontWeight.SemiBold)
        Text("Stop hunt + reclaim, 15-min break, daily-close SL, T1 2R + T2 liquidity", color = Mut, fontSize = 11.sp)
        ErrorText(err ?: msg ?: job?.str("error"))
        Button(enabled = !running, onClick = { scope.launch { msg = try { api.post("/api/sensex/positional/backtest", JSONObject()); "Started (first time 15-25 min)" } catch (e: Exception) { e.message } } }) {
            Text(if (running) "Running: ${job?.optString("stage")}" else "Run quality backtest")
        }
        val r = b?.optJSONObject("result") ?: return@Card
        val v = r.optJSONObject("verdict") ?: JSONObject()
        Pill(v.optString("label"), if (v.optString("label") == "QUALITY EDGE") Up else Dn)
        Text(v.optString("text"), fontSize = 13.sp)
        Text("${r.optInt("combos")} rule combinations · verify from ${r.optString("split")}", color = Mut, fontSize = 11.sp)
        @Composable fun row(title: String, x: JSONObject?) {
            if (x == null) return
            val a = x.optJSONObject("all") ?: JSONObject()
            val t = x.optJSONObject("test") ?: JSONObject()
            Text(title, fontWeight = FontWeight.Medium, fontSize = 13.sp, modifier = Modifier.padding(top = 6.dp))
            Text(posRules(x.optJSONObject("rules")), color = Mut, fontSize = 11.sp)
            KV2("3y trades · win", "${a.optInt("trades")} · ${n(a.dbl("win_pct"), 0)}%", "Avg · total", "${signed(a.dbl("avg_r"))}R · ${signed(a.dbl("total_r"))}R", Color.Unspecified, col(a.dbl("avg_r")))
            KV2("Avg win", "${n(a.dbl("avg_win_r"))}R", "Max loss streak", "${a.optInt("max_loss_streak")}")
            KV2("Trades/month", n(a.dbl("trades_per_month"), 1), "Last 1y", "${signed(t.dbl("avg_r"))}R (${t.optInt("trades")})", Color.Unspecified, col(t.dbl("avg_r")))
        }
        row("✅ Best rule (live lo idi)", r.optJSONObject("winner"))
        row("3 years lo best (reference)", r.optJSONObject("best_overall"))
        Text(r.optString("criteria"), color = Mut, fontSize = 11.sp)
        Bullets(r.optJSONArray("notes").strs(), color = Mut)
    }
}
