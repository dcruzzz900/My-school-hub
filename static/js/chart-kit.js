/* Shared helpers for the Chart.js charts (role-charts.js, dashboard-charts.js). Loaded after Chart.js, before those files.
   - label(): wraps a category label onto several lines (Chart.js draws array labels as lines) and never drops characters;
   - valuePlugin: prints each bar's number above it, so figures are readable without hovering;
   - grow(): gives a chart the width its categories need and lets it scroll sideways inside its panel instead of cramming labels;
   - doughnutLabels(): legend entries that carry the count and percentage. */
(function () {
  "use strict";
  function wrap(text, max) {
    var words = String(text).split(/\s+/).filter(Boolean), lines = [], cur = "";
    words.forEach(function (w) { var t = cur ? cur + " " + w : w; if (!cur || t.length <= max) { cur = t; } else { lines.push(cur); cur = w; } });
    if (cur) { lines.push(cur); }
    return lines.length > 1 ? lines : (lines[0] || "");
  }
  var valuePlugin = {
    id: "shValues",
    afterDatasetsDraw: function (chart) {
      var t = chart.config.type; if (t !== "bar" || (chart.options.scales && chart.options.scales.x && chart.options.scales.x.stacked)) { return; }
      var ctx = chart.ctx, size = Math.max(10, (chart.options.font && chart.options.font.size) || 11);
      ctx.save(); ctx.textAlign = "center"; ctx.textBaseline = "bottom"; ctx.font = "700 " + size + "px " + (Chart.defaults.font.family || "sans-serif");
      ctx.fillStyle = getComputedStyle(document.documentElement).getPropertyValue("--ink").trim() || "#12234a";
      chart.data.datasets.forEach(function (ds, i) {
        var meta = chart.getDatasetMeta(i); if (meta.hidden) { return; }
        meta.data.forEach(function (bar, k) { var v = ds.data[k]; if (v == null) { return; } ctx.fillText(String(Math.round(v * 10) / 10) + (chart.options.shSuffix || ""), bar.x, bar.y - 3); });
      });
      ctx.restore();
    }
  };
  function grow(wrapper, count, series, perBar) {
    if (!wrapper) { return; }
    var scroller = wrapper.parentElement, avail = scroller ? scroller.clientWidth : wrapper.clientWidth;
    var natural = Math.max(0, count * ((series || 1) * (perBar || 26) + 22));
    wrapper.style.width = natural > avail && avail > 0 ? natural + "px" : "";
    if (scroller && scroller.classList.contains("rc-scroll")) {
      var hint = scroller.nextElementSibling && scroller.nextElementSibling.classList.contains("rc-hint") ? scroller.nextElementSibling : null;
      if (natural > avail && !hint) { hint = document.createElement("p"); hint.className = "rc-hint"; hint.textContent = "Swipe or scroll sideways to see every item →"; scroller.parentNode.insertBefore(hint, scroller.nextSibling); }
      if (hint) { hint.hidden = !(natural > avail); }
    }
  }
  function doughnutLabels(chart) {
    var d = chart.data, ds = d.datasets[0], total = ds.data.reduce(function (a, b) { return a + (b || 0); }, 0);
    return d.labels.map(function (l, i) {
      var v = ds.data[i] || 0;
      return { text: l + " — " + v + (total ? " (" + Math.round(v * 100 / total) + "%)" : ""), fillStyle: ds.backgroundColor[i], strokeStyle: ds.backgroundColor[i], hidden: false, index: i };
    });
  }
  window.ShChartKit = { wrap: wrap, valuePlugin: valuePlugin, grow: grow, doughnutLabels: doughnutLabels };
  if (typeof Chart !== "undefined") { Chart.register(valuePlugin); }
})();
