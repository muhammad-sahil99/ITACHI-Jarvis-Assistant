using Jarvis.App.Ui;
using Jarvis.Core.Bridge;

namespace Jarvis.App.Views;

/// <summary>A4: a persistent terminal panel. Commands typed here come from the user directly.</summary>
internal sealed class TerminalView : UserControl
{
    private readonly AppRuntime _runtime;
    private readonly Action<string> _log;
    private readonly Action<string> _status;
    private readonly TextBox _output = new();
    private readonly TextBox _input = new();
    private readonly Label _note = Theme.MakeLabel("", Theme.Small, Theme.Muted, 0, 0, 600, 20);
    private readonly GlowButton _run;
    private readonly GlowButton _stopSession;
    private bool _busy;

    public TerminalView(AppRuntime runtime, Action<string> log, Action<string> status)
    {
        _runtime = runtime;
        _log = log;
        _status = status;
        Dock = DockStyle.Fill;
        BackColor = Theme.Bg;

        var root = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 1, RowCount = 4, Margin = new Padding(0) };
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 46));
        root.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 42));
        root.RowStyles.Add(new RowStyle(SizeType.Absolute, 24));

        var header = new Panel { Dock = DockStyle.Fill, BackColor = Theme.Bg };
        var title = Theme.MakeLabel("TERMINAL", Theme.Heading, Theme.Text, 2, 8, 130, 28);
        var sub = Theme.MakeLabel("Persistent session 'default'. State such as the folder and variables carries to the next command. Agent commands still need your approval.", Theme.Small, Theme.Muted, 136, 15, 560, 20);
        header.Controls.AddRange(new Control[] { title, sub });

        var outputCard = new CardPanel { Dock = DockStyle.Fill, Padding = new Padding(6), Margin = new Padding(0, 0, 0, 8) };
        _output.Dock = DockStyle.Fill;
        _output.Multiline = true;
        _output.ReadOnly = true;
        _output.ScrollBars = ScrollBars.Vertical;
        _output.WordWrap = false;
        _output.Font = Theme.Mono;
        _output.BackColor = Theme.PanelAlt;
        _output.ForeColor = Theme.Text;
        _output.BorderStyle = BorderStyle.FixedSingle;
        outputCard.Controls.Add(_output);

        var inputRow = new TableLayoutPanel { Dock = DockStyle.Fill, BackColor = Theme.Bg, ColumnCount = 4, RowCount = 1, Margin = new Padding(0) };
        inputRow.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 22));
        inputRow.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        inputRow.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 104));
        inputRow.ColumnStyles.Add(new ColumnStyle(SizeType.Absolute, 148));
        var prompt = Theme.MakeLabel(">", Theme.MonoBold, Theme.Cyan, 2, 8, 18, 22);
        _input.Dock = DockStyle.Fill;
        _input.Font = Theme.Mono;
        _input.BackColor = Theme.PanelAlt;
        _input.ForeColor = Theme.Text;
        _input.BorderStyle = BorderStyle.FixedSingle;
        _input.Margin = new Padding(0, 5, 8, 5);
        _run = new GlowButton("RUN", ButtonKind.Primary, 96) { Dock = DockStyle.Fill, Margin = new Padding(0, 2, 8, 2) };
        _stopSession = new GlowButton("STOP SESSION", ButtonKind.Danger, 140) { Dock = DockStyle.Fill, Margin = new Padding(0, 2, 0, 2) };
        _run.Click += async (_, _) => await RunAsync();
        _stopSession.Click += async (_, _) => await StopSessionAsync();
        _input.KeyDown += async (_, e) =>
        {
            if (e.KeyCode != Keys.Enter) return;
            e.SuppressKeyPress = true;
            await RunAsync();
        };
        inputRow.Controls.Add(prompt, 0, 0);
        inputRow.Controls.Add(_input, 1, 0);
        inputRow.Controls.Add(_run, 2, 0);
        inputRow.Controls.Add(_stopSession, 3, 0);

        _note.Dock = DockStyle.Fill;
        root.Controls.Add(header, 0, 0);
        root.Controls.Add(outputCard, 0, 1);
        root.Controls.Add(inputRow, 0, 2);
        root.Controls.Add(_note, 0, 3);
        Controls.Add(root);
        RefreshEnabled();
    }

    private bool EnabledBySwitch => _runtime.Features.IsEnabled("A4");

    private void RefreshEnabled()
    {
        bool on = EnabledBySwitch;
        _input.Enabled = on;
        _run.Enabled = on;
        _stopSession.Enabled = on;
        _note.ForeColor = on ? Theme.Dim : Theme.Amber;
        _note.Text = on ? "Session: default. Enter runs the command. Output stays local." : "The A4 terminal switch is off. Turn it on in features.json to use this panel.";
    }

    public Task RefreshAsync()
    {
        if (IsDisposed) return Task.CompletedTask;
        RefreshEnabled();
        return Task.CompletedTask;
    }

    private async Task RunAsync()
    {
        if (_busy || IsDisposed) return;
        string command = _input.Text.Trim();
        if (command.Length == 0) return;
        if (!EnabledBySwitch)
        {
            RefreshEnabled();
            return;
        }
        _busy = true;
        _run.Enabled = false;
        _run.Text = "RUNNING";
        _input.Text = "";
        Append("> " + command);
        _log("> " + command);
        _status("Terminal command running.");
        try
        {
            var data = await _runtime.Bridge.CallAsync("automation.execute", new Dictionary<string, object?>
            {
                ["method"] = "terminal.run",
                ["args"] = new Dictionary<string, object?> { ["session"] = "default", ["command"] = command, ["timeout_s"] = 60 },
            }, TimeSpan.FromSeconds(90)).ConfigureAwait(true);
            string stdout = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("stdout", out var s) && s.ValueKind == System.Text.Json.JsonValueKind.String ? s.GetString() ?? "" : "";
            int code = data.ValueKind == System.Text.Json.JsonValueKind.Object && data.TryGetProperty("exit_code", out var c) && c.TryGetInt32(out var n) ? n : -1;
            if (stdout.Length > 0) Append(stdout);
            Append($"[exit code {code}]");
            _status($"Terminal command finished with exit code {code}.");
        }
        catch (BridgeException e)
        {
            Append($"[error {e.Code}] {e.Message}");
            _log($"Command failed [{e.Code}]: {e.Message}");
            _status("Terminal command failed: " + e.Code);
        }
        catch (Exception e)
        {
            Append("[error] " + e.Message);
            _status("Terminal command failed.");
        }
        finally
        {
            _busy = false;
            if (!IsDisposed)
            {
                _run.Enabled = EnabledBySwitch;
                _run.Text = "RUN";
                _input.Focus();
            }
        }
    }

    private async Task StopSessionAsync()
    {
        if (_busy || IsDisposed) return;
        try
        {
            await _runtime.Bridge.CallAsync("automation.execute", new Dictionary<string, object?>
            {
                ["method"] = "terminal.stop",
                ["args"] = new Dictionary<string, object?> { ["session"] = "default" },
            }, TimeSpan.FromSeconds(15)).ConfigureAwait(true);
            Append("[session stopped]");
            _log("Session stopped by the user.");
            _status("Terminal session stopped.");
        }
        catch (BridgeException e)
        {
            Append($"[error {e.Code}] {e.Message}");
        }
        catch (Exception e)
        {
            Append("[error] " + e.Message);
        }
    }

    private void Append(string text)
    {
        if (IsDisposed) return;
        if (_output.TextLength > 40_000) _output.Text = _output.Text[^20_000..];
        _output.AppendText(text.Replace("\r\n", "\n").Replace("\n", Environment.NewLine) + Environment.NewLine);
        _output.SelectionStart = _output.TextLength;
        _output.ScrollToCaret();
    }
}
