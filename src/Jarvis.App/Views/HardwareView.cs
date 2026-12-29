using System.Text.Json;
using Jarvis.App.Ui;
using Jarvis.Core.Bridge;

namespace Jarvis.App.Views;

/// <summary>
/// I1/I2: the hardware panel. It shows only readings the sidecar collected from real
/// sources (CPU, memory, disks, temperatures, fans, voltages, GPU, motherboard) and
/// lists any source that is missing. The monitor button runs the sidecar rule loop.
/// </summary>
internal sealed class HardwareView : UserControl
{
    private readonly AppRuntime _runtime;
    private readonly Action<string, string> _log;
    private readonly Action<string> _status;
    private readonly Label _switchNote = Theme.MakeLabel("", Theme.Small, Theme.Amber, 0, 0, 700, 20);
    private readonly Label _resources = Theme.MakeLabel("", Theme.Small, Theme.Text, 0, 0, 500, 120);
    private readonly Label _motherboard = Theme.MakeLabel("", Theme.Small, Theme.Muted, 0, 0, 500, 40);
    private readonly DataGridView _sensors = new();
    private readonly Label _notes = Theme.MakeLabel("", Theme.Small, Theme.Dim, 0, 0, 560, 60);
    private readonly Label _alerts = Theme.MakeLabel("No active alerts.", Theme.Small, Theme.Muted, 0, 0, 560, 56);
    private readonly Label _monitorNote = Theme.MakeLabel("", Theme.Small, Theme.Dim, 0, 0, 560, 20);
    private readonly GlowButton _monitorButton = new("START MONITOR", ButtonKind.Primary, 150);
    private readonly GlowButton _alertsButton = new("ALERTS ON", ButtonKind.Secondary, 120);
    private readonly System.Windows.Forms.Timer _timer = new() { Interval = 2500 };
    private bool _busy;
    private bool _running;
    private bool _rulesEnabled = true;
    private bool _i1 => _runtime.Features.IsEnabled("I1");
    private bool _i2 => _runtime.Features.IsEnabled("I2");

    public HardwareView(AppRuntime runtime, Action<string, string> log, Action<string> status)
    {
        _runtime = runtime; _log = log; _status = status;
        Dock = DockStyle.Fill;
        BackColor = Theme.Bg;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 4, Margin = new Padding(0) };
        root.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 46));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 22));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 74));

        var header = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg };
        header.Controls.Add(Theme.MakeLabel("HARDWARE", Theme.Heading, Theme.Text, 2, 8, 130, 28));
        header.Controls.Add(Theme.MakeLabel("Real readings from this machine. Missing sensors are listed, never guessed.", Theme.Small, Theme.Muted, 136, 15, 560, 20));

        var body = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 2, RowCount = 2, Margin = new Padding(0) };
        body.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 42));
        body.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 58));
        body.RowStyles.Add(new RowStyle(SizeType.Absolute, 150));
        body.RowStyles.Add(new RowStyle(SizeType.Percent, 100));

        var resourceCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(10), Margin = new Padding(0, 0, 8, 8) };
        resourceCard.Controls.Add(Theme.MakeLabel("RESOURCES", Theme.SmallBold, Theme.Cyan, 0, 0, 200, 18));
        _resources.Location = new Point(0, 22);
        _resources.Size = new Size(300, 112);
        _resources.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        resourceCard.Controls.Add(_resources);

        var boardCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(10), Margin = new Padding(0, 0, 0, 8) };
        boardCard.Controls.Add(Theme.MakeLabel("MOTHERBOARD", Theme.SmallBold, Theme.Cyan, 0, 0, 220, 18));
        _motherboard.Location = new Point(0, 22);
        _motherboard.Size = new Size(320, 100);
        _motherboard.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        boardCard.Controls.Add(_motherboard);

        var sensorCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(10), Margin = new Padding(0, 0, 8, 0) };
        sensorCard.Controls.Add(Theme.MakeLabel("SENSORS", Theme.SmallBold, Theme.Cyan, 0, 0, 220, 18));
        Theme.StyleGrid(_sensors);
        _sensors.Columns.Add(Theme.Column("kind", "Kind", 20, 70));
        _sensors.Columns.Add(Theme.Column("label", "Label", 38, 90));
        _sensors.Columns.Add(Theme.Column("value", "Value", 22, 60));
        _sensors.Columns.Add(Theme.Column("source", "Source", 20, 80));
        var sensorHost = new Panel { Dock = DockStyle.Fill, Padding = new Padding(0, 22, 0, 0) };
        sensorHost.Controls.Add(_sensors);
        sensorCard.Controls.Add(sensorHost);

        var infoCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(10), Margin = new Padding(0) };
        infoCard.Controls.Add(Theme.MakeLabel("ALERTS AND SOURCES", Theme.SmallBold, Theme.Cyan, 0, 0, 260, 18));
        _alerts.Location = new Point(0, 24);
        _alerts.Size = new Size(360, 86);
        _alerts.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        _notes.Location = new Point(0, 114);
        _notes.Size = new Size(360, 110);
        _notes.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        infoCard.Controls.Add(_alerts);
        infoCard.Controls.Add(_notes);

        body.Controls.Add(resourceCard, 0, 0);
        body.Controls.Add(boardCard, 1, 0);
        body.Controls.Add(sensorCard, 0, 1);
        body.Controls.Add(infoCard, 1, 1);

        var footer = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg };
        _monitorButton.Location = new Point(0, 16);
        _alertsButton.Location = new Point(158, 16);
        _monitorNote.Location = new Point(286, 22);
        _monitorNote.Size = new Size(330, 20);
        _monitorNote.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
        _monitorButton.Click += async (_, _) => await ToggleMonitorAsync();
        _alertsButton.Click += async (_, _) => await ToggleAlertsAsync();
        footer.Controls.AddRange(new Control[] { _monitorButton, _alertsButton, _monitorNote });

        root.Controls.Add(header, 0, 0);
        root.Controls.Add(_switchNote, 0, 1);
        root.Controls.Add(body, 0, 2);
        root.Controls.Add(footer, 0, 3);
        Controls.Add(root);

        _timer.Tick += async (_, _) => await RefreshAsync();
        Disposed += (_, _) => _timer.Dispose();
        RefreshEnabled();
    }

    private void RefreshEnabled()
    {
        bool on = _i1;
        _switchNote.Visible = !on;
        _switchNote.Text = on ? "" : "The I1 hardware switch is off. Turn it on in features.json to read hardware here.";
        _monitorButton.Enabled = on && _i2 && !_busy;
        _alertsButton.Enabled = on && _i2 && !_busy;
        _monitorButton.Text = _running ? "STOP MONITOR" : "START MONITOR";
        _alertsButton.Text = _rulesEnabled ? "ALERTS ON" : "ALERTS OFF";
        if (!on)
        {
            _resources.Text = "";
            _motherboard.Text = "";
            _sensors.Rows.Clear();
            _notes.Text = "";
            _alerts.Text = "";
            _monitorNote.Text = "";
        }
    }

    public async Task ActivateAsync()
    {
        RefreshEnabled();
        if (!_i1) return;
        _timer.Start();
        await RefreshAsync().ConfigureAwait(true);
    }

    public void Deactivate() => _timer.Stop();

    public async Task RefreshAsync()
    {
        if (IsDisposed || _busy || !_i1) return;
        _busy = true;
        try
        {
            var data = await _runtime.Bridge.CallAsync("hardware.status", null, TimeSpan.FromSeconds(30)).ConfigureAwait(true);
            if (IsDisposed) return;
            Apply(data);
            _monitorNote.ForeColor = Theme.Dim;
        }
        catch (BridgeException e)
        {
            if (!IsDisposed) _monitorNote.ForeColor = Theme.Amber;
            if (!IsDisposed) _monitorNote.Text = "Hardware read failed: " + e.Message;
        }
        catch (Exception e)
        {
            if (!IsDisposed) _monitorNote.ForeColor = Theme.Amber;
            if (!IsDisposed) _monitorNote.Text = "Hardware read failed: " + e.Message;
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) { _monitorButton.Enabled = _i1 && _i2; _alertsButton.Enabled = _i1 && _i2; }
        }
    }

    private void Apply(JsonElement data)
    {
        if (data.ValueKind != JsonValueKind.Object) return;
        var res = data.TryGetProperty("resources", out var r) && r.ValueKind == JsonValueKind.Object ? r : default;
        var lines = new List<string>();
        string cpu = Num(res, "cpu_percent");
        string count = res.ValueKind == JsonValueKind.Object && res.TryGetProperty("cpu_count", out var c) && c.TryGetInt32(out var n) ? n.ToString() : "?";
        string model = Str(res, "cpu_model");
        lines.Add("CPU  " + (cpu.Length > 0 ? cpu + "%" : "not read") + "  ·  " + count + " cores" + (model.Length > 0 ? "  ·  " + model : ""));
        if (res.ValueKind == JsonValueKind.Object && res.TryGetProperty("memory", out var mem) && mem.ValueKind == JsonValueKind.Object)
        {
            string total = Num(mem, "total_gb"), used = Num(mem, "used_gb"), pct = Num(mem, "percent");
            lines.Add(total.Length > 0 ? $"Memory  {used} / {total} GB ({pct}%)" : "Memory  not read");
        }
        if (res.ValueKind == JsonValueKind.Object && res.TryGetProperty("disks", out var disks) && disks.ValueKind == JsonValueKind.Array)
        {
            foreach (var d in disks.EnumerateArray())
            {
                if (d.ValueKind != JsonValueKind.Object) continue;
                lines.Add($"Disk {Str(d, "mount")}  {Num(d, "used_percent")}% used  ·  {Num(d, "free_gb")} GB free of {Num(d, "total_gb")} GB");
            }
        }
        string uptime = Num(res, "uptime_s");
        string procs = res.ValueKind == JsonValueKind.Object && res.TryGetProperty("processes", out var pr) && pr.TryGetInt32(out var pn) ? pn.ToString() : "?";
        lines.Add("Uptime  " + (uptime.Length > 0 ? FormatUptime(double.TryParse(uptime, out var up) ? up : 0) : "not read") + "  ·  Processes " + procs);
        _resources.Text = string.Join("\r\n", lines);

        var board = data.TryGetProperty("motherboard", out var mb) && mb.ValueKind == JsonValueKind.Object ? mb : default;
        var boardLines = new List<string>();
        foreach (var (key, title) in new[] { ("vendor", "Board vendor"), ("board", "Board"), ("bios", "BIOS"), ("system_vendor", "System vendor"), ("product", "Product") })
        {
            string value = Str(board, key);
            if (value.Length > 0) boardLines.Add(title + ": " + value);
        }
        _motherboard.Text = boardLines.Count > 0 ? string.Join("\r\n", boardLines) : "Motherboard details are not exposed on this machine.";

        _sensors.Rows.Clear();
        var sensors = data.TryGetProperty("sensors", out var s) && s.ValueKind == JsonValueKind.Object ? s : default;
        if (sensors.ValueKind == JsonValueKind.Object)
        {
            foreach (var t in List(sensors, "temperatures"))
                _sensors.Rows.Add("Temperature", Str(t, "label"), Num(t, "celsius") + " °C", Str(t, "source"));
            foreach (var f in List(sensors, "fans"))
                _sensors.Rows.Add("Fan", Str(f, "label"), Num(f, "rpm") + " RPM", Str(f, "source"));
            foreach (var v in List(sensors, "voltages"))
                _sensors.Rows.Add("Voltage", Str(v, "label"), Num(v, "volts") + " V", Str(v, "source"));
            foreach (var g in List(sensors, "gpus"))
                _sensors.Rows.Add("GPU", Str(g, "label"), Num(g, "celsius") + " °C · " + Num(g, "utilization_percent") + "% · " + Num(g, "memory_used_mb") + "/" + Num(g, "memory_total_mb") + " MB", Str(g, "source"));
            var noteLines = new List<string>();
            if (sensors.TryGetProperty("notes", out var notes) && notes.ValueKind == JsonValueKind.Array)
                foreach (var item in notes.EnumerateArray())
                    if (item.ValueKind == JsonValueKind.String) noteLines.Add("· " + item.GetString());
            if (sensors.TryGetProperty("sources", out var sources) && sources.ValueKind == JsonValueKind.Array)
            {
                var names = sources.EnumerateArray().Where(x => x.ValueKind == JsonValueKind.String).Select(x => x.GetString()).ToList();
                noteLines.Add(names.Count > 0 ? "Sources: " + string.Join(", ", names) : "Sources: none answered");
            }
            _notes.Text = string.Join("\r\n", noteLines);
        }

        _rulesEnabled = data.TryGetProperty("rules_enabled", out var re) && re.ValueKind == JsonValueKind.True;
        if (data.TryGetProperty("monitor", out var monitor) && monitor.ValueKind == JsonValueKind.Object)
            _running = monitor.TryGetProperty("running", out var run) && run.ValueKind == JsonValueKind.True;
        var alertLines = new List<string>();
        foreach (var a in List(data, "alerts"))
            alertLines.Add((Str(a, "severity").ToUpperInvariant() + ":  " + Str(a, "message")).Trim());
        _alerts.Text = alertLines.Count > 0 ? string.Join("\r\n", alertLines.Take(3)) : (data.TryGetProperty("rules_enabled", out var on) && on.ValueKind == JsonValueKind.True ? "No active alerts." : "Rule alerts are off (I2 switch).");
        _alerts.ForeColor = alertLines.Any(l => l.StartsWith("CRITICAL", StringComparison.Ordinal)) ? Theme.Red : alertLines.Count > 0 ? Theme.Amber : Theme.Muted;

        int interval = monitor.ValueKind == JsonValueKind.Object && monitor.TryGetProperty("interval_s", out var iv) && iv.TryGetInt32(out var isec) ? isec : 10;
        _monitorNote.Text = _running ? $"Monitor runs every {interval} s and sends new rule alerts to Chef." : "Monitor is stopped. Readings refresh while this panel is open.";
        _monitorButton.Text = _running ? "STOP MONITOR" : "START MONITOR";
        _alertsButton.Text = _rulesEnabled ? "ALERTS ON" : "ALERTS OFF";
    }

    private async Task ToggleMonitorAsync()
    {
        if (_busy || !_i1 || !_i2) return;
        _busy = true;
        try
        {
            var data = await _runtime.Bridge.CallAsync("hardware.monitor", new Dictionary<string, object?> { ["enabled"] = !_running, ["interval_s"] = 10 }, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            bool running = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("monitor", out var m) && m.ValueKind == JsonValueKind.Object && m.TryGetProperty("running", out var r) && r.ValueKind == JsonValueKind.True;
            _log("hardware", running ? "Hardware monitor started (10 s)." : "Hardware monitor stopped.");
            _status(running ? "Hardware monitor is running." : "Hardware monitor is stopped.");
        }
        catch (Exception e)
        {
            if (!IsDisposed) _monitorNote.Text = "Monitor change failed: " + e.Message;
            _log("hardware", "Monitor change failed: " + e.Message);
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) RefreshEnabled();
        }
        await RefreshAsync().ConfigureAwait(true);
    }

    private async Task ToggleAlertsAsync()
    {
        if (_busy || !_i1 || !_i2) return;
        _busy = true;
        try
        {
            var patch = new Dictionary<string, object?> { ["enabled"] = !_rulesEnabled };
            var data = await _runtime.Bridge.CallAsync("hardware.rules", new Dictionary<string, object?> { ["patch"] = patch }, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            bool enabled = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("rules", out var rules) && rules.ValueKind == JsonValueKind.Object && rules.TryGetProperty("enabled", out var en) && en.ValueKind == JsonValueKind.True;
            _log("hardware", enabled ? "Hardware alert rules are on." : "Hardware alert rules are off.");
            _status(enabled ? "Hardware alerts are on." : "Hardware alerts are off.");
        }
        catch (Exception e)
        {
            if (!IsDisposed) _monitorNote.Text = "Alert setting failed: " + e.Message;
            _log("hardware", "Alert setting failed: " + e.Message);
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) RefreshEnabled();
        }
        await RefreshAsync().ConfigureAwait(true);
    }

    private static IEnumerable<JsonElement> List(JsonElement obj, string key)
    {
        if (obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var arr) && arr.ValueKind == JsonValueKind.Array)
            foreach (var item in arr.EnumerateArray()) if (item.ValueKind == JsonValueKind.Object) yield return item;
    }

    private static string Str(JsonElement obj, string key) =>
        obj.ValueKind == JsonValueKind.Object && obj.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() ?? "" : "";

    private static string Num(JsonElement obj, string key)
    {
        if (obj.ValueKind != JsonValueKind.Object || !obj.TryGetProperty(key, out var v) || v.ValueKind != JsonValueKind.Number) return "";
        return v.TryGetInt64(out var whole) ? whole.ToString() : v.GetDouble().ToString("0.#", System.Globalization.CultureInfo.InvariantCulture);
    }

    private static string FormatUptime(double seconds)
    {
        if (seconds <= 0) return "0m";
        int total = (int)seconds;
        int days = total / 86400, hours = total % 86400 / 3600, minutes = total % 3600 / 60;
        if (days > 0) return $"{days}d {hours}h";
        if (hours > 0) return $"{hours}h {minutes}m";
        return $"{minutes}m";
    }
}
