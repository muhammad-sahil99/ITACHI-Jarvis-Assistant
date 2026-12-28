using System.Text.Json;
using Jarvis.App.Ui;
using Jarvis.Core.Bridge;

namespace Jarvis.App.Views;

/// <summary>E2/E3: saved skills, model-free replay, and teach-by-demonstration capture.</summary>
internal sealed class SkillsView : UserControl
{
    private readonly AppRuntime _runtime;
    private readonly Action<string> _log;
    private readonly Action<string> _status;
    private readonly DataGridView _grid = new();
    private readonly TextBox _captureName = new();
    private readonly TextBox _captureSite = new();
    private readonly GlowButton _run;
    private readonly GlowButton _delete;
    private readonly GlowButton _refresh;
    private readonly GlowButton _startCapture;
    private readonly GlowButton _stopCapture;
    private readonly Label _note = Theme.MakeLabel("", Theme.Small, Theme.Muted, 0, 0, 600, 20);
    private bool _busy;

    public SkillsView(AppRuntime runtime, Action<string> log, Action<string> status)
    {
        _runtime = runtime;
        _log = log;
        _status = status;
        Dock = DockStyle.Fill;
        BackColor = Theme.Bg;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 5, Margin = new Padding(0) };
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 46));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 42));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 46));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 24));

        var header = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg };
        header.Controls.Add(Theme.MakeLabel("SKILLS", Theme.Heading, Theme.Text, 2, 4, 130, 28));
        header.Controls.Add(Theme.MakeLabel("Saved action sequences. Replay runs without a model; every step keeps its own approval and read-back.", Theme.Small, Theme.Muted, 136, 15, 640, 20));

        Theme.StyleGrid(_grid);
        _grid.Dock = DockStyle.Fill;
        _grid.Columns.AddRange(new DataGridViewColumn[]
        {
            Theme.Column("id", "ID", 16, 80), Theme.Column("name", "NAME", 26, 120), Theme.Column("site", "SITE", 20, 90),
            Theme.Column("source", "SOURCE", 14, 70), Theme.Column("steps", "STEPS", 10, 50), Theme.Column("updated", "UPDATED", 18, 120),
        });
        var gridCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(6), Margin = new Padding(0, 0, 0, 8) };
        gridCard.Controls.Add(_grid);

        var actionRow = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 4, RowCount = 1, Margin = new Padding(0) };
        actionRow.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 130));
        actionRow.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 160));
        actionRow.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 120));
        actionRow.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        _run = new GlowButton("RUN SKILL", ButtonKind.Primary, 120) { Dock = DockStyle.Fill, Margin = new Padding(0, 2, 8, 2) };
        _delete = new GlowButton("DELETE", ButtonKind.Danger, 150) { Dock = DockStyle.Fill, Margin = new Padding(0, 2, 8, 2) };
        _refresh = new GlowButton("REFRESH", ButtonKind.Secondary, 110) { Dock = DockStyle.Fill, Margin = new Padding(0, 2, 8, 2) };
        _run.Click += async (_, _) => await RunAsync();
        _delete.Click += async (_, _) => await DeleteAsync();
        _refresh.Click += async (_, _) => await RefreshAsync();
        actionRow.Controls.Add(_run, 0, 0);
        actionRow.Controls.Add(_delete, 1, 0);
        actionRow.Controls.Add(_refresh, 2, 0);

        var captureRow = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 5, RowCount = 1, Margin = new Padding(0) };
        captureRow.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 34));
        captureRow.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 26));
        captureRow.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 130));
        captureRow.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 120));
        captureRow.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 10));
        _captureName.Dock = DockStyle.Fill; _captureName.Font = Theme.Base; _captureName.BackColor = Theme.PanelAlt; _captureName.ForeColor = Theme.Text;
        _captureName.BorderStyle = BorderStyle.FixedSingle; _captureName.Margin = new Padding(0, 6, 8, 6); _captureName.PlaceholderText = "Skill name";
        _captureSite.Dock = DockStyle.Fill; _captureSite.Font = Theme.Base; _captureSite.BackColor = Theme.PanelAlt; _captureSite.ForeColor = Theme.Text;
        _captureSite.BorderStyle = BorderStyle.FixedSingle; _captureSite.Margin = new Padding(0, 6, 8, 6); _captureSite.PlaceholderText = "Site (optional)";
        _startCapture = new GlowButton("START CAPTURE", ButtonKind.Secondary, 120) { Dock = DockStyle.Fill, Margin = new Padding(0, 2, 8, 2) };
        _stopCapture = new GlowButton("STOP + SAVE", ButtonKind.Primary, 112) { Dock = DockStyle.Fill, Margin = new Padding(0, 2, 0, 2) };
        _startCapture.Click += async (_, _) => await StartCaptureAsync();
        _stopCapture.Click += async (_, _) => await StopCaptureAsync();
        captureRow.Controls.Add(_captureName, 0, 0);
        captureRow.Controls.Add(_captureSite, 1, 0);
        captureRow.Controls.Add(_startCapture, 2, 0);
        captureRow.Controls.Add(_stopCapture, 3, 0);

        _note.Dock = DockStyle.Fill;
        root.Controls.Add(header, 0, 0);
        root.Controls.Add(gridCard, 0, 1);
        root.Controls.Add(actionRow, 0, 2);
        root.Controls.Add(captureRow, 0, 3);
        root.Controls.Add(_note, 0, 4);
        Controls.Add(root);
        RefreshEnabled();
    }

    private bool SkillsOn => _runtime.Features.IsEnabled("E2");
    private bool CaptureOn => _runtime.Features.IsEnabled("E3");

    private void RefreshEnabled()
    {
        bool e2 = SkillsOn;
        bool e3 = CaptureOn;
        _run.Enabled = e2 && !_busy;
        _delete.Enabled = e2 && !_busy;
        _refresh.Enabled = e2 && !_busy;
        _grid.Enabled = e2;
        _captureName.Enabled = e3 && !_busy;
        _captureSite.Enabled = e3 && !_busy;
        _startCapture.Enabled = e3 && !_busy;
        _stopCapture.Enabled = e3 && !_busy;
        _note.ForeColor = e2 ? Theme.Muted : Theme.Amber;
        if (!e2) _note.Text = "The E2 saved-skills switch is off. Turn it on in features.json to use this panel.";
        else if (!e3) _note.Text = "Capture is off (E3 switch). Replay and listing are available.";
    }

    public async Task RefreshAsync()
    {
        if (IsDisposed) return;
        RefreshEnabled();
        if (!SkillsOn || _busy) return;
        _busy = true;
        try
        {
            var data = await _runtime.Bridge.CallAsync("skills.list", null, TimeSpan.FromSeconds(20)).ConfigureAwait(true);
            if (IsDisposed) return;
            _grid.Rows.Clear();
            int count = 0;
            if (data.ValueKind == JsonValueKind.Object && data.TryGetProperty("skills", out var list) && list.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in list.EnumerateArray())
                {
                    if (item.ValueKind != JsonValueKind.Object) continue;
                    string id = GetStr(item, "id");
                    string name = GetStr(item, "name");
                    int steps = item.TryGetProperty("steps", out var s) && s.TryGetInt32(out var n) ? n : 0;
                    int i = _grid.Rows.Add(id, name, GetStr(item, "site"), GetStr(item, "source"), steps, GetStr(item, "updated_at"));
                    _grid.Rows[i].Tag = name;
                    count++;
                }
            }
            string capture = "";
            if (CaptureOn)
            {
                try
                {
                    var status = await _runtime.Bridge.CallAsync("skills.capture_status", null, TimeSpan.FromSeconds(10)).ConfigureAwait(true);
                    if (status.ValueKind == JsonValueKind.Object && status.TryGetProperty("active", out var active) && active.ValueKind == JsonValueKind.True)
                    {
                        int steps = status.TryGetProperty("steps", out var st) && st.TryGetInt32(out var n) ? n : 0;
                        capture = $" Capture is on for '{GetStr(status, "name")}' ({steps} step(s) recorded).";
                    }
                }
                catch (BridgeException) { }
            }
            _note.ForeColor = Theme.Muted;
            _note.Text = $"{count} saved skill(s).{capture}";
        }
        catch (BridgeException e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = $"Skills could not be loaded [{e.Code}]: {e.Message}";
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "Skills could not be loaded: " + e.Message;
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) RefreshEnabled();
        }
    }

    private static string GetStr(JsonElement item, string key) =>
        item.ValueKind == JsonValueKind.Object && item.TryGetProperty(key, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() ?? "" : "";

    private string SelectedName => _grid.CurrentRow?.Tag as string ?? "";

    private async Task RunAsync()
    {
        if (_busy || IsDisposed || !SkillsOn) return;
        string name = SelectedName;
        if (name.Length == 0)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "Select a skill row first.";
            return;
        }
        _busy = true;
        RefreshEnabled();
        _note.ForeColor = Theme.Muted;
        _note.Text = $"Running '{name}' ...";
        _status($"Running skill '{name}'.");
        _log($"[skill] run {name}");
        try
        {
            var outcome = await _runtime.RunSkillAsync(name).ConfigureAwait(true);
            if (IsDisposed) return;
            _note.ForeColor = outcome.Verified ? Theme.Muted : Theme.Amber;
            _note.Text = outcome.Detail;
            _log($"[skill] {name}: {outcome.Summary}");
            _status(outcome.Verified ? $"Skill '{name}' verified." : $"Skill '{name}' failed: {outcome.BlockCode ?? "not verified"}.");
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "The skill could not run: " + e.Message;
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) { RefreshEnabled(); await RefreshAsync().ConfigureAwait(true); }
        }
    }

    private async Task DeleteAsync()
    {
        if (_busy || IsDisposed || !SkillsOn) return;
        string name = SelectedName;
        if (name.Length == 0)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "Select a skill row first.";
            return;
        }
        _busy = true;
        RefreshEnabled();
        try
        {
            await _runtime.Bridge.CallAsync("skills.delete", new Dictionary<string, object?> { ["name"] = name }, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            _log($"[skill] deleted {name}");
            _status($"Skill '{name}' deleted.");
            _busy = false;
            await RefreshAsync().ConfigureAwait(true);
        }
        catch (BridgeException e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = $"The skill was not deleted [{e.Code}]: {e.Message}";
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "The skill was not deleted: " + e.Message;
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) RefreshEnabled();
        }
    }

    private async Task StartCaptureAsync()
    {
        if (_busy || IsDisposed || !CaptureOn) return;
        string name = _captureName.Text.Trim();
        if (name.Length == 0)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "Type a skill name, then start capture.";
            return;
        }
        _busy = true;
        RefreshEnabled();
        try
        {
            var args = new Dictionary<string, object?> { ["name"] = name };
            string site = _captureSite.Text.Trim();
            if (site.Length > 0) args["site"] = site;
            await _runtime.Bridge.CallAsync("skills.capture_start", args, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            _log($"[skill] capture started for '{name}'");
            _status($"Capture started for '{name}'. Do the steps, then press STOP + SAVE.");
            _busy = false;
            await RefreshAsync().ConfigureAwait(true);
        }
        catch (BridgeException e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = $"Capture did not start [{e.Code}]: {e.Message}";
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "Capture did not start: " + e.Message;
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) RefreshEnabled();
        }
    }

    private async Task StopCaptureAsync()
    {
        if (_busy || IsDisposed || !CaptureOn) return;
        _busy = true;
        RefreshEnabled();
        try
        {
            var data = await _runtime.Bridge.CallAsync("skills.capture_stop", null, TimeSpan.FromSeconds(20)).ConfigureAwait(true);
            if (IsDisposed) return;
            int steps = data.ValueKind == JsonValueKind.Object && data.TryGetProperty("steps", out var s) && s.TryGetInt32(out var n) ? n : 0;
            _note.ForeColor = Theme.Muted;
            _note.Text = $"Capture saved ({steps} step(s)). Run it from the list above.";
            _log($"[skill] capture stopped: {steps} step(s)");
            _status("Capture saved.");
            _busy = false;
            await RefreshAsync().ConfigureAwait(true);
        }
        catch (BridgeException e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = $"Capture was not saved [{e.Code}]: {e.Message}";
        }
        catch (Exception e)
        {
            _note.ForeColor = Theme.Amber;
            _note.Text = "Capture was not saved: " + e.Message;
        }
        finally
        {
            _busy = false;
            if (!IsDisposed) RefreshEnabled();
        }
    }
}
