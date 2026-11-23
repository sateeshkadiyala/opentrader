"""The UI's stylesheet and script."""

from __future__ import annotations

_LOCKED = (
    "<p>This tab isn't signed in to the opentrader UI, or its key was changed.</p>"
    "<p>To get the link, run <code>opentrader ui</code> in a terminal on this machine. It "
    "prints the link (and opens it in your browser); if the UI is already running, the link "
    "is in that terminal. The link stays the same when the UI restarts, so open tabs keep "
    "working, until a new key is made with <code>opentrader ui --new-key</code>.</p>"
)


# The dark colours, used when the OS asks for dark (unless the theme cookie says light) and
# when the cookie says dark. The server writes the cookie's choice into <html data-theme>,
# so the page is drawn in the right colours from the first paint.
_DARK = """--bg: #1b1b1a; --fg: #ecebe6; --muted: #a3a29b; --faint: #93928b; --line: #32322f;
    --card: #222220; --side: #161615; --hover: #2c2c29; --accent: #8aa8f5;
    --accent-soft: #24304d; --good: #6fcf97; --good-soft: #1d3326; --bad: #f2877c;
    --bad-soft: #3d2220; --warn: #e0a54a; --warn-soft: #3a2e1a; --focus: #8aa8f5;
    --shadow: none; color-scheme: dark;"""


_CSS = (
    """
/* --faint is for small print: at least 4.5:1 on the cards, the page and the sidebar */
:root { --bg: #fbfbf9; --fg: #1c1c1a; --muted: #6e6d68; --faint: #6c6b66; --line: #e6e5df;
  --card: #ffffff; --side: #f4f3ef; --hover: #ebeae4; --accent: #2f5bd3; --accent-soft: #e8eefc;
  --good: #1e7b45; --good-soft: #e6f4ea; --bad: #b42318; --bad-soft: #fdecea;
  --warn: #9a5b00; --warn-soft: #fdf3e1; --focus: #2f5bd3;
  --shadow: 0 1px 2px rgba(20, 20, 18, .05), 0 1px 1px rgba(20, 20, 18, .03);
  color-scheme: light; }
@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) { """
    + _DARK
    + """ } }
:root[data-theme="dark"] { """
    + _DARK
    + """ }
* { box-sizing: border-box; }
html, body { height: 100%; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 14.5px/1.55 ui-sans-serif, system-ui, -apple-system, "Segoe UI", Inter, sans-serif;
  -webkit-font-smoothing: antialiased; }
.app { display: grid; grid-template-columns: 236px minmax(0, 1fr) 420px; height: 100vh; }
.app.solo { grid-template-columns: minmax(0, 1fr); }
/* left: navigation and conversations */
.side { background: var(--side); border-right: 1px solid var(--line); padding: 14px 10px;
  display: flex; flex-direction: column; gap: 14px; overflow-y: auto; min-height: 0; }
.brand { display: flex; align-items: baseline; justify-content: space-between; padding: 2px 8px; }
.brand strong { font-size: 16px; letter-spacing: -.01em; }
.pill { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: .04em;
  color: var(--good); background: var(--good-soft); border-radius: 999px; padding: 1px 8px; }
.pill.live { color: var(--bad); background: var(--bad-soft); }
.pill.none { color: var(--muted); background: var(--hover); }
.side nav { display: flex; flex-direction: column; gap: 1px; }
.side nav a, .chats button { display: flex; justify-content: space-between; align-items: center;
  width: 100%; padding: 6px 10px; border-radius: 8px; color: var(--fg); text-decoration: none;
  border: 0; background: none; font: inherit; text-align: left; cursor: pointer; }
.side nav a:hover, .chats button:hover { background: var(--hover); }
.side nav a.here, .chats .here button { background: var(--hover); font-weight: 600; }
.badge { background: var(--accent); color: var(--card); border-radius: 10px; padding: 0 7px;
  font-size: 11.5px; font-weight: 600; line-height: 18px; }
.search { display: flex; gap: 6px; padding: 0 2px; }
.search input { flex: 1; min-width: 0; text-transform: uppercase; }
.search.wide { max-width: 360px; }
.section { font-size: 11.5px; font-weight: 600; color: var(--faint); text-transform: uppercase;
  letter-spacing: .05em; padding: 0 10px; display: flex; justify-content: space-between;
  align-items: center; }
.chats { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 1px; }
.chats form { margin: 0; }
.chats button span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chats .none { padding: 0 10px; }
.status { margin-top: auto; padding: 8px 10px 0; font-size: 12.5px; color: var(--muted);
  border-top: 1px solid var(--line); line-height: 1.8; }
.status .loop { color: var(--muted); text-decoration: none; }
.status .loop:hover { color: var(--fg); }
form.theme { display: flex; align-items: center; gap: 4px; margin-top: 6px; }
form.theme span { margin-right: 4px; }
form.theme button { padding: 1px 8px; font-size: 12px; border-radius: 999px; }
form.theme button.on { background: var(--accent-soft); border-color: var(--accent);
  color: var(--fg); font-weight: 600; }
.card form.theme { margin-top: 8px; font-size: 12.5px; color: var(--muted); }
.status .loop .why { color: var(--warn); }
.console { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 12px 14px; font: 12px/1.5 ui-monospace, Menlo, Consolas, monospace;
  white-space: pre-wrap; overflow-wrap: anywhere; max-height: 70vh; overflow-y: auto; }
/* the frame: the strategy switcher, the tabs, the status line */
.switcher { position: relative; }
.switcher summary { list-style: none; display: flex; align-items: center; gap: 10px;
  padding: 6px 8px; border-radius: 10px; cursor: pointer; }
.switcher summary::-webkit-details-marker { display: none; }
.switcher summary:hover, .switcher[open] summary { background: var(--hover); }
.switcher .mark { flex: none; width: 28px; height: 28px; border-radius: 7px; color: #fff;
  display: inline-flex; align-items: center; justify-content: center; font-weight: 700;
  font-size: 13px; }
.who { display: flex; flex-direction: column; flex: 1; min-width: 0; line-height: 1.3; }
.who strong { font-size: 14.5px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.who .sub { font-size: 12px; color: var(--muted); overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; }
.switcher .menu { position: absolute; z-index: 20; left: 0; right: 0; top: calc(100% + 4px);
  background: var(--card);
  border: 1px solid var(--line); border-radius: 12px; box-shadow: var(--shadow); padding: 6px; }
.switcher ul { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column;
  gap: 2px; }
.switcher form { margin: 0; }
.switcher .item { display: flex; align-items: center; gap: 10px; width: 100%; padding: 8px;
  border: 0; border-radius: 8px; background: none; color: var(--fg); font: inherit;
  text-align: left; cursor: pointer; min-height: 44px; box-sizing: border-box; }
.switcher button.item:hover { background: var(--hover); }
.switcher .item.here { background: var(--hover); cursor: default; }
.switcher .new { margin: 6px 8px 4px; font-size: 13px; display: flex; gap: 14px;
  flex-wrap: wrap; }
.side nav .nav-gap { height: 10px; }
.side nav a.foot { color: var(--muted); }
.side nav a.foot.here { color: var(--fg); }
.statusline { position: sticky; top: 0; z-index: 10; display: flex; flex-wrap: wrap;
  align-items: center; gap: 8px 14px; padding: 9px 32px; background: var(--bg);
  border-bottom: 1px solid var(--line); font-size: 13px; color: var(--muted); }
.statusline .segs { display: flex; flex-wrap: wrap; gap: 4px 16px; flex: 1; min-width: 0; }
.statusline .seg { color: var(--muted); text-decoration: none; white-space: nowrap; }
.statusline a.seg:hover { color: var(--fg); }
.statusline .seg.bad { color: var(--bad); font-weight: 600; }
.statusline .why { color: var(--warn); }
.statusline.stopped { background: var(--bad-soft); border-bottom-color: var(--bad); }
.statusline .search { width: 200px; }
.statusline form { margin: 0; }
.statusline .stopper button { white-space: nowrap; }
.subtabs { display: flex; gap: 4px 18px; flex-wrap: wrap; max-width: 1040px;
  margin: 0 auto 16px; border-bottom: 1px solid var(--line); font-size: 14px; }
.subtabs a { color: var(--muted); text-decoration: none; padding: 6px 0; margin-bottom: -1px;
  border-bottom: 2px solid transparent; }
.subtabs a:hover { color: var(--fg); }
.subtabs a.here { color: var(--fg); font-weight: 600; border-bottom-color: var(--accent); }
.chat-head .scope { font-size: 12.5px; white-space: nowrap; overflow: hidden;
  text-overflow: ellipsis; max-width: 120px; }
/* center: the open page */
.center { overflow-y: auto; padding: 0 0 56px; min-width: 0; }
.center > .subtabs { margin-top: 18px; padding: 0 32px; box-sizing: content-box; }
.center .inner { padding: 22px 32px 0; }
.center .inner { max-width: 1040px; margin: 0 auto; }
h1 { font-size: 24px; letter-spacing: -.015em; margin: 0 0 14px; }
h2 { font-size: 15px; margin: 28px 0 10px; }
a { color: var(--accent); text-decoration-thickness: 1px; text-underline-offset: 2px; }
.bar { display: flex; flex-wrap: wrap; gap: 10px 18px; align-items: center;
  justify-content: space-between; margin-bottom: 16px; color: var(--muted); }
.switch { display: flex; gap: 10px; align-items: center; margin: 0; }
.dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 8px;
  background: currentColor; vertical-align: 1px; }
.lead { margin: 0 0 12px; }
.nowrap { white-space: nowrap; }
.facts { color: var(--muted); font-size: 13px; margin: 12px 0; padding-left: 18px; }
.help { color: var(--muted); font-size: 13px; margin: 12px 0; }
.help li { margin: 4px 0; }
.tiles { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 12px; }
.tile { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 14px 16px 12px; box-shadow: var(--shadow); min-width: 0; }
.tile .label { color: var(--muted); font-size: 12.5px; overflow: hidden; text-overflow: ellipsis;
  white-space: nowrap; }
.tile .value { font-size: 22px; font-weight: 600; letter-spacing: -.01em;
  font-variant-numeric: tabular-nums; margin: 2px 0; }
.tile .sub { color: var(--muted); font-size: 12.5px; min-height: 18px; }
.spark { display: block; margin-top: 4px; }
.spark.good, .chart.good { color: var(--good); } .spark.bad, .chart.bad { color: var(--bad); }
.chart { display: block; }
.chart.narrow { display: none; }
.chart .line { fill: none; stroke: currentColor; stroke-width: 2; stroke-linejoin: round; }
.chart .area { fill: currentColor; opacity: .08; }
.chart .grid { stroke: var(--line); stroke-width: 1; }
.chart .axis { fill: var(--muted); font-size: 11px; }
.chart .level { stroke: var(--muted); stroke-width: 1; stroke-dasharray: 4 4; }
.chart .level-label { fill: var(--muted); font-size: 11px; paint-order: stroke;
  stroke: var(--card); stroke-width: 4px; stroke-linejoin: round; }
.chart .dot { fill: currentColor; }
.chartbox { padding: 10px 12px 4px; }
.charts { display: grid; grid-template-columns: minmax(0, 1fr); gap: 12px; margin: 12px 0; }
.charts .chartbox, .cals .card { margin: 0; min-width: 0; }
.charthead { display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  font-weight: 600; font-size: 13.5px; }
.charthead .muted { font-weight: 400; font-size: 12px; }
.cals { display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 12px; }
.cals .card { padding: 10px; }
table.cal { table-layout: fixed; }
table.cal caption { text-align: left; font-weight: 600; font-size: 13.5px; padding: 0 2px 6px; }
table.cal caption span { font-weight: 500; margin-left: 6px; }
table.cal th { text-align: center; padding: 2px; font-size: 11px; }
table.cal td { padding: 3px; height: 42px; vertical-align: top; border: 1px solid var(--line);
  font-size: 11px; }
table.cal td.pad { border: none; }
table.cal td .n { display: block; color: var(--muted); }
table.cal td .pnl { display: block; font-weight: 600; font-size: 10.5px; white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis; }
table.cal td.good { background: var(--good-soft); color: var(--good); }
table.cal td.bad { background: var(--bad-soft); color: var(--bad); }
table.cal td.today .n { color: var(--accent); font-weight: 700; }
.quote { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px;
  margin: -6px 0 12px; }
.quote > * { white-space: nowrap; }
.quote .stamp { font-size: 12px; }
.ranges { margin: 0 0 8px; font-size: 13.5px; }
.chart .cross { stroke: var(--muted); stroke-width: 1; stroke-dasharray: 3 3; }
.chart .spot { fill: currentColor; stroke: var(--card); stroke-width: 2; }
.chart .tip { fill: var(--fg); font-size: 12px; font-weight: 600; paint-order: stroke;
  stroke: var(--card); stroke-width: 4px; stroke-linejoin: round; }
.quote .big { font-size: 30px; font-weight: 600; letter-spacing: -.02em;
  font-variant-numeric: tabular-nums; }
.askform { margin: 12px 0 0; }
.table { overflow-x: auto; background: var(--card); border: 1px solid var(--line);
  border-radius: 12px; box-shadow: var(--shadow); }
table { width: 100%; border-collapse: collapse; }
tr:last-child td { border-bottom: none; }
th, td { text-align: left; padding: 9px 12px; border-bottom: 1px solid var(--line);
  font-variant-numeric: tabular-nums; vertical-align: middle; }
th { white-space: nowrap; color: var(--muted); font-weight: 500; font-size: 12.5px; }
th.num, td.num { text-align: right; white-space: nowrap; }
td.act { text-align: right; white-space: nowrap; width: 1%; }
td.act a { display: inline-block; font-size: 12.5px; padding: 2px 10px; border-radius: 8px;
  border: 1px solid var(--line); color: var(--fg); text-decoration: none; background: var(--card); }
td.act a:hover { border-color: var(--bad); color: var(--bad); }
td a, .nowrap { white-space: nowrap; }
.tk .sym, .what .sym { text-decoration: none; }
.confirm form { margin-right: 10px; }
td .sym { font-weight: 600; text-decoration: none; color: var(--fg); }
td .sym:hover { color: var(--accent); }
.empty { color: var(--muted); background: var(--card); border: 1px dashed var(--line);
  border-radius: 12px; padding: 18px; text-align: center; }
.hint p:first-child { margin-top: 0; }
.hint pre { font: 12px/1.5 ui-monospace, Menlo, Consolas, monospace; background: var(--hover);
  border-radius: 8px; padding: 8px 10px; overflow-x: auto; }
.tabs { font-size: 13.5px; }
.mcphead { display: flex; flex-wrap: wrap; gap: 6px 10px; align-items: baseline; }
.mcphead code { overflow-wrap: anywhere; }
.mcpacts { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0; }
.card.mcp .table { margin-top: 8px; box-shadow: none; }
.notifydest ul { margin: 8px 0 10px; padding-left: 18px; font-size: 13.5px; }
.notifydest li { margin: 2px 0; overflow-wrap: anywhere; }
form.tierform { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
form.tierform label.check { font-size: 12px; }
.filters { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; margin: 0 0 10px; }
.filters label { display: flex; flex-direction: column; gap: 3px; font-size: 12.5px;
  color: var(--muted); }
.filters label.check { flex-direction: row; padding-bottom: 6px; }
.filters input[type=date], .filters select { width: 11em; max-width: 100%; }
.filters input[name=symbol] { width: 7em; }
.pager { display: flex; gap: 16px; align-items: center; margin: 10px 0; font-size: 13.5px; }
label.check { flex-direction: row; align-items: center; gap: 8px; font-size: 13.5px;
  color: var(--fg); }
label.check.live { color: var(--bad); font-weight: 600; margin: 10px 0; }
label.code { display: flex; flex-direction: column; gap: 3px; margin: 8px 0; font-size: 12.5px;
  color: var(--fg); font-weight: 600; }
label.code input { width: 8em; font-size: 17px; letter-spacing: .15em; font-weight: 400; }
.signin { max-width: 24em; }
.signin label { display: flex; flex-direction: column; gap: 3px; margin: 0 0 12px;
  font-size: 13px; }
.signin input { width: 100%; box-sizing: border-box; }
.keysform { max-width: 28em; margin: 10px 0 0; }
.keysform label { display: flex; flex-direction: column; gap: 3px; margin: 0 0 10px;
  font-size: 13px; }
.keysform input, .keysform select { width: 100%; box-sizing: border-box; }
.keysform .muted { font-size: 12px; font-weight: 400; }
.riskform .grid { align-items: start; }
.riskform label .muted { font-size: 11.5px; }
.doctor { list-style: none; padding: 12px 16px; font-size: 13.5px; }
.doctor li { margin: 3px 0; overflow-wrap: anywhere; }
.doctor .note-line { color: var(--muted); margin-top: 8px; }
.doctor .tag { display: inline-block; min-width: 42px; font-weight: 600; font-size: 12px; }
form.inline.rename { display: flex; gap: 6px; align-items: center; }
form.rename input { min-width: 0; width: 14em; padding: 2px 8px; }
td button.link { text-align: left; }
.chats .more a { display: block; padding: 4px 10px; font-size: 12.5px; color: var(--muted); }
.windows .chosen { color: var(--fg); border-bottom: 2px solid var(--accent); }
.windows .sep { display: inline-block; width: 1px; height: 14px; margin: 0 12px;
  background: var(--line); vertical-align: middle; }
.strat-head { display: flex; align-items: center; gap: 12px; flex-wrap: wrap;
  margin: -6px 0 16px; }
.strat-head .muted { font-size: 14px; }
.ready { margin-bottom: 16px; }
.ready-head { display: flex; align-items: center; gap: 14px; flex-wrap: wrap; }
.ready-head h2 { margin: 0; font-size: 16px; }
.ready .meter { flex: 1; max-width: 300px; height: 6px; background: var(--line);
  border-radius: 3px; display: flex; overflow: hidden; }
.ready .meter span { background: var(--accent); border-radius: 3px; }
.todo { list-style: none; padding: 0; margin: 10px 0 0; display: flex; flex-direction: column;
  gap: 8px; }
.todo li { display: flex; justify-content: space-between; align-items: center; gap: 12px; }
.ready p.good { margin: 10px 0 0; }
.strat-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px;
  align-items: start; margin-bottom: 16px; }
.strat-grid .rules { grid-row: span 2; }
.strat-grid .card h2, .money h2 { margin: 0 0 10px; font-size: 16px; }
.card-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; }
.card-head h2 { margin: 0 0 10px; }
.card-head > a, .card-head > .button, .card-head > form { white-space: nowrap; flex: none; }
.rules-form { display: flex; flex-direction: column; gap: 10px; }
.rules-form fieldset.sides { border: 0; padding: 0; margin: 0; display: flex; gap: 16px;
  align-items: center; }
.rules-form fieldset.sides legend { float: left; margin-right: 8px; color: var(--muted);
  font-size: 13px; }
.rules-form .pair { display: flex; gap: 10px; }
.rules-form .pair label { flex: 1; min-width: 0; }
.card .small { font-size: 12.5px; }
.rules-form label:not(.check) { display: flex; flex-direction: column; gap: 4px;
  font-size: 13px; color: var(--muted); }
.rules-form input:not([type=checkbox]), .rules-form textarea { color: var(--fg); }
.rules-form textarea { width: 100%; box-sizing: border-box; font: inherit; font-size: 13.5px; }
.rules-form .primary { align-self: flex-start; }
.facts { display: grid; grid-template-columns: max-content 1fr; gap: 8px 16px; margin: 0;
  font-size: 14px; }
.facts dt { color: var(--muted); }
.facts dd { margin: 0; overflow-wrap: anywhere; }
.money { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px;
  flex-wrap: wrap; border-color: var(--bad-soft); }
.money.on { border-color: var(--bad); }
.money p { margin: 0; max-width: 640px; }
.money-body { display: flex; flex-direction: column; gap: 12px; flex: 1 1 420px; min-width: 0; }
.money form.golive, .money form.move { display: flex; flex-wrap: wrap; gap: 10px;
  align-items: flex-end; max-width: 640px; }
.money form label { display: flex; flex-direction: column; gap: 4px; font-size: 13px;
  color: var(--muted); }
.money form input { width: 9em; }
.money form select { max-width: 16em; }
.money form.confirm { padding: 12px; border: 1px solid var(--bad); border-radius: 10px; }
.money form.confirm p, .money form.confirm ul { flex-basis: 100%; margin: 0; }
.money form.confirm ul { padding-left: 18px; font-size: 13.5px; color: var(--muted); }
.archive { position: relative; }
.archive summary { list-style: none; cursor: pointer; }
.archive summary::-webkit-details-marker { display: none; }
.archive .confirm-row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap;
  margin-top: 10px; max-width: 420px; font-size: 13.5px; }
.filetext { white-space: pre-wrap; background: var(--card); border: 1px solid var(--line);
  border-radius: 12px; padding: 16px; font-size: 13px; overflow-x: auto; }
.newstrat h2 { font-size: 16px; margin: 22px 0 10px; }
.choices { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
  gap: 12px; }
.choice { display: flex; flex-direction: column; gap: 6px; background: var(--card);
  border: 1px solid var(--line); border-radius: 12px; padding: 14px 16px; cursor: pointer;
  position: relative; }
.choice input { position: absolute; opacity: 0; }
.choice span { font-size: 13px; color: var(--muted); }
.choice:has(input:checked) { border: 2px solid var(--accent); background: var(--accent-soft);
  padding: 13px 15px; }
.choice:has(input:focus-visible) { outline: 2px solid var(--focus); outline-offset: 2px; }
.newstrat .acts { margin-top: 16px; display: flex; justify-content: flex-end; gap: 10px; }
@media (max-width: 900px) {
  .strat-grid { grid-template-columns: 1fr; }
  .strat-grid .rules { grid-row: auto; } }
.acts form { margin: 0; }
.strat-grid > * { min-width: 0; }
.rules-form select { max-width: 100%; }
.scans .todo li { flex-wrap: wrap; }
.scans .acts a { white-space: nowrap; }
.acts { display: inline-flex; flex-wrap: wrap; gap: 4px 12px; justify-content: flex-end;
  align-items: center; }
.story { list-style: none; padding: 0; margin: 16px 0; background: var(--card);
  border: 1px solid var(--line); border-radius: 12px; }
.story li { display: grid; grid-template-columns: 120px 130px 1fr; gap: 12px;
  padding: 10px 16px; border-top: 1px solid var(--line); }
.story li:first-child { border-top: none; }
.story .when { color: var(--muted); font-size: 13px; }
.story .what { overflow-wrap: anywhere; }
@media (max-width: 640px) {
  .story li { grid-template-columns: 1fr; gap: 2px; } }
.dot.warn { color: var(--warn); }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 14px 16px; margin: 10px 0; box-shadow: var(--shadow); }
.card .order { font-weight: 600; } .muted { color: var(--muted); font-size: 13px; }
.confirm { border-color: var(--bad); }
a.btn { display: inline-block; font-size: 12.5px; padding: 1px 9px; border-radius: 8px;
  border: 1px solid var(--line); color: var(--fg); text-decoration: none; background: var(--card);
  white-space: nowrap; }
a.btn:hover { border-color: var(--accent); color: var(--accent); }
.review { border-color: var(--accent); max-width: 680px; }
.review.confirm { border-color: var(--bad); }
.review .tk { margin: 10px 0; }
.review .acts, .review .acts form { display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
  margin: 10px 0 0; }
.review .acts form { margin: 0; }
.checks summary { cursor: pointer; color: var(--muted); font-size: 13px; }
.checks ul { list-style: none; padding-left: 4px; margin: 6px 0; font-size: 13px; }
.replace ul { margin: 4px 0 6px; padding-left: 20px; }
.tradeform .wide { grid-column: 1 / -1; }
.tradeform .muted, .exitform .muted, .optform .muted { margin: 10px 0; }
.exitform p, .optform p { margin: 0 0 10px; }
.exits { margin: 8px 0; display: flex; gap: 8px; }
.chain h3 { font-size: 13.5px; margin: 16px 0 6px; }
.flash { background: var(--accent-soft); border-radius: 10px; padding: 9px 14px; margin: 0 0 16px; }
.halted { background: var(--bad-soft); color: var(--bad); border: 1px solid var(--bad);
  border-radius: 10px; padding: 9px 14px; margin: 0 0 16px; }
.halted a { color: inherit; font-weight: 600; }
.good { color: var(--good); } .bad { color: var(--bad); } .warn { color: var(--warn); }
.started { display: flex; flex-wrap: wrap; gap: 8px 12px; align-items: center; }
.started form { margin: 0 0 0 auto; }
ol.steps { list-style: none; padding: 0; margin: 0; display: grid; gap: 10px; }
.step p { margin: 0 0 6px; } .step p:last-child { margin-bottom: 0; }
.step.done { opacity: .75; } ol.steps .card { margin: 0; }

.pack h2 { margin-top: 0; } .sha { overflow-wrap: anywhere; }

.meter { height: 8px; border-radius: 4px; background: var(--line); overflow: hidden;
  margin: 8px 0; }
.meter span { display: block; height: 100%; background: var(--accent); }
.meter span.good { background: var(--good); } .meter span.bad { background: var(--bad); }
.challenge h2 { margin-top: 0; }
button { font: inherit; font-size: 13.5px; padding: 6px 14px; border-radius: 8px;
  border: 1px solid var(--line); background: var(--card); color: var(--fg); cursor: pointer; }
button:hover { border-color: var(--faint); }
button:disabled { opacity: .5; cursor: default; }
button.primary { background: var(--accent); border-color: var(--accent); color: var(--card);
  font-weight: 500; }
button.danger { color: var(--bad); border-color: var(--bad); background: var(--card); }
button.small { padding: 2px 10px; font-size: 12.5px; }
button.link { border: 0; background: none; padding: 0; color: var(--accent); }
form.inline { display: inline; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px;
  align-items: end; }
label { display: flex; flex-direction: column; font-size: 12.5px; color: var(--muted); gap: 3px; }
input, select, textarea { font: inherit; padding: 6px 10px; border-radius: 8px;
  border: 1px solid var(--line); background: var(--card); color: var(--fg); }
/* one height for boxes and dropdowns side by side, so their labels line up */
.grid input:not([type=checkbox]):not([type=radio]), .grid select,
.filters input:not([type=checkbox]), .filters select { box-sizing: border-box; height: 34px; }
input:focus, select:focus, textarea:focus { outline: 2px solid var(--focus);
  outline-offset: 1px; border-color: var(--accent); }
a:focus-visible, button:focus-visible, summary:focus-visible {
  outline: 2px solid var(--focus); outline-offset: 2px; border-radius: 4px; }
code { font: 12.5px ui-monospace, Menlo, Consolas, monospace; background: var(--hover);
  border-radius: 4px; padding: 1px 4px; }
/* right: the chat */
.chat { background: var(--card); border-left: 1px solid var(--line); display: flex;
  flex-direction: column; min-height: 0; min-width: 0; }
.chat-head { display: flex; align-items: center; gap: 10px; padding: 12px 16px;
  border-bottom: 1px solid var(--line); }
.chat-head strong { white-space: nowrap; }
.settings { flex: 1; min-width: 0; position: relative; }
.settings summary { list-style: none; cursor: pointer; color: var(--muted); font-size: 13px;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.settings summary::-webkit-details-marker { display: none; }
.settings summary::after { content: " ▾"; }
.settings .menu { position: absolute; z-index: 5; left: 0; right: -60px; top: 26px;
  background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 12px;
  display: flex; flex-direction: column; gap: 12px; box-shadow: 0 8px 24px rgba(0, 0, 0, .12); }
.settings form { display: flex; flex-direction: column; gap: 10px; margin: 0; }
.settings .rename-open { border-top: 1px solid var(--line); padding-top: 12px; }
.settings .rename-open a { font-size: 12.5px; }
.log { flex: 1; overflow-y: auto; padding: 18px 16px; display: flex; flex-direction: column;
  gap: 12px; }
.hello { color: var(--muted); margin: auto 0; text-align: center; padding: 0 12px; }
.hello strong { display: block; color: var(--fg); font-size: 16px; margin-bottom: 4px; }
.msg { overflow-wrap: anywhere; }
.msg.you { align-self: flex-end; background: var(--hover); padding: 8px 13px;
  border-radius: 16px 16px 4px 16px; max-width: 88%; white-space: pre-wrap; }
.msg.agent p { margin: 0 0 8px; } .msg.agent p:last-child { margin-bottom: 0; }
.msg.agent ul, .msg.agent ol { margin: 4px 0 8px; padding-left: 20px; }
.msg.agent h3, .msg.agent h4, .msg.agent h5, .msg.agent h6 { font-size: 14.5px;
  margin: 10px 0 4px; }
.msg.agent pre { background: var(--hover); border-radius: 8px; padding: 8px 10px;
  overflow-x: auto; font-size: 12.5px; }
.msg.agent pre code { background: none; padding: 0; }
.msg.agent .table { box-shadow: none; margin: 6px 0; }
.msg.agent th, .msg.agent td { padding: 5px 8px; font-size: 13px; }
.msg.agent hr { border: 0; border-top: 1px solid var(--line); }
.tools { color: var(--muted); font-size: 12.5px; }
.tools summary { cursor: pointer; width: fit-content; }
.tools div { font: 11.5px/1.45 ui-monospace, Menlo, Consolas, monospace; margin: 4px 0 0 14px;
  overflow-wrap: anywhere; }
.consult[open] { background: var(--bg); border: 1px solid var(--line); border-radius: 10px;
  padding: 6px 10px; }
.consult p { margin: 6px 0 0; overflow-wrap: anywhere; }
.consult .answer { font: inherit; color: var(--fg); margin: 6px 0 0; font-size: 13px; }
.consult .answer p { margin: 0 0 6px; }
.consult .facts { font-size: 11.5px; }
.team-name { color: var(--muted); font-weight: 400; }
.note { color: var(--muted); font-size: 12.5px; white-space: pre-wrap; overflow-wrap: anywhere; }
.note.bad { color: var(--bad); }
.typing { display: flex; gap: 4px; padding: 4px 2px; }
.typing span { width: 6px; height: 6px; border-radius: 50%; background: var(--faint);
  animation: blink 1.2s infinite ease-in-out; }
.typing span:nth-child(2) { animation-delay: .15s; }
.typing span:nth-child(3) { animation-delay: .3s; }
@keyframes blink { 0%, 80%, 100% { opacity: .25; } 40% { opacity: 1; } }
.live { color: var(--bad); font-weight: 600; font-size: 13px; margin: 4px 0; display: block; }
label.live input { margin-right: 6px; }
.tk { background: var(--bg); border: 1px solid var(--line); border-radius: 12px;
  padding: 12px 14px; }
.tk .head { display: flex; justify-content: space-between; gap: 8px; color: var(--muted);
  font-size: 12px; }
.tk .what { font-size: 17px; font-weight: 600; margin: 4px 0 8px; }
.side-buy { color: var(--good); } .side-sell { color: var(--bad); }
.tk dl { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px 10px;
  margin: 0 0 8px; }
.tk dt { color: var(--muted); font-size: 11.5px; }
.tk dd { margin: 0; font-weight: 600; font-variant-numeric: tabular-nums; }
.tk .why { font-size: 13px; margin: 0 0 10px; }
/* Signals: what waits for you, then each idea with its fate */
.chips { display: flex; gap: 6px; flex-wrap: wrap; margin: 0 0 16px; }
.chips a { border: 1px solid var(--line); background: var(--card); border-radius: 999px;
  padding: 6px 13px; font-size: 13px; color: var(--fg); text-decoration: none;
  min-height: 22px; }
.chips a[aria-current] { border: 2px solid var(--accent); background: var(--accent-soft);
  padding: 5px 12px; font-weight: 600; }
.inboxcard { border: 2px solid var(--accent); margin: 0 0 12px; }
.inboxcard.live-card { border-color: var(--bad); }
.inboxcard .from { font-size: 12.5px; margin: 0 0 6px; }
.inboxcard .said { font-style: italic; }
.inboxcard .acts { display: flex; flex-wrap: wrap; gap: 8px; align-items: flex-start; }
.inboxcard .acts form.inline { margin: 0; }
details.change > summary { list-style: none; cursor: pointer; border: 1px solid var(--line);
  border-radius: 8px; padding: 6px 12px; background: var(--card); font-size: 14px; }
details.change > summary::-webkit-details-marker { display: none; }
details.change[open] { flex: 1 1 100%; }
details.change[open] > summary { display: inline-block; margin-bottom: 8px; }
details.change form.changes { display: flex; flex-wrap: wrap; gap: 8px 12px;
  align-items: flex-end; margin: 0 0 6px; }
details.change form.changes label { display: flex; flex-direction: column; gap: 4px;
  font-size: 12.5px; color: var(--muted); }
details.change form.changes input { width: 110px; }
details.idea { margin: 24px 0 0; }
details.idea > summary { cursor: pointer; font-weight: 600; font-size: 15px; }
.fate { font-weight: 600; white-space: nowrap; }
.fate.ordered { color: var(--good); } .fate.waiting { color: var(--accent); }
.fate.rejected, .fate.expired, .fate.skipped { color: var(--muted); }
.fate.working { color: var(--warn); }
.tk .reviewer { font-size: 13px; margin: 0 0 10px; padding: 6px 8px; border-radius: 8px; }
.tk .reviewer.good { background: var(--good-soft); }
.tk .reviewer.warn { background: var(--warn-soft); }
.tk .reviewer.bad { background: var(--bad-soft); }
.tk .done { font-weight: 600; font-size: 13px; }
.tk form { display: flex; gap: 8px; margin: 0; }
.tk pre { white-space: pre-wrap; overflow-wrap: anywhere; margin: 0 0 10px;
  font: 12.5px/1.45 ui-monospace, Menlo, Consolas, monospace; }
.tk.inboxcard, .card.notify { background: var(--card); box-shadow: var(--shadow); margin: 10px 0;
  padding: 14px 16px; max-width: 620px; }
.tk .from { margin: 0 0 10px; }
.tk .acts { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.tk .acts form.inline { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.nokey { color: var(--warn); }
.nokey-note { color: var(--warn); font-size: 12.5px; margin: 0; }
.side nav a.chat-tab, .chat-close, .sheet-list { display: none; }
.compose { padding: 10px 12px 12px; }
.compose .box { display: flex; gap: 8px; align-items: flex-end; border: 1px solid var(--line);
  border-radius: 14px; padding: 6px 6px 6px 12px; background: var(--bg); }
.compose .box:focus-within { border-color: var(--focus); box-shadow: 0 0 0 1px var(--focus); }
.compose textarea { flex: 1; resize: none; min-height: 40px; max-height: 200px; border: 0;
  background: none; padding: 6px 0; outline: none; }
.compose .hint { color: var(--faint); font-size: 11.5px; margin: 5px 4px 0; }
.compose .said { color: var(--bad); font-size: 12.5px; margin: 0 4px 6px; }
/* the Marketplace: a search, category chips, then cards in sections; a plugin's page */
.mkt-search { display: flex; gap: 8px; margin: 2px 0 14px; flex-wrap: wrap; }
.mkt-search input { flex: 1; min-width: 180px; max-width: 520px; }
.chips { display: flex; gap: 6px; margin: 0 0 6px; overflow-x: auto; padding-bottom: 4px; }
.chip { border: 1px solid var(--line); border-radius: 999px; padding: 4px 12px; font-size: 13px;
  color: var(--fg); background: var(--card); text-decoration: none; white-space: nowrap; }
.chip.on { background: var(--accent-soft); border-color: var(--accent); color: var(--accent); }
.mkt-sec { margin: 22px 0 10px; font-size: 16px; }
.mgrid { display: grid; grid-template-columns: repeat(auto-fill, minmax(230px, 1fr)); gap: 12px; }
.pcard { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
  padding: 14px; display: flex; flex-direction: column; gap: 8px; text-decoration: none;
  color: var(--fg); min-width: 0; }
.pcard:hover, .pcard:focus-visible { border-color: var(--accent); }
.phead { display: flex; gap: 10px; align-items: center; min-width: 0; }
.picon { width: 36px; height: 36px; border-radius: 9px; display: grid; place-items: center;
  font-weight: 700; color: #fff; flex: none; font-size: 15px; }
.picon.big { width: 52px; height: 52px; border-radius: 13px; font-size: 21px; }
.pname { font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.ppub { font-size: 12px; color: var(--muted); }
.ppub .ok { color: var(--accent); }
.pinside { font-size: 12px; color: var(--muted); }
.ppitch { font-size: 13.5px; line-height: 1.45; flex: 1; }
.pchips { display: flex; gap: 5px; flex-wrap: wrap; }
.pchips span { font-size: 11.5px; border-radius: 6px; padding: 1px 7px; background: var(--hover);
  color: var(--muted); }
.pchips .bad { background: var(--bad-soft); color: var(--bad); }
.pchips .good { background: var(--good-soft); color: var(--good); }
.pchips .warn { background: var(--warn-soft); color: var(--warn); }
.pstate { font-size: 12.5px; color: var(--muted); }
.pstate.good { color: var(--good); font-weight: 600; }
.pstate.warn { color: var(--warn); font-weight: 600; }
.pdetail { display: grid; grid-template-columns: minmax(0, 1fr) 240px; gap: 22px; }
.pdetail-head { display: flex; gap: 14px; align-items: center; margin-bottom: 10px; }
.pdetail aside { align-self: start; }
.pfacts dt { color: var(--muted); font-size: 12.5px; margin-top: 10px; }
.pfacts dd { margin: 2px 0 0; overflow-wrap: anywhere; }
.plist { margin: 6px 0 14px; padding-left: 18px; }
.plist li { margin: 5px 0; }
.plist .live { color: var(--bad); font-weight: 600; display: list-item; font-size: inherit;
  margin: 5px 0; }
.plist .code { color: var(--warn); }
.guard { border-left: 3px solid var(--good); padding: 8px 12px; background: var(--good-soft);
  border-radius: 0 8px 8px 0; font-size: 13.5px; margin: 6px 0 14px; }
@media (max-width: 1250px) { .pdetail { grid-template-columns: 1fr; } }
@media (max-width: 1250px) { .app { grid-template-columns: 200px minmax(0, 1fr) 360px; } }
/* a narrow screen: the sidebar becomes a bar on top, and the chat a full-screen sheet that
   the Chat tab opens (#chat) and Close shuts, with the saved chats in a list at its top */
@media (max-width: 900px) {
  .app { display: block; height: auto; }
  .side { flex-direction: row; flex-wrap: wrap; align-items: center; gap: 8px;
    border-right: none; border-bottom: 1px solid var(--line); padding: 10px 8px; }
  .side nav { flex-direction: row; flex-wrap: wrap; }
  .side nav a { width: auto; gap: 6px; }
  .section, .side .chats, .status { display: none; }
  .center { overflow: visible; padding: 0 0 18px; }
  .center .inner { padding: 16px 16px 0; }
  .center > .subtabs { padding: 0 16px; margin-top: 12px; overflow-x: auto; flex-wrap: nowrap; }
  .statusline { padding: 8px 16px; position: static; }
  .statusline .segs { flex: 1 1 100%; }
  .statusline .search { width: auto; flex: 1; }
  .side .switcher { flex: 1 1 100%; }
  .side nav a.foot { display: none; }
  .side nav .nav-gap { display: none; }
  .side nav a.chat-tab { display: flex; background: var(--accent); color: var(--card);
    font-weight: 600; }
  .chat { display: none; position: fixed; inset: 0; z-index: 30; border-left: none;
    height: 100%; height: 100dvh; }
  .chat:target { display: flex; }
  .chat-close { display: inline-block; margin-left: auto; font-size: 13px; }
  .sheet-list { display: block; border-bottom: 1px solid var(--line); padding: 6px 12px; }
  .sheet-list summary { cursor: pointer; color: var(--muted); font-size: 13px; }
  .sheet-list .chats { max-height: 40vh; overflow-y: auto; padding: 6px 0; }
  .sheet-list .chats button { display: flex; width: 100%; padding: 8px 10px; border: 0;
    border-radius: 8px; background: none; color: var(--fg); text-align: left; }
  .sheet-list .chats .here button { background: var(--hover); font-weight: 600; }
  .chat-head .settings .menu { right: 0; } }
/* a phone: each table row becomes a card, so nothing (Close, Cancel, P&L) sits off-screen to
   the right: the first column heads it, the rest sit two to a line with their names above,
   and the last (actions, or a long detail) takes a line of its own */
@media (max-width: 640px) {
  .table.stack { overflow: visible; background: none; border: 0; box-shadow: none; }
  .table.stack table, .table.stack tbody, .table.stack tr { display: block; width: 100%; }
  .table.stack thead { display: none; }
  .table.stack tr { background: var(--card); border: 1px solid var(--line); border-radius: 12px;
    box-shadow: var(--shadow); margin: 0 0 10px; padding: 10px 14px; display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 8px 14px; }
  .table.stack td, .table.stack td.num, .table.stack td.act { display: flex; width: auto;
    flex-direction: column; align-items: flex-start; gap: 1px; text-align: left;
    border: 0; padding: 0; white-space: normal; overflow-wrap: anywhere; min-width: 0; }
  .table.stack td::before { content: attr(data-label); flex: none; color: var(--muted);
    font-size: 11.5px; }
  .table.stack td:first-child, .table.stack td:last-child { grid-column: 1 / -1; }
  .table.stack td:first-child { font-weight: 600; }
  .table.stack td:first-child::before { content: none; }
  .table.stack td[data-label=""] { flex-direction: row; justify-content: flex-end; gap: 6px; }
  .table.stack td:has(form.rename), .table.stack td:nth-child(2):nth-last-child(2) {
    grid-column: 1 / -1; }
  .table.stack form.rename { align-self: stretch; min-width: 0; }
  .table.stack form.rename input { flex: 1; width: auto; }
  .table.stack td[data-label=""]::before { content: none; }
  .table.stack td:empty { display: none; }
  .chart.wide { display: none; } .chart.narrow { display: block; }
  .tk dl { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
"""
)


# Our one script: send chat messages and answers in the background, poll the chat while the
# agent works, and refresh the open page now and then. Every page works without it. A
# message the UI refuses (the chat is busy, or used its budget) goes back in the box, with
# the reason under it. The chat poll also carries the kill switch, so a halt set from the
# CLI or Telegram shows on any open page. A note after an action (?msg=) is dropped from the
# address, so a reload or a refresh doesn't show it again; buttons that post a form are
# disabled after the first click; and nothing polls while the tab is hidden. Every page also
# asks the inbox for its count, for the tab's title ("(2) Desk") and the sidebar's badge;
# with notifications turned on (a button on the Inbox and Settings pages) each new ticket
# shows one browser notification, once: the ids already seen are kept in localStorage, and
# the inbox is still asked, slower, while the tab is hidden. A symbol's page asks for its
# price every 15 seconds while it shows, charts that carry their points show the value under
# the pointer, and a 401 from any poll (the key was changed) says how to get the new link.
_SCRIPT = r"""(() => {
  const log = document.getElementById("log");
  const form = document.getElementById("compose");
  const center = document.querySelector(".center");
  const headers = {"X-Opentrader": "fetch"};
  // on your own server, every post carries the session's CSRF token
  const csrfTag = document.querySelector('meta[name="csrf"]');
  const csrf = csrfTag ? csrfTag.content : "";
  let version = log ? log.dataset.v : null;
  let busy = log ? log.dataset.busy === "1" : false;
  let timer = null;
  let refreshed = Date.now();
  const open = new Set();

  // the note is on the page now; keep it out of the address, history and later refreshes
  const url = new URL(location.href);
  if (url.searchParams.has("msg")) {
    url.searchParams.delete("msg");
    url.searchParams.delete("placed");
    history.replaceState(null, "", url.pathname + url.search + url.hash);
  }

  const said = document.getElementById("said");
  const say = (text) => { if (said) { said.textContent = text || ""; said.hidden = !text; } };
  const nearBottom = () => log.scrollHeight - log.scrollTop - log.clientHeight < 120;
  const toBottom = () => { log.scrollTop = log.scrollHeight; };

  function buttons(stopping) {
    if (!form) return;
    form.querySelector(".send").hidden = busy;
    const stop = form.querySelector(".stop");
    stop.hidden = !busy;
    stop.disabled = !!stopping;
    stop.textContent = stopping ? "Stopping" : "Stop";
  }

  // a form on the page the user changed and hasn't sent (a ticked Real money box, a typed
  // price): a refresh would put it back as it was
  function edited(root) {
    for (const el of root.querySelectorAll("input, textarea, select")) {
      if (el.type === "checkbox" || el.type === "radio") {
        if (el.checked !== el.defaultChecked) return true;
      } else if (el.tagName === "SELECT") {
        // with no option marked selected, the first one shows
        const opts = [...el.options], marked = opts.some((o) => o.defaultSelected);
        if (opts.some((o, i) => o.selected !== (marked ? o.defaultSelected : i === 0))) {
          return true;
        }
      } else if (el.type !== "hidden" && el.value !== el.defaultValue) return true;
    }
    return false;
  }

  async function refreshCenter() {
    refreshed = Date.now();
    if (!center || center.contains(document.activeElement) || edited(center)) return;
    if (center.querySelector("details.change[open], details.idea[open]")) return;  // being read
    try {
      const r = await fetch(location.pathname + location.search, {headers});
      if (!r.ok) return;
      const doc = new DOMParser().parseFromString(await r.text(), "text/html");
      const fresh = doc.querySelector(".center");
      if (fresh) {
        const note = fresh.querySelector(".flash");
        if (note) note.remove();
        center.innerHTML = fresh.innerHTML;
      }
      for (const part of [".side nav", ".side .chats", ".sheet-chats", ".side .status", ".brand"]) {
        const fresh = doc.querySelector(part), here = document.querySelector(part);
        if (fresh && here) here.innerHTML = fresh.innerHTML;
      }
      notifyButtons();
    } catch (e) {}
  }

  function halted(on) {
    const inner = center && center.querySelector(".inner");
    const banner = inner && inner.querySelector(".halted");
    if (on && inner && !banner) {
      const div = document.createElement("div");
      div.className = "halted";
      div.setAttribute("role", "alert");
      div.innerHTML = '<strong>Trading is halted.</strong> Every new order is blocked until ' +
        'you resume trading on the <a href="/">Desk</a>.';
      const title = inner.querySelector("h1");
      inner.insertBefore(div, title ? title.nextSibling : inner.firstChild);
    } else if (!on && banner) banner.remove();
  }

  // the UI answered 401: the key changed (opentrader ui --new-key), or on a server the
  // session ended. Say how to get back in.
  let isLocked = false;
  function locked() {
    isLocked = true;
    const inner = center && center.querySelector(".inner");
    if (!inner || inner.querySelector(".locked")) return;
    const div = document.createElement("div");
    div.className = "halted locked";
    div.setAttribute("role", "alert");
    div.innerHTML = csrf
      ? '<strong>You were signed out.</strong> <a href="/login">Sign in again</a>.'
      : "<strong>This tab is locked.</strong> The UI's key changed. Run " +
        "<code>opentrader ui</code> in a terminal on this machine to get the new link.";
    inner.insertBefore(div, inner.firstChild);
  }

  function model(name, nokey) {
    const label = document.querySelector(".settings summary .model");
    if (name && label) label.textContent = name;
    const flag = document.querySelector(".settings summary .nokey");
    if (flag) flag.hidden = !nokey;
  }

  async function poll() {
    clearTimeout(timer);
    timer = null;
    if (document.hidden) return;  // picked up again when the tab shows
    try {
      const r = await fetch("/chat/log", {headers});
      if (r.status === 401) { locked(); return; }
      if (r.ok) {
        const s = await r.json();
        halted(!!s.halted);
        if (String(s.v) !== version) {
          log.querySelectorAll("details[data-k]").forEach((d) => {
            if (d.open) open.add(d.dataset.k); else open.delete(d.dataset.k);
          });
          const follow = nearBottom();
          log.innerHTML = s.html;
          log.querySelectorAll("details[data-k]").forEach((d) => {
            if (open.has(d.dataset.k)) d.open = true;
          });
          version = String(s.v);
          if (follow) toBottom();
          model(s.model, s.nokey);
        }
        const settled = busy && !s.busy;
        busy = s.busy;
        buttons(s.stopping);
        if (settled) setTimeout(refreshCenter, 300);  // after the chat is saved
      }
    } catch (e) {}
    clearTimeout(timer);
    if (!document.hidden) timer = setTimeout(poll, busy ? 800 : 5000);
  }

  // Resolves to what the UI said back: "" when it took the message, else why not.
  async function post(action, data) {
    let msg = "";
    try {
      const body = new URLSearchParams(data);
      if (csrf) body.set("_csrf", csrf);
      const r = await fetch(action, {method: "POST", headers, body});
      const json = (r.headers.get("Content-Type") || "").startsWith("application/json");
      if (json) msg = (await r.json()).msg || "";
      else if (!r.ok) msg = `The UI refused that (${r.status}). Reload the page.`;
    } catch (e) {
      msg = "Couldn't reach the UI. Is opentrader ui still running?";
    }
    if (log) poll();
    return msg;
  }

  function refused(text, msg) {
    if (!box.value) { box.value = text; grow(); }  // unless they already typed again
    say(msg);
  }

  const box = form ? form.querySelector("textarea") : null;
  const grow = () => { box.style.height = "auto"; box.style.height = box.scrollHeight + "px"; };

  if (log && form) {
    toBottom();
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      const text = box.value.trim();
      if (!text || busy) return;
      box.value = "";
      grow();
      say("");
      busy = true;
      buttons(false);
      post("/chat/send", {text}).then((msg) => {
        if (msg) refused(text, msg);
        toBottom();
      });
    });
    form.querySelector(".stop").addEventListener("click", (e) => {
      e.preventDefault();
      buttons(true);
      post("/chat/stop", {});
    });
    box.addEventListener("input", grow);
    box.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        form.requestSubmit();
      }
    });
    log.addEventListener("submit", (e) => {
      const f = e.target;
      if (!f.matches("form.answer")) return;
      e.preventDefault();
      const data = new FormData(f);
      if (e.submitter && e.submitter.name) data.set(e.submitter.name, e.submitter.value);
      f.querySelectorAll("button").forEach((b) => { b.disabled = true; });
      post("/chat/answer", data).then((msg) => {
        if (msg && msg !== "Approved." && msg !== "Declined.") {
          say(msg);  // such as: tick Real money first
          f.querySelectorAll("button").forEach((b) => { b.disabled = false; });
        } else say("");
        refreshCenter();
      });
    });
    document.addEventListener("submit", (e) => {
      const f = e.target;
      if (!f.matches("form.askform")) return;
      e.preventDefault();
      if (busy) return;
      busy = true;
      buttons(false);
      post("/chat/send", new FormData(f)).then((msg) => {
        say(msg);
        toBottom();
      });
    });
    buttons(log.dataset.stopping === "1");
    poll();
  }

  // Every other form that posts loads a new page: one click is enough. Its buttons are
  // disabled once the browser has read the form (so the clicked button's value still goes),
  // and a second submit before the page changes is dropped.
  document.addEventListener("submit", (e) => {
    const f = e.target;
    if (e.defaultPrevented || (f.method || "").toLowerCase() !== "post") return;
    if (f.dataset.sent) { e.preventDefault(); return; }
    f.dataset.sent = "1";
    setTimeout(() => f.querySelectorAll("button").forEach((b) => { b.disabled = true; }), 0);
  });
  // a page shown again from the back/forward cache gets its buttons back
  window.addEventListener("pageshow", (e) => {
    if (!e.persisted) return;
    document.querySelectorAll("form[data-sent]").forEach((f) => {
      delete f.dataset.sent;
      f.querySelectorAll("button").forEach((b) => { b.disabled = false; });
    });
  });

  // -- the inbox: a count in the title, and notifications for new tickets --------------
  const ON = "opentrader.notify", SEEN = "opentrader.notified";
  const saved = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) {} },
  };
  const supported = "Notification" in window;
  const notifying = () =>
    supported && Notification.permission === "granted" && saved.get(ON) === "1";
  const title = document.title.replace(/^\(\d+\) /, "");
  let inboxTimer = null;
  let quiet = false;  // just turned on: what's waiting now was seen already

  function count(n) {
    document.title = (n ? `(${n}) ` : "") + title;
    const link = document.querySelector('.side nav a[href="/signals"]');
    if (!link) return;
    let badge = link.querySelector(".badge");
    if (!n) { if (badge) badge.remove(); return; }
    if (!badge) {
      badge = document.createElement("span");
      badge.className = "badge";
      link.appendChild(badge);
    }
    const label = `${n} signal${n === 1 ? "" : "s"} waiting for you`;
    badge.textContent = String(n);
    badge.setAttribute("aria-label", label);
    badge.title = label;
  }

  function seen() {
    try { return JSON.parse(saved.get(SEEN) || "[]"); } catch (e) { return []; }
  }

  function arrived(tickets) {
    const before = new Set(seen());
    const fresh = tickets.filter((t) => !before.has(t.id));
    if (!fresh.length) return;
    saved.set(SEEN, JSON.stringify([...before, ...fresh.map((t) => t.id)].slice(-300)));
    if (quiet || !notifying()) return;
    for (const t of fresh.slice(0, 3)) {
      try {
        const n = new Notification(t.title || "A signal waits for you", {body: t.what, tag: t.id});
        n.onclick = () => { window.focus(); location.href = "/signals"; n.close(); };
      } catch (e) {}
    }
  }

  async function inboxPoll() {
    clearTimeout(inboxTimer);
    inboxTimer = null;
    if (document.hidden && !notifying()) return;  // picked up again when the tab shows
    try {
      const r = await fetch("/inbox/poll", {headers});
      if (r.status === 401) { locked(); return; }
      if (r.ok) {
        const s = await r.json();
        count(s.n);
        arrived(s.tickets || []);
        quiet = false;
      }
    } catch (e) {}
    clearTimeout(inboxTimer);
    inboxTimer = setTimeout(inboxPoll, document.hidden ? 60000 : 15000);
  }

  function notifyButtons() {
    document.querySelectorAll("[data-notify-off]").forEach((s) => { s.hidden = supported; });
    document.querySelectorAll("[data-notify]").forEach((b) => {
      b.hidden = !supported;
      if (!supported) return;
      const blocked = Notification.permission === "denied";
      b.disabled = blocked;
      b.textContent = notifying() ? "Turn notifications off"
        : blocked ? "Notifications are blocked for this site in the browser's settings"
        : "Notify me of new signals";
    });
  }

  document.addEventListener("click", async (e) => {
    const b = e.target.closest ? e.target.closest("[data-notify]") : null;
    if (!b || !supported) return;
    if (notifying()) {
      saved.set(ON, "0");
    } else {
      let answer = Notification.permission;
      if (answer === "default") {
        try { answer = await Notification.requestPermission(); } catch (err) {}
      }
      if (answer === "granted") {
        saved.set(ON, "1");
        quiet = true;
        inboxPoll();
      }
    }
    notifyButtons();
  });

  if (document.querySelector(".side")) {
    notifyButtons();
    inboxPoll();
  }

  // -- a symbol's price, polled while the tab shows -------------------------------------
  let quoteTimer = null;
  async function quotePoll() {
    clearTimeout(quoteTimer);
    quoteTimer = null;
    const box = document.querySelector(".quote[data-quote]");
    if (!box || document.hidden || isLocked) return;  // picked up again when the tab shows
    try {
      const r = await fetch("/symbol/poll?s=" + encodeURIComponent(box.dataset.quote), {headers});
      if (r.status === 401) { locked(); return; }
      if (r.ok) {
        const s = await r.json();
        if (s.html) box.innerHTML = s.html;
      }
    } catch (e) {}
    clearTimeout(quoteTimer);
    if (!document.hidden) quoteTimer = setTimeout(quotePoll, 15000);
  }
  if (document.querySelector(".quote[data-quote]")) quoteTimer = setTimeout(quotePoll, 15000);

  // -- hover values on charts that carry their points (data-points) ---------------------
  const pointsOf = new WeakMap();
  let hovered = null;
  function unhover() {
    if (!hovered) return;
    const g = hovered.querySelector(".hover");
    if (g) g.setAttribute("visibility", "hidden");
    hovered = null;
  }
  document.addEventListener("pointermove", (e) => {
    const svg = e.target.closest ? e.target.closest("svg.chart[data-points]") : null;
    if (svg !== hovered) unhover();
    if (!svg) return;
    let pts = pointsOf.get(svg);
    if (!pts) {
      try { pts = JSON.parse(svg.dataset.points); } catch (err) { return; }
      pointsOf.set(svg, pts);
    }
    const g = svg.querySelector(".hover");
    const box = svg.getBoundingClientRect();
    const vb = svg.viewBox.baseVal;
    if (!g || !pts.length || !box.width) return;
    const x = vb.x + (e.clientX - box.left) * vb.width / box.width;
    let best = pts[0];
    for (const p of pts) if (Math.abs(p[0] - x) < Math.abs(best[0] - x)) best = p;
    const [px, py, label, value] = best;
    const line = g.querySelector(".cross"), spot = g.querySelector(".spot");
    const tip = g.querySelector(".tip");
    line.setAttribute("x1", px); line.setAttribute("x2", px);
    spot.setAttribute("cx", px); spot.setAttribute("cy", py);
    tip.textContent = `${label}  ${value}`;
    const right = px > vb.width / 2;
    tip.setAttribute("x", right ? px - 8 : px + 8);
    tip.setAttribute("text-anchor", right ? "end" : "start");
    g.setAttribute("visibility", "visible");
    hovered = svg;
  });
  document.addEventListener("pointerleave", unhover);

  // a page still waiting on something (an MCP server connecting) looks again soon
  function soon() {
    if (center && center.querySelector("[data-soon]")) {
      setTimeout(() => { if (!document.hidden) refreshCenter().then(soon); }, 3000);
    }
  }
  soon();

  const live = center && center.dataset.live === "1";
  if (live) setInterval(() => { if (!document.hidden) refreshCenter(); }, 30000);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden || isLocked) return;
    if (log && !timer) poll();
    if (!inboxTimer && document.querySelector(".side")) inboxPoll();
    if (live && Date.now() - refreshed > 30000) refreshCenter();
    if (!quoteTimer) quotePoll();
  });
})();
"""
